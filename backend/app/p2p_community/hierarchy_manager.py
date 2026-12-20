"""
Cross-Level Democratic Centralism Organization Engine (Bit Politeia v1.1 §4 & Fig. 2).

Implements:
- Cycle-safe tree/ancestor/LCA helpers (`get_ancestors`, `is_descendant`, `find_lca_group`)
- Node affiliation invariant auditing (max 2 directly adjacent parent-child groups)
- Auto-split (>25 members) with balanced snake-draft by reputation or node_id
- Auto-merge (<3 members) preferring sibling groups under combined <= 25 bound
- Dual-layer core promotion / demotion with parent-group approval and L_{i+2} auto-detachment
- Cross-group transfer directives authorized by common-ancestor superior core nodes
- Fail-closed signed `HierarchyEvent` verification and P2P ingestion entrypoint
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .models import Group, Node
from .security_guard import canonical_json, is_valid_pem

UTC = timezone.utc

logger = logging.getLogger(__name__)

# Bit Politeia v1.1 §4 organizational bounds
MAX_LEVELS = 11
MIN_GROUP_SIZE = 3
MAX_GROUP_SIZE = 25
SPLIT_THRESHOLD = 25
MERGE_THRESHOLD = 3
MAX_PROCESSED_EVENT_IDS = 10000


def _now_iso_utc() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_json(data: dict[str, Any]) -> str:
    return canonical_json(data, ensure_ascii=False)


_is_pem_public_key = is_valid_pem


def _normalize_expected_ids(ids: Iterable[str] | None) -> set[str] | None:
    if ids is None:
        return None
    if isinstance(ids, str):
        stripped = ids.strip()
        return {stripped} if stripped else set()
    return {item.strip() for item in ids if isinstance(item, str) and item.strip()}


def _sign_content(crypto_service: Any, content: str) -> str:
    sign_fn = getattr(crypto_service, "sign_message", None) if crypto_service is not None else None
    if not callable(sign_fn):
        raise ValueError("crypto_service with callable sign_message is required")
    return sign_fn(content)


def _verify_sig(
    crypto_service: Any,
    message: str,
    signature: str,
    public_key: str,
) -> tuple[bool, str]:
    verify_fn = (
        getattr(crypto_service, "verify_signature", None)
        if crypto_service is not None
        else None
    )
    if not callable(verify_fn):
        return False, "crypto_service_unavailable"
    if not isinstance(signature, str) or not signature.strip():
        return False, "missing_signature"
    if not _is_pem_public_key(public_key):
        return False, "invalid_public_key"
    try:
        valid = verify_fn(message, signature, public_key) is True
    except Exception as exc:
        logger.warning(f"[Hierarchy] Signature verification error: {exc}")
        return False, "signature_verification_error"
    if not valid:
        return False, "invalid_signature"
    return True, "ok"


@dataclass
class SplitPlan:
    source_group_id: str
    parent_id: str | None
    level: int
    child_group_ids: tuple[str, str]
    assignments: dict[str, list[str]]
    trigger_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_group_id": self.source_group_id,
            "parent_id": self.parent_id,
            "level": self.level,
            "child_group_ids": list(self.child_group_ids),
            "assignments": {k: list(v) for k, v in self.assignments.items()},
            "trigger_reason": self.trigger_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SplitPlan:
        child_ids = data["child_group_ids"]
        if not isinstance(child_ids, (list, tuple)) or len(child_ids) != 2:
            raise ValueError("child_group_ids must contain exactly 2 group IDs")
        raw_assignments = data.get("assignments", {})
        if not isinstance(raw_assignments, dict):
            raise ValueError("assignments must be a dict")
        return cls(
            source_group_id=str(data["source_group_id"]),
            parent_id=data.get("parent_id"),
            level=int(data["level"]),
            child_group_ids=(str(child_ids[0]), str(child_ids[1])),
            assignments={str(k): [str(m) for m in v] for k, v in raw_assignments.items()},
            trigger_reason=str(data.get("trigger_reason", "")),
        )


@dataclass
class MergePlan:
    source_group_id: str
    target_group_id: str
    parent_id: str | None
    level: int
    moved_members: list[str]
    trigger_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_group_id": self.source_group_id,
            "target_group_id": self.target_group_id,
            "parent_id": self.parent_id,
            "level": self.level,
            "moved_members": list(self.moved_members),
            "trigger_reason": self.trigger_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MergePlan:
        return cls(
            source_group_id=str(data["source_group_id"]),
            target_group_id=str(data["target_group_id"]),
            parent_id=data.get("parent_id"),
            level=int(data["level"]),
            moved_members=[str(m) for m in data.get("moved_members", [])],
            trigger_reason=str(data.get("trigger_reason", "")),
        )


@dataclass
class CoreApprovalRequest:
    request_id: str
    child_group_id: str
    parent_group_id: str | None
    level: int
    elected_core_ids: list[str]
    outgoing_core_ids: list[str] = field(default_factory=list)
    status: str = "pending_parent_approval"  # "pending_parent_approval" | "approved" | "rejected"
    created_at: str = field(default_factory=_now_iso_utc)
    decided_by: str = ""
    decision_reason: str = ""
    signature: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "child_group_id": self.child_group_id,
            "parent_group_id": self.parent_group_id,
            "level": self.level,
            "elected_core_ids": list(self.elected_core_ids),
            "outgoing_core_ids": list(self.outgoing_core_ids),
            "status": self.status,
            "created_at": self.created_at,
            "decided_by": self.decided_by,
            "decision_reason": self.decision_reason,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoreApprovalRequest:
        return cls(
            request_id=str(data["request_id"]),
            child_group_id=str(data["child_group_id"]),
            parent_group_id=data.get("parent_group_id"),
            level=int(data["level"]),
            elected_core_ids=[str(m) for m in data.get("elected_core_ids", [])],
            outgoing_core_ids=[str(m) for m in data.get("outgoing_core_ids", [])],
            status=str(data.get("status", "pending_parent_approval")),
            created_at=str(data.get("created_at", _now_iso_utc())),
            decided_by=str(data.get("decided_by", "")),
            decision_reason=str(data.get("decision_reason", "")),
            signature=str(data.get("signature", "")),
        )


@dataclass
class TransferDirective:
    directive_id: str
    node_id: str
    from_group_id: str
    to_group_id: str
    issued_by_group_id: str
    issued_by_node_id: str
    reason: str = ""
    timestamp: str = field(default_factory=_now_iso_utc)
    signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON content excluding `signature`."""
        payload = {
            "directive_id": self.directive_id,
            "node_id": self.node_id,
            "from_group_id": self.from_group_id,
            "to_group_id": self.to_group_id,
            "issued_by_group_id": self.issued_by_group_id,
            "issued_by_node_id": self.issued_by_node_id,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }
        return _canonical_json(payload)

    def sign(self, crypto_service: Any) -> str:
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_public_key: str,
    ) -> tuple[bool, str]:
        if not self.directive_id or not self.node_id:
            return False, "missing_directive_fields"
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            expected_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "directive_id": self.directive_id,
            "node_id": self.node_id,
            "from_group_id": self.from_group_id,
            "to_group_id": self.to_group_id,
            "issued_by_group_id": self.issued_by_group_id,
            "issued_by_node_id": self.issued_by_node_id,
            "reason": self.reason,
            "timestamp": self.timestamp,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TransferDirective:
        return cls(
            directive_id=str(data["directive_id"]),
            node_id=str(data["node_id"]),
            from_group_id=str(data["from_group_id"]),
            to_group_id=str(data["to_group_id"]),
            issued_by_group_id=str(data["issued_by_group_id"]),
            issued_by_node_id=str(data["issued_by_node_id"]),
            reason=str(data.get("reason", "")),
            timestamp=str(data.get("timestamp", _now_iso_utc())),
            signature=str(data.get("signature", "")),
        )


