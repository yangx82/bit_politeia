import copy
import json
import logging
import os
import re
import tempfile
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

RULES_FILE_PATH = os.path.join(os.path.dirname(__file__), "../agent/protocol/community_rules.json")

# [FIX-6] Sentinel distinguishing "key absent" from "key present but falsy".
_MISSING = object()

_IMMUTABLE_EXACT = frozenset({"version", "last_updated"})
_GENERAL_RULE_ID_RE = re.compile(r"^general_\d+$")
_POSITIVE_INT_PATHS = frozenset(
    {
        "organization.max_levels",
        "organization.merger_threshold",
        "organization.split_threshold",
        "organization.group_size.min",
        "organization.group_size.max",
        "organization.group_size.optimal_min",
        "organization.group_size.optimal_max",
        "election.term_months",
    }
)
_RATIO_PATHS = frozenset({"election.quorum_ratio", "election.win_ratio"})
_QUORUM_DENOMINATORS = frozenset({"group_members", "effective_voters"})


def _is_positive_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _is_ratio(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= 1


def _is_non_empty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


class CommunityConfig:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance.rules = {}
            cls._instance.last_error = None
            cls._instance._last_mtime_ns = None
            cls._instance._last_size = None
            cls._instance.load_rules()
        return cls._instance

    def load_rules(self) -> bool:
        """Load rules from JSON file."""
        try:
            with open(RULES_FILE_PATH, encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in rules file, got {type(loaded).__name__}")
            st = os.stat(RULES_FILE_PATH)
            self.rules = loaded
            self._last_mtime_ns = st.st_mtime_ns
            self._last_size = st.st_size
            self.last_error = None
            logger.info("Community Config Loaded Successfully")
            return True
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Failed to load community rules: {e}")
            # Keep existing rules intact on reload failure; only use defaults if uninitialized.
            if not getattr(self, "rules", None):
                self.rules = {"organization": {"group_size": {"max": 10, "min": 3}, "max_levels": 11}}
            return False

    def reload_if_changed(self) -> bool:
        """Reload rules from disk if the file mtime_ns or size changed."""
        try:
            st = os.stat(RULES_FILE_PATH)
        except OSError:
            return False
        if self._last_mtime_ns == st.st_mtime_ns and self._last_size == st.st_size:
            return False
        return self.load_rules()

    def save_rules(self) -> bool:
        """Atomically save current rules to JSON file, preserving UTF-8."""
        tmp_path = None
        try:
            self.rules["last_updated"] = datetime.now().strftime("%Y-%m-%d")
            target_dir = os.path.dirname(os.path.abspath(RULES_FILE_PATH))
            os.makedirs(target_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=target_dir,
                suffix=".tmp",
                delete=False,
                encoding="utf-8",
            ) as f:
                tmp_path = f.name
                json.dump(self.rules, f, indent=4, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, RULES_FILE_PATH)
            tmp_path = None
            st = os.stat(RULES_FILE_PATH)
            self._last_mtime_ns = st.st_mtime_ns
            self._last_size = st.st_size
            self.last_error = None
            logger.info("Community Config Saved Successfully")
            return True
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Failed to save community rules: {e}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return False

    def get_group_capacity(self) -> int:
        return self.rules.get("organization", {}).get("group_size", {}).get("max", 10)

    def get_max_levels(self) -> int:
        return self.rules.get("organization", {}).get("max_levels", 11)

    @staticmethod
    def _array_upsert(target: list, value: dict, path: str) -> None:
        """Replace an element whose 'id' matches, otherwise append.

        [FIX-6] This is what makes "add a new general rule" expressible as a single
        tool call: update_system_parameter('general_rules', {json object}).
        """
        new_id = value.get("id")
        replaced = False
        if new_id is not None:
            for i, item in enumerate(target):
                if isinstance(item, dict) and item.get("id") == new_id:
                    target[i] = value
                    replaced = True
                    break
        if not replaced:
            target.append(value)
        logger.info(
            f"Array upsert into {path}: "
            f"{'replaced' if replaced else 'appended'} id={new_id}"
        )

    @staticmethod
    def _descend(current: Any, key: str) -> Any:
        """[FIX-6] Walk one path segment, supporting BOTH dicts and lists.

        The previous implementation used ``current = current[key]`` with a string
        key only. Against object arrays such as ``general_rules`` / ``basic_rules``
        this raised ``TypeError: list indices must be integers or slices, not str``,
        which was swallowed by the caller's ``except`` and reported as a bare
        ``return False`` -- making every "add a new general rule" proposal unable to
        persist at the parameter layer.
        """
        if isinstance(current, list):
            if not key.lstrip("-").isdigit():
                raise KeyError(
                    f"segment '{key}' targets a list; a numeric index is required"
                )
            idx = int(key)
            if idx >= len(current) or idx < -len(current):
                raise IndexError(
                    f"index '{key}' out of range for list of length {len(current)}"
                )
            return current[idx]
        if not isinstance(current, dict):
            raise TypeError(f"cannot descend into scalar at segment '{key}'")
        if key not in current:
            current[key] = {}
        return current[key]

    def _validate_update(self, path: str, value: Any) -> tuple[bool, Any, str | None]:
        """Validate path and value against the strict governance allowlist."""
        if not isinstance(path, str) or not path.strip():
            return False, value, "parameter path must be a non-empty string"

        norm_path = path.strip()
        if norm_path == "basic_rules" or norm_path.startswith("basic_rules."):
            return False, value, f"path '{norm_path}' is immutable (basic_rules are locked)"
        if norm_path in _IMMUTABLE_EXACT:
            return False, value, f"path '{norm_path}' is immutable"

        if norm_path == "general_rules":
            if not isinstance(value, dict):
                return False, value, "general_rules upsert requires a dict object"
            rule_id = value.get("id")
            if not isinstance(rule_id, str) or not _GENERAL_RULE_ID_RE.match(rule_id):
                return False, value, "general_rules item 'id' must match '^general_\\d+$'"
            if not _is_non_empty_str(value.get("title")):
                return False, value, "general_rules item 'title' must be a non-empty string"
            if not _is_non_empty_str(value.get("description")):
                return False, value, "general_rules item 'description' must be a non-empty string"
            normalized = dict(value)
            normalized.setdefault("immutable", False)
            normalized.setdefault("amendable", True)
            if not isinstance(normalized["immutable"], bool):
                return False, value, "general_rules item 'immutable' must be a bool"
            if not isinstance(normalized["amendable"], bool):
                return False, value, "general_rules item 'amendable' must be a bool"
            return True, normalized, None

        parts = norm_path.split(".")
        if len(parts) == 3 and parts[0] == "general_rules" and parts[2] in ("title", "description", "amendable"):
            idx_str, field = parts[1], parts[2]
            if not idx_str.isdigit():
                return False, value, f"invalid general_rules index '{idx_str}'"
            idx = int(idx_str)
            rules_list = self.rules.get("general_rules")
            if not isinstance(rules_list, list) or idx >= len(rules_list):
                return False, value, f"general_rules index {idx} out of range"
            if field in ("title", "description"):
                if not _is_non_empty_str(value):
                    return False, value, f"{norm_path} must be a non-empty string"
            elif not isinstance(value, bool):
                return False, value, f"{norm_path} must be a bool"
            return True, value, None

        if norm_path in _POSITIVE_INT_PATHS:
            if not _is_positive_int(value):
                return False, value, f"{norm_path} must be a positive integer"
            return True, value, None

        if norm_path in _RATIO_PATHS:
            if not _is_ratio(value):
                return False, value, f"{norm_path} must be a number in (0, 1]"
            return True, value, None

        if norm_path == "election.host_fallback":
            if not _is_non_empty_str(value):
                return False, value, f"{norm_path} must be a non-empty string"
            return True, value, None

        if norm_path == "election.proposer_implicit_approve":
            if not isinstance(value, bool):
                return False, value, f"{norm_path} must be a bool"
            return True, value, None

        if norm_path == "election.quorum_denominator":
            if not isinstance(value, str) or value not in _QUORUM_DENOMINATORS:
                return (
                    False,
                    value,
                    f"{norm_path} must be one of {sorted(_QUORUM_DENOMINATORS)}",
                )
            return True, value, None

        if norm_path == "core_nodes.selection_ratios":
            if not isinstance(value, list):
                return False, value, f"{norm_path} must be a list"
            for i, entry in enumerate(value):
                if not isinstance(entry, dict):
                    return False, value, f"{norm_path}[{i}] must be a dict"
                rng = entry.get("range")
                if (
                    not isinstance(rng, (list, tuple))
                    or len(rng) != 2
                    or not _is_positive_int(rng[0])
                    or not _is_positive_int(rng[1])
                    or rng[0] > rng[1]
                ):
                    return (
                        False,
                        value,
                        f"{norm_path}[{i}].range must be 2 positive ints with range[0] <= range[1]",
                    )
                if not _is_positive_int(entry.get("count")):
                    return False, value, f"{norm_path}[{i}].count must be a positive integer"
            return True, value, None

        return False, value, f"path '{norm_path}' is not in the allowed parameter allowlist"

    def update_parameter(self, path: str, value: Any) -> bool:
        """
        Update a parameter using dot notation.
        e.g., 'organization.group_size.max'

        Enforces reload_if_changed(), immutable path locks, and strict schema allowlist
        before mutating in-memory rules or atomically writing to disk.
        """
        self.reload_if_changed()

        ok, normalized_value, err = self._validate_update(path, value)
        if not ok:
            self.last_error = err
            logger.warning(f"Rejected parameter update '{path}': {err}")
            return False

        norm_path = path.strip()
        keys = norm_path.split(".")
        prev_rules = copy.deepcopy(self.rules)
        current = self.rules

        try:
            for key in keys[:-1]:
                current = self._descend(current, key)

            last = keys[-1]
            # [FIX-6a] Decide append-vs-assign by the type of the TARGET, not only of
            # its parent. 'general_rules' has a dict parent but an existing list
            # target; treating it as a plain assignment would REPLACE the whole array
            # with a single object (caught by sandbox test T2).
            target = current[last] if isinstance(current, dict) and last in current else _MISSING

            if isinstance(current, list):
                # Parent is an array: segment must be a numeric index, or value is a
                # mapping to append.
                if last.lstrip("-").isdigit():
                    idx = int(last)
                    if idx >= len(current) or idx < -len(current):
                        raise IndexError(
                            f"index '{last}' out of range for list of length {len(current)}"
                        )
                    current[idx] = normalized_value
                elif isinstance(normalized_value, dict):
                    self._array_upsert(current, normalized_value, norm_path)
                else:
                    raise TypeError(
                        f"terminal segment '{last}' targets a list; expected a "
                        f"numeric index or a mapping to append, got {type(normalized_value).__name__}"
                    )
            elif isinstance(target, list):
                # Target already is an object array. A mapping upserts into it; a list
                # replaces it wholesale. Anything else (notably an unparsed JSON
                # *string*) is rejected -- that is precisely the corruption this fix
                # exists to prevent.
                if isinstance(normalized_value, dict):
                    self._array_upsert(target, normalized_value, norm_path)
                elif isinstance(normalized_value, list):
                    current[last] = normalized_value
                else:
                    raise TypeError(
                        f"segment '{last}' holds a list; refusing to overwrite it with "
                        f"{type(normalized_value).__name__}"
                    )
            elif target is _MISSING and norm_path == "general_rules" and isinstance(normalized_value, dict):
                current[last] = [normalized_value]
            else:
                current[last] = normalized_value

            if not self.save_rules():
                self.rules = prev_rules
                return False
            self.last_error = None
            logger.info(f"Parameter {norm_path} updated to {normalized_value}")
            return True
        except Exception as e:
            self.rules = prev_rules
            self.last_error = str(e)
            logger.error(f"Failed to update parameter {norm_path}: {e}")
            return False

    def get_all_rules_text(self) -> str:
        self.reload_if_changed()
        return json.dumps(self.rules, indent=2, ensure_ascii=False)


community_config = CommunityConfig()
