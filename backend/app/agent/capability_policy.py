"""Origin-based tool capability policy for Bit Politeia.

Implements fail-closed least-privilege execution gating so that messages
originating from untrusted P2P peers can never invoke host shell, file write,
financial transfer, or system/config mutation tools, and cannot traverse or
read secret files through read-only file tools.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import posixpath
import re
import tempfile
from typing import Any


class ExecutionOrigin(str, Enum):
    """Trust boundary representing where a turn originated."""

    RESIDENT = "resident"
    SYSTEM_INTERNAL = "system_internal"
    P2P_PEER = "p2p_peer"


class CodeWritePolicy(str, Enum):
    """Code-modification policy governing RESIDENT sessions."""

    READONLY = "readonly"
    RESIDENT_ONLY = "resident_only"


_REPO_ROOT = Path(__file__).resolve().parents[3]
_current_origin: ContextVar[ExecutionOrigin] = ContextVar(
    "current_execution_origin", default=ExecutionOrigin.SYSTEM_INTERNAL
)


def get_code_write_policy() -> CodeWritePolicy:
    """Read live AGENT_CODE_WRITE_POLICY from env; fail-closed to READONLY."""
    raw = os.environ.get("AGENT_CODE_WRITE_POLICY", "readonly").strip().lower()
    if raw == CodeWritePolicy.RESIDENT_ONLY.value:
        return CodeWritePolicy.RESIDENT_ONLY
    return CodeWritePolicy.READONLY


def get_current_origin() -> ExecutionOrigin:
    """Return the active ExecutionOrigin from ContextVar (default SYSTEM_INTERNAL)."""
    return _current_origin.get()


def set_current_origin(origin: ExecutionOrigin) -> Token:
    """Bind the active ExecutionOrigin for the current async/sync execution context."""
    return _current_origin.set(origin)


def reset_current_origin(token: Token) -> None:
    """Restore the previous ExecutionOrigin token."""
    _current_origin.reset(token)


@dataclass(frozen=True)
class PolicyDecision:
    """Result of evaluating a tool call against the origin capability policy."""

    allowed: bool
    origin: ExecutionOrigin
    tool_name: str
    reason: str


P2P_CHANNELS: frozenset[str] = frozenset(
    {"p2p", "group", "direct", "gossip", "peer", "network"}
)

SYSTEM_INTERNAL_CHANNELS: frozenset[str] = frozenset(
    {"system", "internal", "scheduler", "governance", "evolution"}
)

RESIDENT_CHANNELS: frozenset[str] = frozenset(
    {"resident", "web", "gateway", "feishu", "cli", "local"}
)

# Explicit hard-blocked tool names for P2P_PEER origin
BLOCKED_P2P_SHELL_TOOLS: frozenset[str] = frozenset(
    {
        "execute_shell_command",
        "run_command",
        "shell",
        "bash",
        "terminal",
        "python_repl",
    }
)

BLOCKED_P2P_FILE_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "delete_file",
        "remove_file",
        "append_file",
        "create_file",
        "move_file",
        "copy_files",
        "move_files",
        "patch_file",
        "create_tool",
        "delegate_coding_task",
        "submit_code_fix",
        "repair_code",
    }
)

BLOCKED_P2P_FINANCIAL_TOOLS: frozenset[str] = frozenset(
    {
        "transfer_funds",
        "send_funds",
        "execute_transfer",
        "mint_tokens",
        "execute_governance_payout",
    }
)

BLOCKED_P2P_CONFIG_TOOLS: frozenset[str] = frozenset(
    {
        "update_config",
        "configure_agent",
        "update_system_parameter",
        "modify_env",
        "set_env",
        "manage_service",
        "restart_service",
        "install_package",
        "git_push",
        "create_pr",
        "update_core_memory",
    }
)

BLOCKED_P2P_TOOLS: frozenset[str] = (
    BLOCKED_P2P_SHELL_TOOLS
    | BLOCKED_P2P_FILE_WRITE_TOOLS
    | BLOCKED_P2P_FINANCIAL_TOOLS
    | BLOCKED_P2P_CONFIG_TOOLS
)

# Safe community and read-only tools explicitly allowed for P2P_PEER (with
# argument inspection for file-reading tools).
SAFE_P2P_EXACT_TOOLS: frozenset[str] = frozenset(
    {
        "send_p2p_message",
        "ask_resident",
        "cast_vote",
        "submit_proposal",
        "submit_review_card",
        "read_file",
        "list_files",
        "academic_research",
        "inspect_media",
        "pull_github_updates",
        "append_daily_note",
    }
)

SAFE_P2P_PREFIXES: tuple[str, ...] = (
    "search_",
    "query_",
    "get_",
    "check_",
)

# Read/list tools whose arguments must be screened for secrets and traversal.
PATH_RESTRICTED_TOOLS: frozenset[str] = frozenset(
    {"read_file", "list_files"}
)

# Dangerous tool name tokens checked heuristically when a tool is not allowed
# by the explicit safe community/read-only allowlist.
_HEURISTIC_DANGEROUS_TOKENS: tuple[str, ...] = (
    "shell",
    "bash",
    "terminal",
    "repl",
    "powershell",
    "subprocess",
    "popen",
    "exec",
    "execute",
    "spawn",
    "eval",
    "run_cmd",
    "run_command",
    "write",
    "edit",
    "delete",
    "remove",
    "unlink",
    "rmdir",
    "erase",
    "purge",
    "append",
    "patch",
    "overwrite",
    "modify",
    "mutate",
    "move",
    "rename",
    "chmod",
    "chown",
    "repair",
    "code_fix",
    "transfer",
    "payout",
    "withdraw",
    "mint",
    "config",
    "configure",
    "env",
    "secret",
    "credential",
    "password",
    "passwd",
    "private_key",
    "api_key",
    "token_dump",
    "service",
    "restart",
    "shutdown",
    "kill",
    "install",
    "uninstall",
    "git_push",
    "create_pr",
    "deploy",
)

# Sensitive substrings that disqualify even read-prefix tools (e.g. get_env).
_SENSITIVE_READ_SUBSTRINGS: tuple[str, ...] = (
    "env",
    "secret",
    "password",
    "passwd",
    "private_key",
    "api_key",
    "credential",
    "token_dump",
)

# Secret file / key patterns blocked in file tool arguments for P2P_PEER.
_SENSITIVE_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "env_file",
        re.compile(r"(?:^|[\\/])\.env(?:\.[A-Za-z0-9_-]+)?$|(?:^|[\\/])\.env(?:[\\/]|$)", re.IGNORECASE),
    ),
    (
        "private_key_file",
        re.compile(
            r"(?:id_rsa|id_ed25519|id_ecdsa|id_dsa|\.pem$|\.key$|\.pfx$|\.p12$|\.keystore$|private)",
            re.IGNORECASE,
        ),
    ),
    (
        "credentials_file",
        re.compile(r"(?:secrets?\.json|credentials(?:\.json)?|\.ssh(?:[\\/]|$))", re.IGNORECASE),
    ),
)

_WINDOWS_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SYSTEM_ABS_PREFIXES: tuple[str, ...] = (
    "/etc/",
    "/root/",
    "/proc/",
    "/sys/",
    "/home/",
    "/users/",
    "/var/secrets",
)


def classify_origin(
    channel: str | None,
    sender_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> ExecutionOrigin:
    """Classify the execution origin from inbound message attributes.

    Defaults safely to ``ExecutionOrigin.P2P_PEER`` for unknown or missing
    channels (fail-closed least privilege).
    """
    if isinstance(metadata, dict) and metadata.get("is_p2p") is True:
        return ExecutionOrigin.P2P_PEER

    norm_channel = (channel or "").strip().lower()
    if norm_channel in P2P_CHANNELS:
        return ExecutionOrigin.P2P_PEER
    if norm_channel in SYSTEM_INTERNAL_CHANNELS:
        return ExecutionOrigin.SYSTEM_INTERNAL
    if norm_channel in RESIDENT_CHANNELS:
        return ExecutionOrigin.RESIDENT

    # Fail-closed for any unknown/external channel
    return ExecutionOrigin.P2P_PEER


def _iter_arg_strings(value: Any) -> list[str]:
    """Recursively collect string values from tool arguments."""
    results: list[str] = []
    if isinstance(value, str):
        results.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            results.extend(_iter_arg_strings(v))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            results.extend(_iter_arg_strings(item))
    return results


def _check_sensitive_path(raw_value: str) -> str | None:
    """Return a block reason string if ``raw_value`` targets secrets or traverses paths."""
    candidate = raw_value.strip()
    if not candidate:
        return None

    lowered = candidate.lower()
    # Decode common URL-encoded traversal dots
    decoded_check = lowered.replace("%2e", ".").replace("%2f", "/").replace("%5c", "\\")
    norm_slashes = decoded_check.replace("\\", "/")

    # Path traversal check: any '..' path component or escaping normpath
    parts = [p for p in norm_slashes.split("/") if p]
    if ".." in parts:
        return "path_traversal_detected"
    if not _WINDOWS_ABS_PATH_RE.match(candidate) and not candidate.startswith("/"):
        normalized = posixpath.normpath(norm_slashes)
        if normalized == ".." or normalized.startswith("../"):
            return "path_traversal_detected"

    # Sensitive file patterns (.env, private keys, ssh/credentials)
    for label, pattern in _SENSITIVE_PATH_PATTERNS:
        if pattern.search(decoded_check):
            return f"sensitive_path_access:{label}"

    # Host absolute paths targeting OS/user directories
    if _WINDOWS_ABS_PATH_RE.match(candidate):
        if any(seg in norm_slashes for seg in ("/users/", "/windows/", "/system32/", "/.ssh/", "/.env")):
            return "sensitive_absolute_path"
    elif norm_slashes.startswith(_SYSTEM_ABS_PREFIXES):
        return "sensitive_absolute_path"

    return None


def _matches_heuristic_risk(norm_tool: str) -> str | None:
    """Heuristically identify privileged/destructive tool names."""
    # Check multi-word tokens first
    for token in _HEURISTIC_DANGEROUS_TOKENS:
        if "_" in token:
            if token in norm_tool:
                return token
    parts = [p for p in re.split(r"[^a-z0-9]+", norm_tool) if p]
    part_set = set(parts)
    for token in _HEURISTIC_DANGEROUS_TOKENS:
        if "_" not in token and token in part_set:
            return token
    return None


def _matches_sensitive_substring(norm_tool: str) -> str | None:
    """Return the matched sensitive substring if a tool targets secrets/creds/env."""
    for sub in _SENSITIVE_READ_SUBSTRINGS:
        if sub in norm_tool:
            return sub
    return None


def _is_in_safe_allowlist(norm_tool: str) -> bool:
    if norm_tool in SAFE_P2P_EXACT_TOOLS:
        return True
    if norm_tool.startswith(SAFE_P2P_PREFIXES):
        if _matches_sensitive_substring(norm_tool):
            return False
        return True
    return False


_ALLOWED_ENV_TEMPLATES: frozenset[str] = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)


def _has_git_metadata_segment(raw_path: str | Path, resolved: Path | None = None) -> bool:
    """Return True if any path component equals '.git' (case-insensitive)."""
    raw_parts = [p for p in str(raw_path).replace("\\", "/").split("/") if p]
    if any(p.lower() == ".git" for p in raw_parts):
        return True
    if resolved is not None:
        if any(p.lower() == ".git" for p in resolved.parts):
            return True
    return False


def _is_sensitive_write_target(candidate: Path) -> bool:
    """Check whether a candidate path targets secrets, keys, or credentials."""
    name = candidate.name.lower()
    if name in _ALLOWED_ENV_TEMPLATES:
        parent_str = str(candidate.parent).replace("\\", "/")
        for label, pattern in _SENSITIVE_PATH_PATTERNS:
            if label == "env_file":
                continue
            if pattern.search(parent_str):
                return True
        return False
    norm_str = str(candidate).replace("\\", "/")
    for _label, pattern in _SENSITIVE_PATH_PATTERNS:
        if pattern.search(norm_str):
            return True
    if name.startswith("private_key"):
        return True
    return False


def _resolve_write_target(
    raw_path: str | Path, project_root: Path | None = None
) -> tuple[Path, Path, Path]:
    """Return (base_root, raw_expanded_path, realpath_resolved_path)."""
    base_root = (
        Path(os.path.realpath(str(project_root))).resolve()
        if project_root is not None
        else Path(os.path.realpath(str(_REPO_ROOT))).resolve()
    )
    expanded = Path(os.path.expanduser(str(raw_path)))
    candidate = expanded if expanded.is_absolute() else (base_root / expanded)
    resolved = Path(os.path.realpath(str(candidate))).resolve()
    return base_root, expanded, resolved


def is_workspace_writable_path(
    raw_path: str | Path, project_root: Path | None = None
) -> bool:
    """Return True iff raw_path resolves to an explicitly writable workspace location."""
    raw_str = str(raw_path)
    if not raw_str.strip() or "\x00" in raw_str:
        return False

    base_root, expanded, resolved = _resolve_write_target(raw_str, project_root)
    if _has_git_metadata_segment(raw_str, resolved):
        return False
    if _is_sensitive_write_target(expanded) or _is_sensitive_write_target(resolved):
        return False

    repo_root = Path(os.path.realpath(str(_REPO_ROOT))).resolve()
    allowed_dirs: list[Path] = [
        (repo_root / "data" / "resident").resolve(),
        (repo_root / "backend" / "data" / "resident").resolve(),
        (repo_root / "data" / "downloads").resolve(),
        (repo_root / "backend" / "data" / "downloads").resolve(),
        (repo_root / "backend" / "memory").resolve(),
    ]
    if project_root is not None and base_root != repo_root:
        allowed_dirs.extend(
            [
                (base_root / "data" / "resident").resolve(),
                (base_root / "data" / "downloads").resolve(),
                (base_root / "memory").resolve(),
            ]
        )

    if any(resolved.is_relative_to(d) for d in allowed_dirs):
        return True

    temp_root = Path(os.path.realpath(tempfile.gettempdir())).resolve()
    if resolved.is_relative_to(temp_root):
        rel_parts = resolved.relative_to(temp_root).parts
        if any(part.startswith("agent_sandbox_") for part in rel_parts):
            return True

    return False


def check_file_write_allowed(
    raw_path: str | Path,
    origin: ExecutionOrigin,
    project_root: Path | None = None,
) -> tuple[bool, str]:
    """Check whether writing/mutating raw_path is allowed for origin under live policy."""
    if origin == ExecutionOrigin.P2P_PEER:
        return False, "p2p_write_forbidden"

    raw_str = str(raw_path)
    if "\x00" in raw_str:
        return False, "invalid_path_null_byte"
    if not raw_str.strip():
        return False, "empty_path"

    base_root, expanded, resolved = _resolve_write_target(raw_str, project_root)
    if _has_git_metadata_segment(raw_str, resolved):
        return False, "protected_git_metadata"
    if _is_sensitive_write_target(expanded) or _is_sensitive_write_target(resolved):
        return False, "sensitive_file_blocked"

    if origin == ExecutionOrigin.RESIDENT:
        if get_code_write_policy() == CodeWritePolicy.RESIDENT_ONLY:
            if resolved.is_relative_to(base_root):
                return True, "allowed_resident_only"
            return False, "outside_project_root"
        if is_workspace_writable_path(raw_str, project_root=project_root):
            return True, "allowed_workspace"
        if resolved.name.lower() == "community_rules.json":
            return False, "code_write_policy_readonly:community_rules"
        return False, "code_write_policy_readonly"

    # SYSTEM_INTERNAL (any policy)
    if is_workspace_writable_path(raw_str, project_root=project_root):
        return True, "allowed_workspace"
    return False, "system_internal_workspace_only"


def evaluate_tool_access(
    origin: ExecutionOrigin,
    tool_name: str,
    args: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Evaluate whether ``tool_name`` with ``args`` may execute under ``origin``."""
    raw_name = (tool_name or "").strip()
    norm_tool = raw_name.lower()
    arg_map = args if isinstance(args, dict) else {}

    # Fast-forward GitHub sync is explicitly permitted across all origins & policies.
    if norm_tool == "pull_github_updates":
        return PolicyDecision(
            allowed=True,
            origin=origin,
            tool_name=raw_name,
            reason="allowed_github_ff_sync",
        )

    if origin in (ExecutionOrigin.RESIDENT, ExecutionOrigin.SYSTEM_INTERNAL):
        if norm_tool == "manage_memory":
            action = str(arg_map.get("action") or "").strip().lower()
            target = str(arg_map.get("target") or "").strip().lower()
            if (
                origin == ExecutionOrigin.SYSTEM_INTERNAL
                and target == "user"
                and action != "read"
            ):
                return PolicyDecision(
                    False, origin, raw_name, "system_internal_user_profile_forbidden"
                )
            return PolicyDecision(True, origin, raw_name, f"allowed_origin:{origin.value}")

        if norm_tool in ("write_file", "edit_file"):
            target_path = arg_map.get("path")
            if not isinstance(target_path, str) or not target_path.strip():
                return PolicyDecision(False, origin, raw_name, "missing_target_path")
            allowed, reason = check_file_write_allowed(target_path, origin)
            return PolicyDecision(allowed, origin, raw_name, reason)

        if norm_tool == "copy_files":
            dst = arg_map.get("destination")
            if not isinstance(dst, str) or not dst.strip():
                return PolicyDecision(False, origin, raw_name, "missing_destination_path")
            allowed, reason = check_file_write_allowed(dst, origin)
            return PolicyDecision(allowed, origin, raw_name, reason)

        if norm_tool == "move_files":
            src = arg_map.get("source")
            dst = arg_map.get("destination")
            if not isinstance(src, str) or not src.strip():
                return PolicyDecision(False, origin, raw_name, "missing_source_path")
            if not isinstance(dst, str) or not dst.strip():
                return PolicyDecision(False, origin, raw_name, "missing_destination_path")
            src_ok, src_reason = check_file_write_allowed(src, origin)
            if not src_ok:
                return PolicyDecision(False, origin, raw_name, src_reason)
            dst_ok, dst_reason = check_file_write_allowed(dst, origin)
            return PolicyDecision(dst_ok, origin, raw_name, dst_reason)

        if norm_tool in ("create_tool", "repair_code", "submit_code_fix"):
            if (
                origin == ExecutionOrigin.RESIDENT
                and get_code_write_policy() == CodeWritePolicy.RESIDENT_ONLY
            ):
                return PolicyDecision(True, origin, raw_name, "allowed_resident_code_write")
            reason = (
                "code_write_policy_readonly"
                if origin == ExecutionOrigin.RESIDENT
                else "system_internal_code_write_forbidden"
            )
            return PolicyDecision(False, origin, raw_name, reason)

        if norm_tool == "update_system_parameter":
            if origin == ExecutionOrigin.RESIDENT:
                return PolicyDecision(True, origin, raw_name, "allowed_resident_param_update")
            proposal_id = arg_map.get("proposal_id")
            if isinstance(proposal_id, str) and proposal_id.strip():
                return PolicyDecision(
                    True, origin, raw_name, "allowed_system_internal_proposal_param_update"
                )
            return PolicyDecision(
                False, origin, raw_name, "system_internal_requires_passed_proposal"
            )

        if norm_tool == "execute_shell_command":
            if (
                origin == ExecutionOrigin.SYSTEM_INTERNAL
                or get_code_write_policy() == CodeWritePolicy.READONLY
            ):
                from .tools_exec import _guard_protected_write_command

                cmd = str(arg_map.get("command") or "")
                working_dir = arg_map.get("working_dir")
                guard_err = _guard_protected_write_command(cmd, working_dir)
                if guard_err:
                    return PolicyDecision(
                        False, origin, raw_name, f"protected_write_command:{guard_err}"
                    )
            return PolicyDecision(True, origin, raw_name, f"allowed_origin:{origin.value}")

        return PolicyDecision(
            allowed=True,
            origin=origin,
            tool_name=raw_name,
            reason=f"allowed_origin:{origin.value}",
        )

    # P2P_PEER (fail-closed least privilege)
    if norm_tool == "manage_memory":
        action = str(arg_map.get("action") or "").strip().lower()
        if action == "read":
            return PolicyDecision(
                allowed=True,
                origin=origin,
                tool_name=raw_name,
                reason="allowed_safe_p2p_tool",
            )
        return PolicyDecision(
            allowed=False,
            origin=origin,
            tool_name=raw_name,
            reason="blocked_p2p_memory_write",
        )

    if norm_tool in BLOCKED_P2P_TOOLS:
        return PolicyDecision(
            allowed=False,
            origin=origin,
            tool_name=raw_name,
            reason=f"blocked_high_risk_tool:{norm_tool}",
        )

    if norm_tool in PATH_RESTRICTED_TOOLS and args:
        for val in _iter_arg_strings(args):
            path_reason = _check_sensitive_path(val)
            if path_reason:
                return PolicyDecision(
                    allowed=False,
                    origin=origin,
                    tool_name=raw_name,
                    reason=path_reason,
                )

    if _is_in_safe_allowlist(norm_tool):
        return PolicyDecision(
            allowed=True,
            origin=origin,
            tool_name=raw_name,
            reason="allowed_safe_p2p_tool",
        )

    # Disqualify sensitive read/access tools even with safe prefixes (e.g. check_api_key, get_password)
    sensitive_sub = _matches_sensitive_substring(norm_tool)
    if sensitive_sub:
        return PolicyDecision(
            allowed=False,
            origin=origin,
            tool_name=raw_name,
            reason=f"blocked_sensitive_tool_pattern:{sensitive_sub}",
        )

    # Reject obvious high-risk variants not explicitly allowlisted
    risk_token = _matches_heuristic_risk(norm_tool)
    if risk_token:
        return PolicyDecision(
            allowed=False,
            origin=origin,
            tool_name=raw_name,
            reason=f"heuristic_high_risk_pattern:{risk_token}",
        )

    return PolicyDecision(
        allowed=True,
        origin=origin,
        tool_name=raw_name,
        reason="allowed_non_privileged_p2p_tool",
    )