@dataclass
class HierarchyEvent:
    event_id: str
    event_type: str
    group_id: str
    parent_group_id: str | None
    actor_id: str
    actor_public_key: str
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=_now_iso_utc)
    signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON content excluding `signature`."""
        payload = {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "group_id": self.group_id,
            "parent_group_id": self.parent_group_id,
            "actor_id": self.actor_id,
            "actor_public_key": self.actor_public_key,
            "payload": self.payload,
            "timestamp": self.timestamp,
        }
        return _canonical_json(payload)

    def sign(self, crypto_service: Any) -> str:
        if not self.actor_public_key and hasattr(crypto_service, "get_public_key_string"):
            get_pub = getattr(crypto_service, "get_public_key_string")
            if callable(get_pub):
                self.actor_public_key = get_pub()
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """
        Fail-closed cryptographic and core-authority verification for HierarchyEvent.

        - Requires non-empty identifiers and dict payload.
        - Requires valid PEM `actor_public_key` (and exact match if `expected_public_key` given).
        - If `expected_core_node_ids` is provided (even empty), `actor_id` must belong to it;
          an empty set always rejects.
        - Requires strict `callable(verify_signature)` and `verify_signature(...) is True`.
        """
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            return False, "missing_event_id"
        if not isinstance(self.event_type, str) or not self.event_type.strip():
            return False, "missing_event_type"
        if not isinstance(self.group_id, str) or not self.group_id.strip():
            return False, "missing_group_id"
        if not isinstance(self.actor_id, str) or not self.actor_id.strip():
            return False, "missing_actor_id"
        if not isinstance(self.payload, dict):
            return False, "invalid_payload"

        if not _is_pem_public_key(self.actor_public_key):
            return False, "invalid_public_key"

        if expected_public_key is not None:
            if not _is_pem_public_key(expected_public_key):
                return False, "invalid_expected_public_key"
            if self.actor_public_key.strip() != expected_public_key.strip():
                return False, "public_key_mismatch"

        if expected_core_node_ids is not None:
            allowed_cores = _normalize_expected_ids(expected_core_node_ids)
            if not allowed_cores:
                return False, "empty_expected_core_node_ids"
            if self.actor_id.strip() not in allowed_cores:
                return False, "unauthorized_actor"

        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.actor_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "group_id": self.group_id,
            "parent_group_id": self.parent_group_id,
            "actor_id": self.actor_id,
            "actor_public_key": self.actor_public_key,
            "payload": dict(self.payload),
            "timestamp": self.timestamp,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HierarchyEvent:
        payload = data.get("payload", {})
        if not isinstance(payload, dict):
            raise ValueError("payload must be a dict")
        return cls(
            event_id=str(data["event_id"]),
            event_type=str(data["event_type"]),
            group_id=str(data["group_id"]),
            parent_group_id=data.get("parent_group_id"),
            actor_id=str(data["actor_id"]),
            actor_public_key=str(data.get("actor_public_key", "")),
            payload=dict(payload),
            timestamp=str(data.get("timestamp", _now_iso_utc())),
            signature=str(data.get("signature", "")),
        )


class HierarchyManager:
    """
    Thread-safe manager for Bit Politeia's hierarchical democratic centralism rules.

    Resolves `groups` and `nodes` dynamically from `network_manager` when provided.
    """

    def __init__(
        self,
        groups: dict[str, Group] | None = None,
        nodes: dict[str, Node] | None = None,
        network_manager: Any = None,
        max_levels: int = MAX_LEVELS,
        min_group_size: int = MIN_GROUP_SIZE,
        max_group_size: int = MAX_GROUP_SIZE,
    ):
        self._groups: dict[str, Group] = groups if groups is not None else {}
        self._nodes: dict[str, Node] = nodes if nodes is not None else {}
        self.network_manager = network_manager
        self.max_levels = max_levels
        self.min_group_size = min_group_size
        self.max_group_size = max_group_size

        self._lock = threading.RLock()
        self.pending_approvals: dict[str, CoreApprovalRequest] = {}
        self.processed_event_ids: OrderedDict[str, None] = OrderedDict()
        self.event_log: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Internal dynamic state accessors
    # ------------------------------------------------------------------

    @property
    def groups(self) -> dict[str, Group]:
        """Dynamic view of managed groups (prefers `network_manager.groups`)."""
        return self._get_groups()

    @property
    def nodes(self) -> dict[str, Node]:
        """Dynamic view of managed nodes (prefers `network_manager.nodes`)."""
        return self._get_nodes()

    def _get_groups(self) -> dict[str, Group]:
        if self.network_manager is not None and hasattr(self.network_manager, "groups"):
            nm_groups = self.network_manager.groups
            if isinstance(nm_groups, dict):
                return nm_groups
        return self._groups

    def _get_nodes(self) -> dict[str, Node]:
        if self.network_manager is not None and hasattr(self.network_manager, "nodes"):
            nm_nodes = self.network_manager.nodes
            if isinstance(nm_nodes, dict):
                return nm_nodes
        return self._nodes

    def _get_group(self, group_id: str | None) -> Group | None:
        if not group_id:
            return None
        groups = self._get_groups()
        grp = groups.get(group_id)
        if grp is None and self.network_manager is not None and hasattr(self.network_manager, "get_group"):
            grp = self.network_manager.get_group(group_id)
        return grp

    def _get_node(self, node_id: str | None) -> Node | None:
        if not node_id:
            return None
        nodes = self._get_nodes()
        node = nodes.get(node_id)
        if node is None and self.network_manager is not None and hasattr(self.network_manager, "get_node"):
            node = self.network_manager.get_node(node_id)
        return node

    def _sync_node_level(self, node_id: str) -> None:
        node = self._get_node(node_id)
        if node is None:
            return
        highest = 0
        for gid in node.group_ids:
            grp = self._get_group(gid)
            if grp is not None and isinstance(getattr(grp, "level", None), int):
                highest = max(highest, grp.level)
        node.level = highest if highest > 0 else 1

    # ------------------------------------------------------------------
    # Cycle-safe tree / LCA helpers
    # ------------------------------------------------------------------

    def get_ancestors(self, group_id: str) -> list[str]:
        """Return ancestor group IDs ordered from direct parent up to root (cycle-safe)."""
        with self._lock:
            ancestors: list[str] = []
            visited: set[str] = {group_id}
            current = self._get_group(group_id)
            while current is not None and current.parent_id:
                pid = current.parent_id
                if pid in visited:
                    logger.warning(f"[Hierarchy] Cycle detected while walking ancestors of {group_id} at {pid}")
                    break
                visited.add(pid)
                parent = self._get_group(pid)
                if parent is None:
                    break
                ancestors.append(pid)
                current = parent
            return ancestors

    def is_descendant(self, group_id: str, ancestor_id: str) -> bool:
        """Return True if `ancestor_id` is a strict ancestor of `group_id`."""
        if not group_id or not ancestor_id or group_id == ancestor_id:
            return False
        return ancestor_id in self.get_ancestors(group_id)

    def find_lca_group(self, group_a_id: str, group_b_id: str) -> str | None:
        """Find the lowest common ancestor (LCA) group ID of two groups (cycle-safe)."""
        with self._lock:
            if self._get_group(group_a_id) is None or self._get_group(group_b_id) is None:
                return None
            if group_a_id == group_b_id:
                return group_a_id

            lineage_a = {group_a_id, *self.get_ancestors(group_a_id)}
            for candidate in [group_b_id, *self.get_ancestors(group_b_id)]:
                if candidate in lineage_a:
                    return candidate
            return None

    # ------------------------------------------------------------------
    # Affiliation invariant auditor
    # ------------------------------------------------------------------

    def validate_node_affiliation(self, node_id: str) -> tuple[bool, str]:
        """
        Verify node belongs to <= 2 groups, and if exactly 2, they are directly parent-child adjacent.
        """
        with self._lock:
            node = self._get_node(node_id)
            if node is None:
                return False, "node_not_found"

            gids = sorted(node.group_ids)
            if len(gids) > 2:
                return False, f"too_many_groups:{len(gids)}"

            groups_resolved: list[Group] = []
            for gid in gids:
                grp = self._get_group(gid)
                if grp is None:
                    return False, f"group_not_found:{gid}"
                groups_resolved.append(grp)

            if len(groups_resolved) == 2 and not groups_resolved[0].is_adjacent_to(groups_resolved[1]):
                return False, f"non_adjacent_groups:{gids[0]}:{gids[1]}"

            return True, "ok"

    # ------------------------------------------------------------------
    # Auto-split (> max_group_size)
    # ------------------------------------------------------------------

    def _generate_split_ids(self, source_group_id: str) -> tuple[str, str]:
        groups = self._get_groups()
        suffix = 1
        candidates: list[str] = []
        while len(candidates) < 2:
            cid = f"{source_group_id}_s{suffix}"
            suffix += 1
            if cid not in groups and cid not in candidates:
                candidates.append(cid)
        return candidates[0], candidates[1]

    def plan_group_split(
        self,
        group_id: str,
        reputation_scores: dict[str, float] | None = None,
        new_ids: tuple[str, str] | None = None,
    ) -> SplitPlan | None:
        """Plan a balanced snake-draft split when `len(group.members) > max_group_size`."""
        with self._lock:
            group = self._get_group(group_id)
            if group is None or group.status != "active":
                return None
            if len(group.members) <= self.max_group_size:
                return None

            groups = self._get_groups()
            if new_ids is not None:
                if len(new_ids) != 2 or new_ids[0] == new_ids[1]:
                    raise ValueError("new_ids must contain 2 distinct group IDs")
                child_a, child_b = new_ids[0], new_ids[1]
                if not child_a or not child_b or child_a in groups or child_b in groups:
                    raise ValueError("new_ids must be non-empty and not already exist")
            else:
                child_a, child_b = self._generate_split_ids(group_id)

            if reputation_scores is not None:
                ordered = sorted(
                    group.members,
                    key=lambda nid: (-float(reputation_scores.get(nid, 0.0)), nid),
                )
            else:
                ordered = sorted(group.members)

            bucket_a: list[str] = []
            bucket_b: list[str] = []
            for idx, nid in enumerate(ordered):
                pair_idx = idx // 2
                pos = idx % 2
                if (pair_idx % 2 == 0 and pos == 0) or (pair_idx % 2 == 1 and pos == 1):
                    bucket_a.append(nid)
                else:
                    bucket_b.append(nid)

            return SplitPlan(
                source_group_id=group_id,
                parent_id=group.parent_id,
                level=group.level,
                child_group_ids=(child_a, child_b),
                assignments={child_a: bucket_a, child_b: bucket_b},
                trigger_reason=f"size_exceeded:{len(group.members)}>{self.max_group_size}",
            )

    def execute_group_split(self, plan: SplitPlan) -> tuple[bool, str]:
        """Execute a SplitPlan atomically under lock."""
        with self._lock:
            groups = self._get_groups()
            source = self._get_group(plan.source_group_id)
            if source is None:
                return False, "source_group_not_found"
            if source.status != "active":
                return False, f"source_group_not_active:{source.status}"

            child_a_id, child_b_id = plan.child_group_ids
            if not child_a_id or not child_b_id or child_a_id == child_b_id:
                return False, "invalid_child_group_ids"
            if child_a_id in groups or child_b_id in groups:
                return False, "child_group_id_already_exists"

            assigned_a = list(dict.fromkeys(plan.assignments.get(child_a_id, [])))
            assigned_b = list(dict.fromkeys(plan.assignments.get(child_b_id, [])))
            if not assigned_a or not assigned_b:
                return False, "empty_split_child"
            if set(assigned_a) & set(assigned_b):
                return False, "overlapping_split_assignments"
            combined = set(assigned_a) | set(assigned_b)
            if combined != set(source.members):
                return False, "split_assignments_mismatch_members"

            parent = self._get_group(source.parent_id) if source.parent_id else None
            if parent is not None:
                remaining_children = [cid for cid in parent.child_ids if cid != source.group_id]
                if len(remaining_children) + 2 > parent.max_subgroups:
                    return False, "parent_max_subgroups_exceeded"

            child_a = Group(
                group_id=child_a_id,
                level=source.level,
                parent_id=source.parent_id,
                name=f"{source.name} (A)",
                max_subgroups=source.max_subgroups,
            )
            child_b = Group(
                group_id=child_b_id,
                level=source.level,
                parent_id=source.parent_id,
                name=f"{source.name} (B)",
                max_subgroups=source.max_subgroups,
            )
            for nid in assigned_a:
                child_a.add_member(nid)
            for nid in assigned_b:
                child_b.add_member(nid)

            groups[child_a_id] = child_a
            groups[child_b_id] = child_b

            if parent is not None:
                parent.remove_child(source.group_id)
                parent.add_child(child_a_id)
                parent.add_child(child_b_id)

            for cid, members in ((child_a_id, assigned_a), (child_b_id, assigned_b)):
                for nid in members:
                    node = self._get_node(nid)
                    if node is not None:
                        node.group_ids.discard(source.group_id)
                        node.group_ids.add(cid)
                        self._sync_node_level(nid)

            source.members.clear()
            source.core_node_ids = []
            source.status = "split_archived"
            source.split_children = [child_a_id, child_b_id]

            logger.info(
                f"[Hierarchy] Split {source.group_id} -> {child_a_id} ({len(assigned_a)}) "
                f"& {child_b_id} ({len(assigned_b)})"
            )
            return True, "split_executed"

    # ------------------------------------------------------------------
    # Auto-merge (< min_group_size)
    # ------------------------------------------------------------------

    def plan_group_merge(self, group_id: str) -> MergePlan | None:
        """
        Plan a merge when `0 < len(group.members) < min_group_size`.
        Prefers active siblings under the same parent; falls back to same-level active groups.
        """
        with self._lock:
            source = self._get_group(group_id)
            if source is None or source.status != "active":
                return None
            if len(source.members) == 0 or len(source.members) >= self.min_group_size:
                return None

            groups = self._get_groups()
            siblings: list[Group] = []
            same_level: list[Group] = []

            for cand in groups.values():
                if cand.group_id == source.group_id or cand.status != "active":
                    continue
                if cand.level != source.level:
                    continue
                if len(cand.members | source.members) > self.max_group_size:
                    continue
                if source.parent_id is not None and cand.parent_id == source.parent_id:
                    siblings.append(cand)
                else:
                    same_level.append(cand)

            pool = siblings if siblings else same_level
            if not pool:
                return None

            target = min(pool, key=lambda g: (len(g.members), g.group_id))
            return MergePlan(
                source_group_id=source.group_id,
                target_group_id=target.group_id,
                parent_id=source.parent_id,
                level=source.level,
                moved_members=sorted(source.members),
                trigger_reason=f"size_below_min:{len(source.members)}<{self.min_group_size}",
            )

    def execute_group_merge(self, plan: MergePlan) -> tuple[bool, str]:
        """Execute a MergePlan atomically under lock."""
        with self._lock:
            source = self._get_group(plan.source_group_id)
            target = self._get_group(plan.target_group_id)
            if source is None:
                return False, "source_group_not_found"
            if target is None:
                return False, "target_group_not_found"
            if source.group_id == target.group_id:
                return False, "cannot_merge_into_self"
            if source.status != "active":
                return False, f"source_group_not_active:{source.status}"
            if target.status != "active":
                return False, f"target_group_not_active:{target.status}"

            combined = source.members | target.members
            if len(combined) > self.max_group_size:
                return False, "merged_size_exceeds_max"

            moved = sorted(source.members)
            for nid in moved:
                target.add_member(nid)
                node = self._get_node(nid)
                if node is not None:
                    node.group_ids.discard(source.group_id)
                    node.group_ids.add(target.group_id)
                    self._sync_node_level(nid)

            if source.parent_id:
                parent = self._get_group(source.parent_id)
                if parent is not None:
                    parent.remove_child(source.group_id)

            source.members.clear()
            source.core_node_ids = []
            source.status = "merged"
            source.merged_into = target.group_id

            logger.info(
                f"[Hierarchy] Merged {source.group_id} ({len(moved)} members) into {target.group_id}"
            )
            return True, "merge_executed"

    # ------------------------------------------------------------------
    # Dual-layer core promotion / demotion / L_{i+2} auto-detachment
    # ------------------------------------------------------------------

    def submit_core_election_for_approval(
        self,
        child_group_id: str,
        elected_core_ids: list[str],
        outgoing_core_ids: list[str] | None = None,
    ) -> tuple[bool, CoreApprovalRequest | None, str]:
        """
        Submit elected core nodes of a group for parent-group approval (v1.1 §4).
        Root groups (no parent) are approved immediately.
        """
        with self._lock:
            child = self._get_group(child_group_id)
            if child is None:
                return False, None, "child_group_not_found"
            if child.status != "active":
                return False, None, f"child_group_not_active:{child.status}"

            elected = list(dict.fromkeys(e.strip() for e in elected_core_ids if isinstance(e, str) and e.strip()))
            if outgoing_core_ids is None:
                outgoing = [nid for nid in child.core_node_ids if nid not in elected]
            else:
                outgoing = list(
                    dict.fromkeys(o.strip() for o in outgoing_core_ids if isinstance(o, str) and o.strip())
                )

            req_id = f"core_apr_{uuid.uuid4().hex[:12]}"

            if not child.parent_id:
                child.update_core_nodes(elected)
                for nid in elected:
                    child.add_member(nid)
                    node = self._get_node(nid)
                    if node is not None:
                        node.group_ids.add(child.group_id)
                        self._sync_node_level(nid)
                req = CoreApprovalRequest(
                    request_id=req_id,
                    child_group_id=child.group_id,
                    parent_group_id=None,
                    level=child.level,
                    elected_core_ids=elected,
                    outgoing_core_ids=outgoing,
                    status="approved",
                    decided_by="root_auto_approval",
                    decision_reason="root_group_no_parent",
                )
                return True, req, "approved"

            parent = self._get_group(child.parent_id)
            if parent is None:
                return False, None, "parent_group_not_found"
            if parent.status != "active":
                return False, None, f"parent_group_not_active:{parent.status}"

            req = CoreApprovalRequest(
                request_id=req_id,
                child_group_id=child.group_id,
                parent_group_id=parent.group_id,
                level=child.level,
                elected_core_ids=elected,
                outgoing_core_ids=outgoing,
                status="pending_parent_approval",
            )
            self.pending_approvals[req_id] = req
            return True, req, "pending_parent_approval"

    def decide_core_approval(
        self,
        request_id: str,
        approver_id: str,
        approve: bool,
        reason: str = "",
        expected_parent_core_ids: Iterable[str] | None = None,
    ) -> tuple[bool, dict[str, Any], str]:
        """
        Approve or reject a pending core election request (fail-closed parent-core check).

        On approval:
        - Updates child group's `core_node_ids`.
        - Demotes defeated outgoing core nodes from parent (unless still core of another child).
        - Promotes elected core nodes into parent's `members`.
        - Enforces v1.1 §4 L_{i+2} auto-detachment: any promoted node belonging to >2 groups
          is automatically detached from its lowest-level group(s), removing both membership
          and core-node status there.
        """
        with self._lock:
            req = self.pending_approvals.get(request_id)
            if req is None:
                return False, {}, "request_not_found"
            if req.status != "pending_parent_approval":
                return False, {}, f"request_already_{req.status}"

            child = self._get_group(req.child_group_id)
            parent = self._get_group(req.parent_group_id)
            if child is None or child.status != "active":
                return False, {}, "child_group_not_active"
            if parent is None or parent.status != "active":
                return False, {}, "parent_group_not_active"

            if expected_parent_core_ids is not None:
                allowed = _normalize_expected_ids(expected_parent_core_ids)
                if not allowed:
                    return False, {}, "empty_expected_parent_core_ids"
            else:
                allowed = {cid.strip() for cid in parent.core_node_ids if isinstance(cid, str) and cid.strip()}
                if not allowed:
                    return False, {}, "parent_has_no_core_nodes"

            if not approver_id or approver_id.strip() not in allowed:
                return False, {}, "unauthorized_approver"

            if not approve:
                req.status = "rejected"
                req.decided_by = approver_id
                req.decision_reason = reason
                return (
                    True,
                    {
                        "status": "rejected",
                        "request_id": request_id,
                        "child_group_id": child.group_id,
                        "parent_group_id": parent.group_id,
                        "decided_by": approver_id,
                        "reason": reason,
                    },
                    "rejected",
                )

            # 1. Update child core nodes
            child.update_core_nodes(req.elected_core_ids)
            elected_set = set(req.elected_core_ids)

            # 2. Remove defeated outgoing core nodes from parent if not still core of another child
            demoted_from_parent: list[str] = []
            for nid in req.outgoing_core_ids:
                if nid in elected_set:
                    continue
                still_child_core = False
                for cid in parent.child_ids:
                    if cid == child.group_id:
                        continue
                    sibling = self._get_group(cid)
                    if sibling is not None and sibling.status == "active" and nid in sibling.core_node_ids:
                        still_child_core = True
                        break
                if not still_child_core:
                    if nid in parent.members:
                        parent.remove_member(nid)
                    if nid in parent.core_node_ids:
                        parent.core_node_ids = [c for c in parent.core_node_ids if c != nid]
                    node = self._get_node(nid)
                    if node is not None:
                        node.group_ids.discard(parent.group_id)
                        self._sync_node_level(nid)
                    demoted_from_parent.append(nid)

            # 3. Promote newly elected core nodes into parent & enforce L_{i+2} auto-detachment
            promoted_to_parent: list[str] = []
            detached_members: dict[str, list[str]] = {}
            groups = self._get_groups()

            for nid in req.elected_core_ids:
                child.add_member(nid)
                if nid not in parent.members:
                    parent.add_member(nid)
                    promoted_to_parent.append(nid)

                node = self._get_node(nid)
                if node is not None:
                    node.group_ids.add(child.group_id)
                    node.group_ids.add(parent.group_id)
                    member_gids = set(node.group_ids)
                else:
                    member_gids = {
                        gid
                        for gid, grp in groups.items()
                        if grp.status == "active" and (nid in grp.members or nid in grp.core_node_ids)
                    }
                    member_gids.add(child.group_id)
                    member_gids.add(parent.group_id)

                if len(member_gids) > 2:
                    # Detach lowest-level group(s) outside {child, parent} until <= 2
                    detach_candidates = [
                        gid for gid in member_gids if gid not in (child.group_id, parent.group_id)
                    ]
                    detach_candidates.sort(
                        key=lambda gid: (
                            (self._get_group(gid).level if self._get_group(gid) is not None else 0),
                            gid,
                        )
                    )
                    while len(member_gids) > 2 and detach_candidates:
                        drop_gid = detach_candidates.pop(0)
                        member_gids.discard(drop_gid)
                        drop_grp = self._get_group(drop_gid)
                        if drop_grp is not None:
                            drop_grp.remove_member(nid)
                            if nid in drop_grp.core_node_ids:
                                drop_grp.core_node_ids = [
                                    c for c in drop_grp.core_node_ids if c != nid
                                ]
                        if node is not None:
                            node.group_ids.discard(drop_gid)
                        detached_members.setdefault(nid, []).append(drop_gid)

                if node is not None:
                    self._sync_node_level(nid)

            req.status = "approved"
            req.decided_by = approver_id
            req.decision_reason = reason

            return (
                True,
                {
                    "status": "approved",
                    "request_id": request_id,
                    "child_group_id": child.group_id,
                    "parent_group_id": parent.group_id,
                    "elected_core_ids": list(req.elected_core_ids),
                    "promoted_to_parent": promoted_to_parent,
                    "demoted_from_parent": demoted_from_parent,
                    "detached_members": detached_members,
                    "decided_by": approver_id,
                },
                "approved",
            )

    # ------------------------------------------------------------------
    # Cross-group transfer directive
    # ------------------------------------------------------------------

    def execute_cross_group_transfer(
        self,
        directive: TransferDirective,
        crypto_service: Any = None,
        expected_superior_core_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """
        Transfer a node across groups under a common-ancestor superior group directive.
        Enforces ancestor authority, superior core auth, optional signature verification,
        source size >= min_group_size, and target size <= max_group_size.
        """
        with self._lock:
            from_grp = self._get_group(directive.from_group_id)
            to_grp = self._get_group(directive.to_group_id)
            issuer_grp = self._get_group(directive.issued_by_group_id)

            if from_grp is None or from_grp.status != "active":
                return False, "from_group_not_active"
            if to_grp is None or to_grp.status != "active":
                return False, "to_group_not_active"
            if issuer_grp is None or issuer_grp.status != "active":
                return False, "issuer_group_not_active"
            if from_grp.group_id == to_grp.group_id:
                return False, "same_source_and_target_group"
            if directive.node_id not in from_grp.members:
                return False, "node_not_in_source_group"

            # Issuer must be a strict ancestor of BOTH from_group and to_group
            if not (
                self.is_descendant(from_grp.group_id, issuer_grp.group_id)
                and self.is_descendant(to_grp.group_id, issuer_grp.group_id)
            ):
                return False, "issuer_not_common_ancestor"

            if expected_superior_core_ids is not None:
                allowed_cores = _normalize_expected_ids(expected_superior_core_ids)
                if not allowed_cores:
                    return False, "empty_expected_superior_core_ids"
            else:
                allowed_cores = {
                    cid.strip() for cid in issuer_grp.core_node_ids if isinstance(cid, str) and cid.strip()
                }
                if not allowed_cores:
                    return False, "issuer_group_has_no_core_nodes"

            if not directive.issued_by_node_id or directive.issued_by_node_id.strip() not in allowed_cores:
                return False, "unauthorized_superior_actor"

            if crypto_service is not None:
                pub_key = expected_public_key
                if pub_key is None:
                    actor_node = self._get_node(directive.issued_by_node_id)
                    pub_key = actor_node.public_key if actor_node is not None else ""
                ok, reason = directive.verify(crypto_service, pub_key)
                if not ok:
                    return False, reason

            if len(from_grp.members) - 1 < self.min_group_size:
                return False, "source_group_below_min_size"
            if directive.node_id not in to_grp.members and len(to_grp.members) + 1 > self.max_group_size:
                return False, "target_group_exceeds_max_size"

            from_grp.remove_member(directive.node_id)
            if directive.node_id in from_grp.core_node_ids:
                from_grp.core_node_ids = [c for c in from_grp.core_node_ids if c != directive.node_id]

            to_grp.add_member(directive.node_id)

            node = self._get_node(directive.node_id)
            if node is not None:
                node.group_ids.discard(from_grp.group_id)
                node.group_ids.add(to_grp.group_id)
                self._sync_node_level(directive.node_id)

            logger.info(
                f"[Hierarchy] Transferred {directive.node_id} from {from_grp.group_id} "
                f"to {to_grp.group_id} by {issuer_grp.group_id}/{directive.issued_by_node_id}"
            )
            return True, "transfer_executed"

    # ------------------------------------------------------------------
    # Fail-closed P2P event ingestion
    # ------------------------------------------------------------------

    def ingest_hierarchy_event(
        self,
        event_data: dict[str, Any] | HierarchyEvent,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """
        Fail-closed P2P entrypoint for `HierarchyEvent`.

        Handles `core_approval`, `group_split`, `group_merge`, and `cross_group_transfer`.
        Rejects invalid signatures, unauthorized actors, empty authority sets, and duplicate `event_id`.
        """
        with self._lock:
            try:
                event = (
                    event_data
                    if isinstance(event_data, HierarchyEvent)
                    else HierarchyEvent.from_dict(event_data)
                )
            except Exception as exc:
                return False, f"invalid_event:{exc}"

            if event.event_id in self.processed_event_ids:
                return False, "duplicate_event"

            caller_expected_ids: set[str] | None = None
            if expected_core_node_ids is not None:
                caller_expected_ids = _normalize_expected_ids(expected_core_node_ids)
                if not caller_expected_ids:
                    return False, "empty_expected_core_node_ids"

            # Verify outer signature, PEM key, and caller-provided constraints first.
            ok, reason = event.verify(
                crypto_service=crypto_service,
                expected_core_node_ids=caller_expected_ids,
                expected_public_key=expected_public_key,
            )
            if not ok:
                return False, reason

            def _resolve_intersected_cores(authority_gid: str | None) -> tuple[set[str] | None, str]:
                if not authority_gid:
                    return None, "authority_group_not_found"
                auth_grp = self._get_group(authority_gid)
                if auth_grp is None or auth_grp.status != "active":
                    return None, "authority_group_not_found"
                real_cores = {
                    cid.strip()
                    for cid in auth_grp.core_node_ids
                    if isinstance(cid, str) and cid.strip()
                }
                if not real_cores:
                    return None, "authority_group_has_no_core_nodes"
                if caller_expected_ids is not None:
                    intersected = real_cores & caller_expected_ids
                    if not intersected:
                        return None, "unauthorized_actor"
                    return intersected, "ok"
                return real_cores, "ok"

            etype = event.event_type.strip().lower()
            actor_id = event.actor_id.strip()

            if etype == "core_approval":
                action = str(event.payload.get("action", "decide")).lower()
                if action == "submit":
                    if event.parent_group_id and not self.is_descendant(event.group_id, event.parent_group_id):
                        return False, "unauthorized_parent_authority"
                    effective_core_ids, auth_err = _resolve_intersected_cores(
                        event.parent_group_id or event.group_id
                    )
                    if effective_core_ids is None:
                        return False, auth_err
                    if actor_id not in effective_core_ids:
                        return False, "unauthorized_actor"
                    elected = event.payload.get("elected_core_ids", [])
                    outgoing = event.payload.get("outgoing_core_ids")
                    exec_ok, _req, exec_reason = self.submit_core_election_for_approval(
                        child_group_id=event.group_id,
                        elected_core_ids=elected,
                        outgoing_core_ids=outgoing,
                    )
                elif event.payload.get("request_id"):
                    req_id = str(event.payload["request_id"])
                    pending_req = self.pending_approvals.get(req_id)
                    if pending_req is None:
                        return False, "request_not_found"
                    if pending_req.child_group_id != event.group_id:
                        return False, "approval_group_mismatch"
                    if event.parent_group_id and pending_req.parent_group_id != event.parent_group_id:
                        return False, "approval_parent_mismatch"
                    effective_core_ids, auth_err = _resolve_intersected_cores(pending_req.parent_group_id)
                    if effective_core_ids is None:
                        return False, auth_err
                    if actor_id not in effective_core_ids:
                        return False, "unauthorized_actor"
                    exec_ok, _res, exec_reason = self.decide_core_approval(
                        request_id=req_id,
                        approver_id=event.actor_id,
                        approve=bool(event.payload.get("approve", False)),
                        reason=str(event.payload.get("reason", "")),
                        expected_parent_core_ids=effective_core_ids,
                    )
                else:
                    return False, "invalid_core_approval_payload"

            elif etype == "group_split":
                if event.parent_group_id and not self.is_descendant(event.group_id, event.parent_group_id):
                    return False, "unauthorized_parent_authority"
                effective_core_ids, auth_err = _resolve_intersected_cores(
                    event.parent_group_id or event.group_id
                )
                if effective_core_ids is None:
                    return False, auth_err
                if actor_id not in effective_core_ids:
                    return False, "unauthorized_actor"
                plan_data = event.payload.get("plan")
                if isinstance(plan_data, dict):
                    try:
                        plan = SplitPlan.from_dict(plan_data)
                    except Exception as exc:
                        return False, f"invalid_split_plan:{exc}"
                else:
                    raw_new_ids = event.payload.get("new_ids")
                    new_ids = (str(raw_new_ids[0]), str(raw_new_ids[1])) if isinstance(raw_new_ids, (list, tuple)) and len(raw_new_ids) == 2 else None
                    try:
                        plan = self.plan_group_split(
                            group_id=event.group_id,
                            reputation_scores=event.payload.get("reputation_scores"),
                            new_ids=new_ids,
                        )
                    except ValueError as exc:
                        return False, f"invalid_split_params:{exc}"
                if plan is None:
                    return False, "split_not_needed"
                if plan.source_group_id != event.group_id:
                    return False, "plan_group_mismatch"
                exec_ok, exec_reason = self.execute_group_split(plan)

            elif etype == "group_merge":
                if event.parent_group_id and not self.is_descendant(event.group_id, event.parent_group_id):
                    return False, "unauthorized_parent_authority"
                effective_core_ids, auth_err = _resolve_intersected_cores(
                    event.parent_group_id or event.group_id
                )
                if effective_core_ids is None:
                    return False, auth_err
                if actor_id not in effective_core_ids:
                    return False, "unauthorized_actor"
                plan_data = event.payload.get("plan")
                if isinstance(plan_data, dict):
                    try:
                        plan = MergePlan.from_dict(plan_data)
                    except Exception as exc:
                        return False, f"invalid_merge_plan:{exc}"
                else:
                    plan = self.plan_group_merge(event.group_id)
                if plan is None:
                    return False, "merge_not_needed"
                if plan.source_group_id != event.group_id:
                    return False, "plan_group_mismatch"
                exec_ok, exec_reason = self.execute_group_merge(plan)

            elif etype == "cross_group_transfer":
                raw_directive = event.payload.get("directive")
                d_data = raw_directive if isinstance(raw_directive, dict) else event.payload
                try:
                    directive = TransferDirective.from_dict(d_data)
                except Exception as exc:
                    return False, f"invalid_transfer_directive:{exc}"
                if directive.issued_by_node_id.strip() != actor_id:
                    return False, "directive_actor_mismatch"
                if event.parent_group_id and directive.issued_by_group_id != event.parent_group_id:
                    return False, "directive_authority_mismatch"
                effective_core_ids, auth_err = _resolve_intersected_cores(directive.issued_by_group_id)
                if effective_core_ids is None:
                    return False, auth_err
                if actor_id not in effective_core_ids:
                    return False, "unauthorized_actor"
                exec_ok, exec_reason = self.execute_cross_group_transfer(
                    directive=directive,
                    crypto_service=None,
                    expected_superior_core_ids=effective_core_ids,
                )

            else:
                return False, f"unsupported_event_type:{event.event_type}"

            if exec_ok:
                self.processed_event_ids[event.event_id] = None
                while len(self.processed_event_ids) > MAX_PROCESSED_EVENT_IDS:
                    self.processed_event_ids.popitem(last=False)
                self.event_log.append(event.to_dict())
            return exec_ok, exec_reason