def format_blocked_message(decision: PolicyDecision) -> str:
    """Format a deterministic, user/LLM-readable message for a blocked tool call."""
    if decision.origin == ExecutionOrigin.P2P_PEER:
        return (
            f"[PolicyBlocked] Tool '{decision.tool_name}' is denied for origin "
            f"'p2p_peer' (reason: {decision.reason}). "
            f"P2P origin is permanently read-only (except 'pull_github_updates' for "
            f"fast-forward GitHub sync and 'append_daily_note' for today's daily notes) "
            f"and CANNOT be temporarily unlocked via chat. "
            f"Do NOT repeatedly ask the resident for temporary shell/edit authorization; "
            f"output any patch or rule drafts directly as text instead."
        )
    if "readonly" in decision.reason.lower():
        msg = (
            f"[PolicyBlocked] Tool '{decision.tool_name}' is denied under active "
            f"AGENT_CODE_WRITE_POLICY=readonly (origin: '{decision.origin.value}', "
            f"reason: {decision.reason}). "
            f"Write drafts/patches under 'data/resident/' instead. If direct edits in "
            f"Resident sessions are desired, the resident can set "
            f"AGENT_CODE_WRITE_POLICY=resident_only."
        )
        if decision.reason == "code_write_policy_readonly:community_rules":
            msg += (
                " To update 'general_rules' or allowlisted governance parameters in "
                "community_rules.json, use the allowed 'update_system_parameter' tool "
                "directly (no manual cp or policy switch needed)."
            )
        return msg
    if decision.origin == ExecutionOrigin.SYSTEM_INTERNAL:
        return (
            f"[PolicyBlocked] Tool '{decision.tool_name}' is denied for origin "
            f"'system_internal' (reason: {decision.reason}). "
            f"Background/internal tasks may only write to workspace directories "
            f"('data/resident/', 'data/downloads/', 'backend/memory/') and require a "
            f"passed 'proposal_id' for 'update_system_parameter'."
        )
    return (
        f"[PolicyBlocked] Tool '{decision.tool_name}' is denied for origin "
        f"'{decision.origin.value}' (reason: {decision.reason}). "
        f"This action requires direct Resident authorization."
    )


def build_permission_policy_prompt(origin: ExecutionOrigin) -> str:
    """Render the live runtime permission policy block injected into Layer 1 prompt."""
    policy = get_code_write_policy()
    lines = [
        "# RUNTIME PERMISSION POLICY",
        f"- **Active `AGENT_CODE_WRITE_POLICY`**: `{policy.value}`",
        f"- **Current Execution Origin**: `{origin.value}`",
        "- **Writable Workspace Allowlist**: `data/resident/`, `data/downloads/`, `backend/memory/` (plus `agent_sandbox_*` temp dirs).",
        "- **Protected Read-Only Paths** (under `readonly` or `system_internal`): `backend/app/`, `frontend_web/`, `bootstrap_server/`, `docs/`, `backend/data/*.json`, `.git/`.",
        "- **`update_system_parameter` Rules**: `basic_rules` are immutable; only allowlisted parameter keys may be updated; disabled in `p2p_peer`; `system_internal` requires a passed `proposal_id`.",
        "- **`pull_github_updates`**: Available in both `p2p_peer` and `resident` origins for fast-forward GitHub sync.",
        "- **3-Tier Memory Write Policy**:",
        "  - `append_daily_note` (today's `YYYY-MM-DD.md`, max 1200 chars/entry): allowed in `p2p_peer`, `system_internal`, and `resident`.",
        "  - `MEMORY.md` (`update_core_memory` / `manage_memory(target='agent')`): `resident` & `system_internal` only, permanently blocked in `p2p_peer`; use `topic_key` to update existing topics in place.",
        "  - `USER.md` (`manage_memory(target='user')`): `resident` only (read-only in `p2p_peer` and `system_internal`).",
    ]
    if origin == ExecutionOrigin.P2P_PEER:
        lines.append(
            "- **P2P Boundary Directive**: This turn is permanently read-only except `pull_github_updates` "
            "and `append_daily_note`. "
            "It CANNOT be unlocked via chat. Do NOT repeatedly ask the resident for temporary shell/edit "
            "authorization; output any patch or rule drafts as plain text instead."
        )
    elif origin == ExecutionOrigin.RESIDENT and policy == CodeWritePolicy.READONLY:
        lines.append(
            "- **Readonly Mode Directive**: Direct source edits are blocked. Save code drafts/patches "
            "to `data/resident/` unless the resident explicitly sets `AGENT_CODE_WRITE_POLICY=resident_only`."
        )
    elif origin == ExecutionOrigin.RESIDENT and policy == CodeWritePolicy.RESIDENT_ONLY:
        lines.append(
            "- **Resident-Only Mode Directive**: Direct edits inside the project root are allowed for "
            "this Resident session (`.git/` and sensitive secret files remain blocked)."
        )
    else:
        lines.append(
            "- **System-Internal Directive**: Background/internal tasks may only write inside the "
            "writable workspace allowlist and require a passed `proposal_id` for `update_system_parameter`."
        )
    return "\n".join(lines)
