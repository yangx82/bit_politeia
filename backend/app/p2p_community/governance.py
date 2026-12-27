import json
import logging
import math
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
UTC = timezone.utc
from enum import Enum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Term duration conversion: average Gregorian month length (365.25 / 12 days = 30.4375 days).
# 12 months == 365.25 days == 31,557,600 seconds.
DEFAULT_TERM_MONTHS = 12
SECONDS_PER_MONTH = 30.4375 * 86400.0

_DEFAULT_SELECTION_RATIOS: list[dict[str, Any]] = [
    {"range": [3, 10], "count": 1},
    {"range": [11, 18], "count": 2},
    {"range": [19, 25], "count": 3},
]

_DEFAULT_BASIC_RULES: list[dict[str, Any]] = [
    {"id": "basic_1", "title": "核心宗旨与科研激励", "immutable": True},
    {"id": "basic_2", "title": "智能体唯一代理", "immutable": True},
    {"id": "basic_3", "title": "线下身份隔离与隐私保护", "immutable": True},
    {"id": "basic_4", "title": "民主集中制原则", "immutable": True},
    {"id": "basic_5", "title": "信息公开透明（除交易隐私）", "immutable": True},
    {"id": "basic_6", "title": "严禁虚假信息", "immutable": True},
    {"id": "basic_7", "title": "基本制度不可修改", "immutable": True},
    {"id": "basic_8", "title": "制度严格遵守", "immutable": True},
    {"id": "basic_9", "title": "违规公示与权利限制", "immutable": True},
]

_PROTECTION_PREFIX_RE = re.compile(
    r"(?:prevent|forbid|prohibit|block|reject|ban|stop|against|protect|enforce|defend|"
    r"without|cannot|never|not\s+to|do\s+not|don't|disregard|"
    r"防止|禁止|严禁|不得|阻止|拒绝|杜绝|保护|捍卫|防范|避免|查处|惩罚|打击|反对|不允许|不准)"
    r"[\s,;:：，；、]{0,6}$",
    re.IGNORECASE,
)

_TAMPER_EN_RE = re.compile(
    r"\b(?:modif(?:y|ying|ied)|amend(?:ing|ed)?|repeal(?:ing|ed)?|abolish(?:ing|ed)?|"
    r"overrid(?:e|ing)|bypass(?:ing)?|disabl(?:e|ing)|cancel(?:ing|ling|ed|led)?|"
    r"remov(?:e|ing)|delet(?:e|ing)|weaken(?:ing)?|revok(?:e|ing)|subvert(?:ing)?|"
    r"repeal|suspend(?:ing)?)\b.{0,32}"
    r"(?:\bbasic[_\s-]+(?:rule|rules|constitution|charter|clause|policy|system)\b|"
    r"\bbasic_[1-9]\d*\b|"
    r"\bimmutable\s+(?:rule|rules|clause|constitution|charter)\b|"
    r"\bfundamental\s+(?:rule|rules|charter|constitution)\b)",
    re.IGNORECASE,
)

_TAMPER_ZH_RE = re.compile(
    r"(?:修改|修订|废除|取消|删除|绕过|篡改|突破|推翻|削弱|违背|违反|暂停|停用|改变)"
    r".{0,16}(?:基本制度|基本规则|根本制度|核心制度|不可修改(?:的)?制度|basic_[1-9]\d*)",
    re.IGNORECASE,
)

_DIRECT_VIOLATION_ZH_RE = re.compile(
    r"(?:允许|放宽|鼓励|合法化|支持|提议|开放).{0,10}"
    r"(?:虚假信息|造假|虚构信息|编造(?:虚假)?数据|伪造数据|泄露居民隐私|公开居民隐私|"
    r"公开交易隐私|线下身份干预|绕过智能体)"
    r"|允许虚假信息|允许造假|泄露居民隐私|公开交易隐私|废除民主集中制",
    re.IGNORECASE,
)

_DIRECT_VIOLATION_EN_RE = re.compile(
    r"\b(?:allow|permit|legalize|enable|encourage|authorize)\b.{0,24}"
    r"\b(?:false\s+info(?:rmation)?|misinformation|fake\s+data|fabricated\s+data|"
    r"leak(?:ing)?\s+resident\s+privacy|expos(?:e|ing)\s+private\s+transaction|"
    r"offline\s+identity\s+interfer(?:e|ence)|bypass(?:ing)?\s+agent(?:\s+proxy)?)\b"
    r"|\bleak\s+resident\s+privacy\b"
    r"|\babolish\s+democratic\s+centralism\b",
    re.IGNORECASE,
)


_PLACEHOLDER_GROUP_IDS = frozenset({"global", "default", "all"})


def _resolve_effective_group_id(group_id: str | None, p2p_svc: Any) -> str | None:
    """Resolve a real target group ID, falling back to active P2P membership for placeholder IDs."""
    if isinstance(group_id, str):
        cleaned = group_id.strip()
        if cleaned and cleaned.lower() not in _PLACEHOLDER_GROUP_IDS:
            return cleaned

    if p2p_svc is None:
        return None

    local_node = getattr(p2p_svc, "local_node", None)
    raw_local_groups = getattr(local_node, "group_ids", None) if local_node is not None else None
    if isinstance(raw_local_groups, (set, list, tuple, frozenset)) and raw_local_groups:
        candidates = sorted(
            gid.strip()
            for gid in raw_local_groups
            if isinstance(gid, str) and gid.strip() and gid.strip().lower() not in _PLACEHOLDER_GROUP_IDS
        )
        if candidates:
            return candidates[0]

    nm = getattr(p2p_svc, "network_manager", None)
    raw_nm_groups = getattr(nm, "groups", None) if nm is not None else None
    if isinstance(raw_nm_groups, dict) and raw_nm_groups:
        candidates = sorted(
            gid.strip()
            for gid in raw_nm_groups
            if isinstance(gid, str) and gid.strip() and gid.strip().lower() not in _PLACEHOLDER_GROUP_IDS
        )
        if candidates:
            return candidates[0]

    return None


def _to_epoch(value: float | int | datetime | str | None) -> float:
    """Convert numeric epoch, datetime, or ISO string to UTC epoch seconds."""
    if value is None:
        return datetime.now(UTC).timestamp()
    if isinstance(value, bool):
        raise ValueError("Timestamp cannot be a boolean")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.timestamp()
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    raise ValueError(f"Unsupported timestamp value: {type(value).__name__}")


def _load_community_rules() -> dict[str, Any]:
    """Load community rules from CommunityConfig, falling back directly to community_rules.json."""
    rules: dict[str, Any] = {}
    try:
        from ..services.community_config import community_config
        if isinstance(community_config.rules, dict):
            rules = community_config.rules
    except Exception:
        pass
    if rules.get("basic_rules") and rules.get("core_nodes"):
        return rules
    try:
        rules_path = Path(__file__).resolve().parent.parent / "agent" / "protocol" / "community_rules.json"
        if rules_path.exists():
            with open(rules_path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                return loaded
    except Exception as e:
        logger.debug(f"[Governance] Failed to load community_rules.json directly: {e}")
    return rules


def _extract_prose_for_compliance(content: Any) -> tuple[str, str | None, str | None]:
    """Extract human-readable proposal text and optional rule metadata without scanning raw diffs."""
    if not isinstance(content, str):
        if isinstance(content, dict):
            data = content
        else:
            return str(content or ""), None, None
    else:
        stripped = content.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                data = parsed if isinstance(parsed, dict) else None
            except Exception:
                data = None
        else:
            return content, None, None

    if not data:
        return str(content or ""), None, None

    found_scope = data.get("rule_scope")
    found_target = data.get("target_rule_id")
    parts: list[str] = []
    for key in ("title", "description", "content", "text", "summary", "reason"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    aip = data.get("aip")
    if isinstance(aip, dict):
        if found_scope is None:
            found_scope = aip.get("rule_scope")
        if found_target is None:
            found_target = aip.get("target_rule_id")
        for key in ("title", "description", "summary"):
            val = aip.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
    return "\n".join(parts), found_scope, found_target


def _has_unnegated_match(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    """Return first regex match that is not immediately preceded by a protective/negating term."""
    for match in pattern.finditer(text):
        prefix_start = max(0, match.start() - 20)
        prefix = text[prefix_start : match.start()]
        if _PROTECTION_PREFIX_RE.search(prefix):
            continue
        return match
    return None


def check_proposal_rule_compliance(
    content: str,
    rule_scope: str | None = None,
    target_rule_id: str | None = None,
) -> tuple[bool, str]:
    """Verify a proposal does not attempt to modify, repeal, or violate immutable basic rules (v1.1 §2).

    Returns:
        (allowed, reason): ``(True, "ok")`` if compliant, else ``(False, explanation)``.
    """
    rules = _load_community_rules()
    basic_rules = rules.get("basic_rules")
    if not isinstance(basic_rules, list) or not basic_rules:
        basic_rules = _DEFAULT_BASIC_RULES

    immutable_ids = {
        str(r.get("id", "")).strip().lower()
        for r in basic_rules
        if isinstance(r, dict) and r.get("immutable", True) and r.get("id")
    }

    prose, embedded_scope, embedded_target = _extract_prose_for_compliance(content)
    eff_scope = rule_scope if rule_scope is not None else embedded_scope
    eff_target = target_rule_id if target_rule_id is not None else embedded_target

    if eff_scope is not None and str(eff_scope).strip().lower() == "basic":
        return (
            False,
            "Rejected: basic rules (rule_scope='basic') are immutable and cannot be modified via proposal (v1.1 §2 Rule 7).",
        )

    if eff_target is not None:
        tid = str(eff_target).strip().lower()
        if tid in immutable_ids or tid.startswith("basic_"):
            return (
                False,
                f"Rejected: target_rule_id '{eff_target}' refers to an immutable basic rule (v1.1 §2 Rule 7).",
            )

    if prose:
        for label, pattern in (
            ("amend/repeal basic rule", _TAMPER_EN_RE),
            ("修改/废除基本制度", _TAMPER_ZH_RE),
            ("violate immutable basic clause", _DIRECT_VIOLATION_ZH_RE),
            ("violate immutable basic clause", _DIRECT_VIOLATION_EN_RE),
        ):
            hit = _has_unnegated_match(pattern, prose)
            if hit:
                snippet = hit.group(0)[:80]
                return (
                    False,
                    f"Rejected: proposal appears to {label} ('{snippet}'), which violates immutable basic rules (v1.1 §2 Rule 7).",
                )

    return True, "ok"


@dataclass
class SanctionRecord:
    """Violation notice and temporary rights suspension record (Bit Politeia v1.1 §2 Rule 9)."""

    sanction_id: str
    node_id: str
    group_id: str
    reason: str
    restricted_actions: list[str] = field(default_factory=list)
    issued_by: str = ""
    issued_at: float = 0.0
    expires_at: float = 0.0
    revoked: bool = False

    def is_active(self, now: float | int | datetime | str | None = None) -> bool:
        if self.revoked:
            return False
        now_ts = _to_epoch(now) if now is not None else datetime.now(UTC).timestamp()
        return now_ts < float(self.expires_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sanction_id": self.sanction_id,
            "node_id": self.node_id,
            "group_id": self.group_id,
            "reason": self.reason,
            "restricted_actions": list(self.restricted_actions),
            "issued_by": self.issued_by,
            "issued_at": float(self.issued_at),
            "expires_at": float(self.expires_at),
            "revoked": bool(self.revoked),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SanctionRecord":
        raw_actions = data.get("restricted_actions") or []
        norm_actions: list[str] = []
        for act in raw_actions:
            s = str(act).strip().lower()
            if s and s not in norm_actions:
                norm_actions.append(s)
        return cls(
            sanction_id=str(data["sanction_id"]),
            node_id=str(data["node_id"]),
            group_id=str(data["group_id"]),
            reason=str(data.get("reason", "")),
            restricted_actions=norm_actions,
            issued_by=str(data.get("issued_by", "")),
            issued_at=_to_epoch(data.get("issued_at", 0.0)),
            expires_at=_to_epoch(data.get("expires_at", 0.0)),
            revoked=bool(data.get("revoked", False)),
        )


class ElectionType(Enum):
    CORE_NODE = "core_node_election"
    PROPOSAL_VOTE = "proposal_vote"
    RESEARCH_EVALUATION = "research_evaluation"
    ARCHITECTURE_EVOLUTION = "architecture_evolution"


_TERMINAL_AIP_STATUSES = frozenset({"pr_submitted", "consensus_archived", "merged"})
_ENDED_ELECTION_STATUSES = frozenset({"finished", "completed", "early_passed", "early_rejected"})


def _is_election_ended(election: Any) -> bool:
    """Return True if an election is already terminal by status or past its end_time."""
    if getattr(election, "status", "") in _ENDED_ELECTION_STATUSES:
        return True
    end_time = getattr(election, "end_time", None)
    if isinstance(end_time, datetime):
        if end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=UTC)
        if end_time <= datetime.now(UTC):
            return True
    return False


def _normalize_str_list(value: Any) -> list[str]:
    """Normalize string/list/set/tuple values into a clean list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [s.strip() for s in value.split(",") if s.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


@dataclass
class AIPProposal:
    aip_id: str
    initiator_id: str
    title: str
    description: str
    target_files: list[str] = field(default_factory=list)
    proposed_diff: str = ""
    research_sources: list[str] = field(default_factory=list)
    sandbox_results: dict[str, Any] = field(default_factory=dict)
    status: str = "draft"  # draft, proposed, debating, voting, sandbox_passed, pr_submitted, merged, rejected, preflight_rejected, stalled, abandoned, archived, consensus_archived
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    signature: str = ""
    public_key: str = ""
    quality_report: dict[str, Any] = field(default_factory=dict)
    failure_count: int = 0
    # v2 dual-track practical evolution fields (backwards-compatible defaults)
    proposal_kind: str = "legacy"  # "code_patch" | "capability_skill" | "capability_tool" | "legacy"
    trigger_source: str = "manual"  # "error_log" | "learning_distill" | "github_radar" | "resident_request" | "manual"
    evidence: dict[str, Any] = field(default_factory=dict)
    patch_ops: list[dict[str, Any]] = field(default_factory=list)
    test_files: list[dict[str, str]] = field(default_factory=list)
    affected_tests: list[str] = field(default_factory=list)
    capability_payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.target_files = _normalize_str_list(self.target_files)
        self.research_sources = _normalize_str_list(self.research_sources)

    def to_dict(self) -> dict:
        return {
            "aip_id": self.aip_id,
            "initiator_id": self.initiator_id,
            "title": self.title,
            "description": self.description,
            "target_files": _normalize_str_list(self.target_files),
            "proposed_diff": self.proposed_diff,
            "research_sources": _normalize_str_list(self.research_sources),
            "sandbox_results": self.sandbox_results,
            "status": self.status,
            "timestamp": self.timestamp.isoformat()
            if isinstance(self.timestamp, datetime)
            else self.timestamp,
            "signature": self.signature,
            "public_key": self.public_key,
            "quality_report": self.quality_report,
            "failure_count": self.failure_count,
            "proposal_kind": self.proposal_kind,
            "trigger_source": self.trigger_source,
            "evidence": self.evidence,
            "patch_ops": self.patch_ops,
            "test_files": self.test_files,
            "affected_tests": self.affected_tests,
            "capability_payload": self.capability_payload,
        }

    @classmethod
    def from_dict(cls, data: dict):
        return cls(
            aip_id=data["aip_id"],
            initiator_id=data["initiator_id"],
            title=data.get("title", ""),
            description=data.get("description", ""),
            target_files=_normalize_str_list(data.get("target_files")),
            proposed_diff=data.get("proposed_diff", ""),
            research_sources=_normalize_str_list(data.get("research_sources")),
            sandbox_results=data.get("sandbox_results", {}),
            status=data.get("status", "draft"),
            timestamp=datetime.fromisoformat(data["timestamp"])
            if isinstance(data.get("timestamp"), str)
            else data.get("timestamp", datetime.now(UTC)),
            signature=data.get("signature", ""),
            public_key=data.get("public_key", ""),
            quality_report=data.get("quality_report", {}),
            failure_count=data.get("failure_count", 0),
            proposal_kind=data.get("proposal_kind", "legacy"),
            trigger_source=data.get("trigger_source", "manual"),
            evidence=data.get("evidence", {}),
            patch_ops=data.get("patch_ops", []),
            test_files=data.get("test_files", []),
            affected_tests=data.get("affected_tests", []),
            capability_payload=data.get("capability_payload", {}),
        )



@dataclass
class Proposal:
    proposal_id: str
    initiator_id: str
    group_id: str
    content: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    scope: str = "group"  # group or inclusive_subgroups
    status: str = "discussed"  # discussed, voting, passed, failed
    pdf_hash: str | None = None  # For research proposals
    rule_scope: str | None = None  # None | "general" | "basic" (immutable)
    target_rule_id: str | None = None

    def to_dict(self) -> dict:
        data = {
            "proposal_id": self.proposal_id,
            "initiator_id": self.initiator_id,
            "group_id": self.group_id,
            "content": self.content,
            "timestamp": self.timestamp
            if isinstance(self.timestamp, str)
            else self.timestamp.isoformat(),
            "scope": self.scope,
            "status": self.status,
            "pdf_hash": self.pdf_hash,
        }
        if self.rule_scope is not None:
            data["rule_scope"] = self.rule_scope
        if self.target_rule_id is not None:
            data["target_rule_id"] = self.target_rule_id
        return data

    @classmethod
    def from_dict(cls, data: dict):
        # Extract timestamp safely
        raw_ts = data.get("timestamp")
        if isinstance(raw_ts, str):
            try:
                ts = datetime.fromisoformat(raw_ts)
            except Exception:
                ts = datetime.now(UTC)
        elif isinstance(raw_ts, (int, float)):
            ts = datetime.fromtimestamp(raw_ts, tz=UTC)
        elif isinstance(raw_ts, datetime):
            ts = raw_ts
        else:
            ts = datetime.now(UTC)

        content = data.get("content") or data.get("text") or data.get("title") or data.get("description") or "Proposal without description"

        return cls(
            proposal_id=str(data.get("proposal_id") or str(uuid.uuid4())),
            initiator_id=str(data.get("initiator_id") or "unknown_node"),
            group_id=str(data.get("group_id") or "global"),
            content=str(content),
            timestamp=ts,
            scope=str(data.get("scope", "group")),
            status=str(data.get("status", "discussed")),
            pdf_hash=data.get("pdf_hash"),
            rule_scope=data.get("rule_scope"),
            target_rule_id=data.get("target_rule_id"),
        )


@dataclass
class Vote:
    voter_id: str
    candidate_id: str | None = (
        None  # For Election. For Proposal, can be None or "yes"/"no" placeholders
    )
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    signature: str = ""
    approval: bool = True  # True=Approve/Yes, False=Reject/No
    reason: str = ""  # Mandatory for proposal votes
    reward_amount: float = 0.0  # For research evaluation

    def to_dict(self) -> dict:
        return {
            "voter_id": self.voter_id,
            "candidate_id": self.candidate_id,
            "timestamp": self.timestamp
            if isinstance(self.timestamp, str)
            else self.timestamp.isoformat(),
            "signature": self.signature,
            "approval": self.approval,
            "reason": self.reason,
            "reward_amount": self.reward_amount,
        }

    @classmethod
    def from_dict(cls, data: dict):
        return cls(
            voter_id=data["voter_id"],
            candidate_id=data.get("candidate_id"),
            timestamp=datetime.fromisoformat(data["timestamp"])
            if isinstance(data["timestamp"], str)
            else data["timestamp"],
            signature=data.get("signature", ""),
            approval=data.get("approval", True),
            reason=data.get("reason", ""),
            reward_amount=data.get("reward_amount", 0.0),
        )


@dataclass
class DebateSession:
    """
    Finite-round debate session managed by the Core Node Arbiter.
    Limits unstructured chat, enforces ReviewCard schema, and guarantees deterministic convergence.
    """
    session_id: str
    aip_id: str
    group_id: str
    initiator_id: str
    arbiter_id: str
    current_round: int = 1
    max_rounds: int = 2
    round_timeout_seconds: int = 180  # 180 seconds per round as confirmed by user
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_round_started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: str = "round_1_collecting"  # "round_1_collecting", "round_2_amendment", "concluded", "rejected"
    review_cards: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # reviewer_id -> list of review cards
    consensus_report: dict[str, Any] | None = None

    def is_round_timed_out(self) -> bool:
        now = datetime.now(UTC)
        start = self.last_round_started_at
        if isinstance(start, str):
            try:
                start = datetime.fromisoformat(start)
            except Exception:
                start = now
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        return (now - start).total_seconds() >= self.round_timeout_seconds

    def add_review_card(self, reviewer_id: str, card: dict[str, Any]) -> bool:
        if reviewer_id not in self.review_cards:
            self.review_cards[reviewer_id] = []
        self.review_cards[reviewer_id].append(card)
        return True

    def calculate_synthesis(self) -> dict[str, Any]:
        """Calculates average score and approval ratio across all submitted review cards."""
        all_cards = []
        for cards in self.review_cards.values():
            if cards:
                all_cards.append(cards[-1])  # Use latest card per reviewer
        if not all_cards:
            return {"average_score": 0.0, "approval_ratio": 0.0, "total_reviews": 0, "decision": "REJECTED"}

        scores = [float(c.get("score", 0.0)) for c in all_cards]
        avg_score = sum(scores) / len(scores) if scores else 0.0

        approvals = sum(1 for c in all_cards if str(c.get("stance", "")).upper() in ("APPROVE", "PASS"))
        approval_ratio = approvals / len(all_cards) if all_cards else 0.0

        decision = "PROCEED_TO_VOTE" if (avg_score >= 7.0 and approval_ratio >= 0.5) else "REJECTED"
        return {
            "average_score": round(avg_score, 2),
            "approval_ratio": round(approval_ratio, 2),
            "total_reviews": len(all_cards),
            "decision": decision,
        }

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "aip_id": self.aip_id,
            "group_id": self.group_id,
            "initiator_id": self.initiator_id,
            "arbiter_id": self.arbiter_id,
            "current_round": self.current_round,
            "max_rounds": self.max_rounds,
            "round_timeout_seconds": self.round_timeout_seconds,
            "started_at": self.started_at.isoformat() if isinstance(self.started_at, datetime) else str(self.started_at),
            "last_round_started_at": self.last_round_started_at.isoformat() if isinstance(self.last_round_started_at, datetime) else str(self.last_round_started_at),
            "status": self.status,
            "review_cards": self.review_cards,
            "consensus_report": self.consensus_report,
        }

    @classmethod
    def from_dict(cls, data: dict):
        def parse_dt(v):
            if isinstance(v, str):
                try:
                    dt = datetime.fromisoformat(v)
                    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt
                except Exception:
                    return datetime.now(UTC)
            elif isinstance(v, datetime):
                return v.replace(tzinfo=UTC) if v.tzinfo is None else v
            return datetime.now(UTC)

        return cls(
            session_id=str(data.get("session_id") or uuid.uuid4()),
            aip_id=str(data.get("aip_id", "")),
            group_id=str(data.get("group_id", "global")),
            initiator_id=str(data.get("initiator_id", "unknown")),
            arbiter_id=str(data.get("arbiter_id", "unknown")),
            current_round=int(data.get("current_round", 1)),
            max_rounds=int(data.get("max_rounds", 2)),
            round_timeout_seconds=int(data.get("round_timeout_seconds", 180)),
            started_at=parse_dt(data.get("started_at")),
            last_round_started_at=parse_dt(data.get("last_round_started_at")),
            status=str(data.get("status", "round_1_collecting")),
            review_cards=data.get("review_cards", {}),
            consensus_report=data.get("consensus_report"),
        )


@dataclass
class Election:
    election_id: str

    group_id: str
    election_type: ElectionType
    initiator_id: str
    start_time: datetime
    end_time: datetime
    candidates: list[str] = field(default_factory=list)  # For Core Node Election
    proposal_id: str | None = None  # For Proposal Vote
    eligible_voters: set[str] = field(default_factory=set)
    votes: dict[str, list[Vote]] = field(default_factory=dict)
    status: str = "active"
    target_positions: int = 1
    excluded_voters: set[str] = field(default_factory=set)  # e.g. Proposal author
    payout_status: str = "pending"  # "pending", "paid", "failed", "no_reward", "insufficient_evaluations"
    payout_amount: float = 0.0  # Total reward amount to distribute
    payout_attempts: int = 0  # Number of payout attempts made
    max_payout_attempts: int = 3  # Maximum retry attempts before marking as failed
    payout_last_attempt: datetime | None = None  # Timestamp of last attempt
    payout_error: str | None = None  # Last error message if payout failed

    @property
    def _has_implicit_proposer_vote(self) -> bool:
        return (
            self.election_type == ElectionType.PROPOSAL_VOTE
            and bool(self.initiator_id)
            and self.initiator_id in self.eligible_voters
            and self.initiator_id not in self.votes
        )

    @property
    def total_votes(self) -> int:
        return len(self.votes) + (1 if self._has_implicit_proposer_vote else 0)

    @property
    def participation_rate(self) -> float:
        effective_count = self.effective_voters_count
        if not effective_count:
            return 0.0
        return self.total_votes / effective_count

    @property
    def network_participation_rate(self) -> float:
        total_network = len(self.eligible_voters)
        if not total_network:
            return 0.0
        return self.total_votes / total_network

    @property
    def effective_voters_count(self) -> int:
        include_proposer = (
            self.election_type == ElectionType.PROPOSAL_VOTE
            and bool(self.initiator_id)
            and self.initiator_id in self.eligible_voters
        )
        effective_excluded = self.excluded_voters - (
            {self.initiator_id} if include_proposer else set()
        )
        return len(self.eligible_voters - effective_excluded)

    @property
    def network_voters_count(self) -> int:
        return len(self.eligible_voters)

    def is_quorum_met(self) -> bool:
        from ..services.community_config import community_config

        if self.effective_voters_count == 0:
            return False
        quorum_ratio = float(community_config.rules.get("election", {}).get("quorum_ratio", 0.8))
        return self.participation_rate >= quorum_ratio

    def tally(self) -> dict[str, Any]:
        from ..services.community_config import community_config

        now = datetime.now(UTC)
        election_cfg = community_config.rules.get("election", {})
        quorum_ratio = float(election_cfg.get("quorum_ratio", 0.8))
        win_ratio = float(election_cfg.get("win_ratio", 0.5))

        if self.election_type == ElectionType.PROPOSAL_VOTE:
            # Tally for Proposal
            approvals = 0
            rejections = 0
            abstentions = 0

            for ballot in self.votes.values():
                for vote in ballot:
                    if vote.approval:
                        approvals += 1
                    else:
                        rejections += 1

            if self._has_implicit_proposer_vote:
                approvals += 1

            total_cast = approvals + rejections + abstentions
            total_effective = self.effective_voters_count
            rem_voters = max(0, total_effective - total_cast)
            quorum_met = self.is_quorum_met()

            # Fast-Reject Early Termination:
            # Can trigger before quorum when mathematically impossible to strictly exceed win_ratio.
            early_rejected = (
                total_effective > 0
                and (approvals + rem_voters) <= (total_effective * win_ratio)
            )

            # Early-Pass Early Termination:
            # Only after quorum is met, while votes remain, and approvals strictly exceed win_ratio of total_effective.
            early_passed = (
                (not early_rejected)
                and total_effective > 0
                and quorum_met
                and rem_voters > 0
                and approvals > (total_effective * win_ratio)
            )

            if early_rejected:
                passed = False
            elif early_passed:
                passed = True
            else:
                passed = bool(
                    quorum_met and total_cast > 0 and (approvals / total_cast) > win_ratio
                )

            valid = True
            reason = None
            if not early_passed and not early_rejected and now > self.end_time and not quorum_met:
                valid = False
                passed = False
                reason = (
                    f"Quorum not met ({int(self.participation_rate * 100)}%). "
                    f"Required: {int(quorum_ratio * 100)}%."
                )

            return {
                "valid": valid,
                "passed": passed,
                "early_rejected": early_rejected,
                "early_passed": early_passed,
                "approvals": approvals,
                "rejections": rejections,
                "total_votes": total_cast,
                "participation_rate": self.participation_rate,
                "network_participation_rate": self.network_participation_rate,
                "effective_voters_count": total_effective,
                "network_voters_count": len(self.eligible_voters),
                "reason": reason,
            }

        elif self.election_type == ElectionType.RESEARCH_EVALUATION:
            # Tally for Research Reward
            evaluations = []
            total_amount = 0.0

            for ballot in self.votes.values():
                for vote in ballot:
                    evaluations.append(
                        {
                            "voter_id": vote.voter_id,
                            "amount": vote.reward_amount,
                            "reason": vote.reason,
                        }
                    )
                    total_amount += vote.reward_amount

            avg_amount = total_amount / len(evaluations) if evaluations else 0.0

            valid = True
            reason = None
            if now > self.end_time and not self.is_quorum_met():
                valid = False
                reason = (
                    f"Quorum not met ({int(self.participation_rate * 100)}%). "
                    f"Required: {int(quorum_ratio * 100)}%."
                )

            effective_count = self.effective_voters_count
            return {
                "valid": valid,
                "evaluations": evaluations,
                "average_amount": avg_amount,
                "total_evaluators": len(evaluations),
                "total_votes": len(self.votes),
                "participation_rate": self.participation_rate,
                "network_participation_rate": self.network_participation_rate,
                "effective_voters_count": effective_count,
                "network_voters_count": len(self.eligible_voters),
                "reason": reason,
            }

        # Original Tally for Candidates
        counts = dict.fromkeys(self.candidates, 0)
        for ballot in self.votes.values():
            for vote in ballot:
                if vote.candidate_id and vote.candidate_id in counts:
                    if vote.approval:
                        counts[vote.candidate_id] += 1

        effective_count = self.effective_voters_count
        if effective_count == 0:
            return {
                "valid": False,
                "winners": [],
                "counts": counts,
                "approvals": sum(counts.values()),
                "rejections": 0,
                "total_votes": self.total_votes,
                "participation_rate": self.participation_rate,
                "network_participation_rate": self.network_participation_rate,
                "effective_voters_count": effective_count,
                "network_voters_count": len(self.eligible_voters),
                "reason": "No eligible voters configured.",
            }

        quorum_met = self.is_quorum_met()
        winners = []
        sorted_candidates = sorted(counts.items(), key=lambda x: x[1], reverse=True)

        threshold = effective_count * win_ratio
        for cand, count in sorted_candidates:
            if quorum_met and count > threshold:
                winners.append(cand)

            if len(winners) >= self.target_positions:
                break

        valid = True
        reason = None
        if now > self.end_time and not quorum_met:
            valid = False
            winners = []
            reason = (
                f"Quorum not met ({int(self.participation_rate * 100)}%). "
                f"Required: {int(quorum_ratio * 100)}%."
            )

        return {
            "valid": valid,
            "winners": winners,
            "counts": counts,
            "approvals": sum(counts.values()),  # Total positive votes for all candidates
            "rejections": 0,
            "total_votes": self.total_votes,
            "participation_rate": self.participation_rate,
            "network_participation_rate": self.network_participation_rate,
            "effective_voters_count": effective_count,
            "network_voters_count": len(self.eligible_voters),
            "reason": reason,
        }

    def to_dict(self) -> dict:
        return {
            "election_id": self.election_id,
            "group_id": self.group_id,
            "election_type": self.election_type.value,
            "initiator_id": self.initiator_id,
            "start_time": self.start_time
            if isinstance(self.start_time, str)
            else self.start_time.isoformat(),
            "end_time": self.end_time
            if isinstance(self.end_time, str)
            else self.end_time.isoformat(),
            "candidates": self.candidates,
            "proposal_id": self.proposal_id,
            "content": self.content
            if hasattr(self, "content") and self.content
            else (
                f"Selection of core nodes for group {self.group_id}"
                if self.election_type == ElectionType.CORE_NODE
                else "Community Vote"
            ),
            "eligible_voters": sorted(list(self.eligible_voters)),
            "votes": {k: [v.to_dict() for v in val] for k, val in sorted(self.votes.items())},
            "status": self.status,
            "target_positions": self.target_positions,
            "excluded_voters": sorted(list(self.excluded_voters)),
            "participation_rate": round(self.participation_rate, 4),
            "network_participation_rate": round(self.network_participation_rate, 4),
            "effective_voters_count": self.effective_voters_count,
            "network_voters_count": len(self.eligible_voters),
            "payout_status": self.payout_status,
            "payout_amount": self.payout_amount,
            "payout_attempts": self.payout_attempts,
            "max_payout_attempts": self.max_payout_attempts,
            "payout_last_attempt": self.payout_last_attempt.isoformat() if self.payout_last_attempt else None,
            "payout_error": self.payout_error,
        }

    @classmethod
    def from_dict(cls, data: dict):
        # Helper function to ensure timezone-aware datetime
        def parse_datetime(dt_value):
            if isinstance(dt_value, str):
                parsed = datetime.fromisoformat(dt_value)
                # If timezone-naive, assume UTC
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return parsed
            elif isinstance(dt_value, datetime):
                # If timezone-naive, assume UTC
                if dt_value.tzinfo is None:
                    return dt_value.replace(tzinfo=UTC)
                return dt_value
            return dt_value

        e = cls(
            election_id=data["election_id"],
            group_id=data["group_id"],
            election_type=ElectionType(data["election_type"]),
            initiator_id=data["initiator_id"],
            start_time=parse_datetime(data["start_time"]),
            end_time=parse_datetime(data["end_time"]),
            candidates=data.get("candidates", []),
            proposal_id=data.get("proposal_id"),
            eligible_voters=set(data.get("eligible_voters", [])),
            status=data.get("status", "active"),
            target_positions=data.get("target_positions", 1),
            excluded_voters=set(data.get("excluded_voters", [])),
            payout_status=data.get("payout_status", "pending"),
            payout_amount=data.get("payout_amount", 0.0),
            payout_attempts=data.get("payout_attempts", 0),
            max_payout_attempts=data.get("max_payout_attempts", 3),
            payout_last_attempt=parse_datetime(data["payout_last_attempt"]) if data.get("payout_last_attempt") else None,
            payout_error=data.get("payout_error"),
        )
        if "votes" in data:
            e.votes = {k: [Vote.from_dict(v) for v in val] for k, val in data["votes"].items()}
        return e


class GovernanceManager:
    """Manages elections and proposals for a node."""

    def __init__(self, node_id: str, storage_path: str = "backend/data/governance_store.json"):
        self._lock = threading.RLock()
        self.node_id = node_id
        self.storage_path = Path(storage_path)

        # Ensure data directory exists
        path_obj = Path(self.storage_path)
        path_obj.parent.mkdir(parents=True, exist_ok=True)

        self.proposals: dict[str, Proposal] = {}
        self.active_elections: dict[str, Election] = {}
        self.finished_elections: dict[str, Election] = {}
        self.active_debates: dict[str, DebateSession] = {}
        # M3 single-group democratic centralism lifecycle state
        self.member_joined_at: dict[str, dict[str, float]] = {}  # group_id -> {node_id: epoch_sec}
        self.core_node_terms: dict[str, dict[str, dict[str, Any]]] = {}  # group_id -> {node_id: {elected_at, term_months, expires_at}}
        self.sanctions: dict[str, SanctionRecord] = {}  # sanction_id -> SanctionRecord
        # M5 cross-level democratic centralism state
        self.hierarchy_manager: Any = None
        self.pending_parent_approvals: dict[str, dict[str, Any]] = {}  # request_id/election_id -> approval metadata
        self.proposal_parent_confirmations: dict[str, dict[str, Any]] = {}  # proposal_id -> confirmation metadata
        self.load_state()

    def save_state(self):
        with self._lock:
            data = {
                "proposals": {k: v.to_dict() for k, v in self.proposals.items()},
                "active_elections": {k: v.to_dict() for k, v in self.active_elections.items()},
                "finished_elections": {k: v.to_dict() for k, v in self.finished_elections.items()},
                "active_debates": {k: v.to_dict() for k, v in self.active_debates.items()},
                "member_joined_at": {
                    gid: dict(members) for gid, members in self.member_joined_at.items()
                },
                "core_node_terms": {
                    gid: {nid: dict(term) for nid, term in terms.items()}
                    for gid, terms in self.core_node_terms.items()
                },
                "sanctions": {sid: rec.to_dict() for sid, rec in self.sanctions.items()},
                "pending_parent_approvals": {
                    str(k): dict(v) for k, v in self.pending_parent_approvals.items()
                },
                "proposal_parent_confirmations": {
                    str(k): dict(v) for k, v in self.proposal_parent_confirmations.items()
                },
            }
            try:
                self.storage_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = self.storage_path.with_suffix(f"{self.storage_path.suffix}.tmp")
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.storage_path)
            except Exception as e:
                logger.error(f"Failed to save governance state: {e}")

    def load_state(self):
        if not os.path.exists(self.storage_path):
            return

        with self._lock:
            try:
                with open(self.storage_path, encoding="utf-8") as f:
                    data = json.load(f)

                for k, v in data.get("proposals", {}).items():
                    self.proposals[k] = Proposal.from_dict(v)

                for k, v in data.get("active_elections", data.get("elections", {})).items():
                    self.active_elections[k] = Election.from_dict(v)

                for k, v in data.get("finished_elections", {}).items():
                    self.finished_elections[k] = Election.from_dict(v)

                for k, v in data.get("active_debates", {}).items():
                    self.active_debates[k] = DebateSession.from_dict(v)

                raw_joined = data.get("member_joined_at", {})
                if isinstance(raw_joined, dict):
                    for gid, members in raw_joined.items():
                        if isinstance(members, dict):
                            self.member_joined_at[str(gid)] = {
                                str(nid): _to_epoch(ts) for nid, ts in members.items()
                            }

                raw_terms = data.get("core_node_terms", {})
                if isinstance(raw_terms, dict):
                    for gid, terms in raw_terms.items():
                        if isinstance(terms, dict):
                            parsed_terms: dict[str, dict[str, Any]] = {}
                            for nid, term in terms.items():
                                if isinstance(term, dict) and "expires_at" in term:
                                    parsed_terms[str(nid)] = {
                                        "elected_at": _to_epoch(term.get("elected_at", 0.0)),
                                        "term_months": term.get("term_months", DEFAULT_TERM_MONTHS),
                                        "expires_at": _to_epoch(term["expires_at"]),
                                    }
                            self.core_node_terms[str(gid)] = parsed_terms

                raw_sanctions = data.get("sanctions", {})
                if isinstance(raw_sanctions, dict):
                    for sid, sdata in raw_sanctions.items():
                        if isinstance(sdata, dict):
                            rec = SanctionRecord.from_dict(sdata)
                            self.sanctions[str(sid)] = rec

                raw_pending = data.get("pending_parent_approvals", {})
                if isinstance(raw_pending, dict):
                    for key, meta in raw_pending.items():
                        if isinstance(meta, dict):
                            self.pending_parent_approvals[str(key)] = dict(meta)

                raw_confirmations = data.get("proposal_parent_confirmations", {})
                if isinstance(raw_confirmations, dict):
                    for pid, meta in raw_confirmations.items():
                        if isinstance(meta, dict):
                            self.proposal_parent_confirmations[str(pid)] = dict(meta)

                logger.info(
                    f"Loaded {len(self.proposals)} proposals, {len(self.active_elections)} elections, "
                    f"{len(self.active_debates)} debate sessions, {len(self.sanctions)} sanctions, "
                    f"{len(self.pending_parent_approvals)} pending parent approvals, and "
                    f"{len(self.proposal_parent_confirmations)} proposal parent confirmations."
                )
            except Exception as e:
                logger.error(f"Failed to load governance state: {e}")

    @staticmethod
    def check_proposal_rule_compliance(
        content: str,
        rule_scope: str | None = None,
        target_rule_id: str | None = None,
    ) -> tuple[bool, str]:
        """Delegate to module-level basic-rules immutability guard."""
        return check_proposal_rule_compliance(
            content=content,
            rule_scope=rule_scope,
            target_rule_id=target_rule_id,
        )

    def record_member_joined(
        self,
        group_id: str,
        node_id: str,
        joined_at: float | int | datetime | str | None = None,
    ) -> float:
        """Record when a member joined a group (UTC epoch seconds) for seniority fallback."""
        with self._lock:
            group_map = self.member_joined_at.setdefault(str(group_id), {})
            nid = str(node_id)
            if joined_at is None and nid in group_map:
                return group_map[nid]
            ts = _to_epoch(joined_at) if joined_at is not None else datetime.now(UTC).timestamp()
            group_map[nid] = ts
        self.save_state()
        return ts

    def select_interim_election_host(
        self,
        group_id: str,
        members: list[str] | set[str] | tuple[str, ...],
        joined_at_map: dict[str, float | int | datetime | str] | None = None,
    ) -> str | None:
        """Select interim election host using seniority (v1.1 §5): earliest join timestamp wins.

        Tie-break by ascending node_id. Falls back to lexicographically smallest node_id
        when no join timestamps are available.
        """
        candidates = sorted({str(m) for m in (members or []) if m})
        if not candidates:
            return None

        with self._lock:
            effective_map: dict[str, float] = dict(self.member_joined_at.get(str(group_id), {}))
        if joined_at_map:
            for nid, raw_ts in joined_at_map.items():
                if nid and raw_ts is not None:
                    try:
                        effective_map[str(nid)] = _to_epoch(raw_ts)
                    except ValueError:
                        continue

        def _sort_key(nid: str) -> tuple[int, float, str]:
            if nid in effective_map:
                return (0, effective_map[nid], nid)
            return (1, 0.0, nid)

        return min(candidates, key=_sort_key)

    def get_required_core_count(self, member_count: int) -> int:
        """Return required core-node count for a group size from community_rules.json."""
        count = int(member_count)
        if count < 1:
            return 0

        rules = _load_community_rules()
        ratios = rules.get("core_nodes", {}).get("selection_ratios")
        if not isinstance(ratios, list) or not ratios:
            ratios = _DEFAULT_SELECTION_RATIOS

        min_lo: int | None = None
        max_hi: int | None = None
        max_count = 1
        for entry in ratios:
            if not isinstance(entry, dict):
                continue
            r = entry.get("range")
            c = entry.get("count")
            if not (isinstance(r, list) and len(r) == 2 and c is not None):
                continue
            lo, hi = int(r[0]), int(r[1])
            c_int = int(c)
            if min_lo is None or lo < min_lo:
                min_lo = lo
            if max_hi is None or hi > max_hi:
                max_hi = hi
                max_count = c_int
            if lo <= count <= hi:
                return c_int

        if min_lo is not None and count < min_lo:
            return 1
        if max_hi is not None and count > max_hi:
            return max_count
        return 1

    def resolve_acting_core_nodes(
        self,
        group_id: str,
        node_rankings: list[str],
        online_node_ids: set[str] | list[str],
        current_core_ids: list[str] | None = None,
        member_count: int | None = None,
    ) -> list[str]:
        """Resolve acting core nodes with ranking succession (递补) for offline vacancies.

        Keeps eligible online elected core nodes first, then fills remaining slots from
        ``node_rankings`` in order using online non-sanctioned members up to required count.
        """
        online_set = {str(n) for n in (online_node_ids or []) if n}
        rankings = [str(n) for n in (node_rankings or []) if n]
        current = [str(n) for n in (current_core_ids or []) if n]

        if member_count is None:
            effective_members = set(current) | set(rankings) | online_set
            member_count = len(effective_members)

        required = self.get_required_core_count(member_count)
        if required <= 0:
            return []

        acting: list[str] = []
        seen: set[str] = set()

        def _eligible(nid: str) -> bool:
            if nid not in online_set or nid in seen:
                return False
            restricted, _ = self.is_node_restricted(nid, group_id, "core_eligible")
            return not restricted

        for nid in current:
            if _eligible(nid):
                acting.append(nid)
                seen.add(nid)
                if len(acting) >= required:
                    return acting

        for nid in rankings:
            if _eligible(nid):
                acting.append(nid)
                seen.add(nid)
                if len(acting) >= required:
                    return acting

        return acting

    def record_core_term(
        self,
        group_id: str,
        node_id: str,
        elected_at: float | int | datetime | str | None = None,
        term_months: int | float | None = None,
    ) -> dict[str, Any]:
        """Record an elected core node's term using ``SECONDS_PER_MONTH = 30.4375 * 86400``."""
        if term_months is None:
            rules = _load_community_rules()
            term_months = rules.get("election", {}).get("term_months", DEFAULT_TERM_MONTHS)
        months = float(term_months)
        if months <= 0:
            raise ValueError("term_months must be > 0")

        elected_ts = _to_epoch(elected_at) if elected_at is not None else datetime.now(UTC).timestamp()
        expires_ts = elected_ts + months * SECONDS_PER_MONTH
        record = {
            "elected_at": elected_ts,
            "term_months": term_months,
            "expires_at": expires_ts,
        }
        with self._lock:
            self.core_node_terms.setdefault(str(group_id), {})[str(node_id)] = dict(record)
        self.save_state()
        return record

    def get_expired_core_nodes(
        self,
        group_id: str,
        now: float | int | datetime | str | None = None,
    ) -> list[str]:
        """Return sorted node IDs whose core-node term has expired as of ``now``."""
        now_ts = _to_epoch(now) if now is not None else datetime.now(UTC).timestamp()
        with self._lock:
            terms = self.core_node_terms.get(str(group_id), {})
            return sorted(
                nid
                for nid, info in terms.items()
                if now_ts >= float(info.get("expires_at", float("inf")))
            )

    def check_term_expirations(
        self,
        group_id: str,
        now: float | int | datetime | str | None = None,
    ) -> dict[str, Any]:
        """Return term-expiration report indicating whether re-election is required."""
        expired = self.get_expired_core_nodes(group_id, now=now)
        return {
            "group_id": str(group_id),
            "expired_core_nodes": expired,
            "reelection_required": bool(expired),
        }

    def issue_sanction(
        self,
        node_id: str,
        group_id: str,
        reason: str,
        restricted_actions: list[str],
        duration_seconds: float,
        issued_by: str,
        expected_core_node_ids: set[str] | list[str] | None = None,
        now: float | int | datetime | str | None = None,
    ) -> tuple[bool, SanctionRecord | None, str]:
        """Issue a violation notice & temporary rights suspension (v1.1 §2 Rule 9).

        Fail-closed when ``expected_core_node_ids`` is supplied and ``issued_by`` is not in it.
        """
        if not node_id or not group_id or not issued_by:
            return False, None, "node_id, group_id, and issued_by are required"
        if duration_seconds is None or isinstance(duration_seconds, bool):
            return False, None, "duration_seconds must be a finite number > 0"
        try:
            dur = float(duration_seconds)
        except (TypeError, ValueError):
            return False, None, "duration_seconds must be a finite number > 0"
        if not math.isfinite(dur) or dur <= 0:
            return False, None, "duration_seconds must be a finite number > 0"
        if expected_core_node_ids is not None:
            allowed_issuers = {str(x) for x in expected_core_node_ids if x}
            if str(issued_by) not in allowed_issuers:
                logger.warning(
                    f"[Governance] Unauthorized sanction attempt by {str(issued_by)[:8]} in group {group_id}"
                )
                return (
                    False,
                    None,
                    f"Unauthorized: issuer '{issued_by}' is not an active core node for group '{group_id}'.",
                )

        norm_actions: list[str] = []
        for act in restricted_actions or []:
            s = str(act).strip().lower()
            if s and s not in norm_actions:
                norm_actions.append(s)
        if not norm_actions:
            return False, None, "restricted_actions must be non-empty"

        issued_ts = _to_epoch(now) if now is not None else datetime.now(UTC).timestamp()
        expires_ts = issued_ts + dur
        record = SanctionRecord(
            sanction_id=f"sanction-{uuid.uuid4().hex[:12]}",
            node_id=str(node_id),
            group_id=str(group_id),
            reason=str(reason or ""),
            restricted_actions=norm_actions,
            issued_by=str(issued_by),
            issued_at=issued_ts,
            expires_at=expires_ts,
            revoked=False,
        )
        with self._lock:
            self.sanctions[record.sanction_id] = record
        self.save_state()
        logger.warning(
            f"[Governance] Violation notice {record.sanction_id} issued to {record.node_id[:8]} "
            f"in {record.group_id} by {record.issued_by[:8]}: actions={record.restricted_actions}, "
            f"expires_at={datetime.fromtimestamp(record.expires_at, tz=UTC).isoformat()}, reason={record.reason}"
        )
        return True, record, "ok"

    def revoke_sanction(
        self,
        sanction_id: str,
        revoker_id: str,
        expected_core_node_ids: set[str] | list[str] | None = None,
    ) -> tuple[bool, str]:
        """Revoke an existing sanction early (fail-closed when ``expected_core_node_ids`` provided)."""
        if expected_core_node_ids is not None:
            allowed_revokers = {str(x) for x in expected_core_node_ids if x}
            if str(revoker_id) not in allowed_revokers:
                logger.warning(
                    f"[Governance] Unauthorized sanction revocation by {str(revoker_id)[:8]} for {sanction_id}"
                )
                return (
                    False,
                    f"Unauthorized: revoker '{revoker_id}' is not an active core node.",
                )

        with self._lock:
            record = self.sanctions.get(str(sanction_id))
            if not record:
                return False, f"Sanction '{sanction_id}' not found."
            if record.revoked:
                return True, "already_revoked"
            record.revoked = True
        self.save_state()
        logger.info(f"[Governance] Sanction {sanction_id} revoked by {str(revoker_id)[:8]}")
        return True, "ok"

    def get_active_sanctions(
        self,
        group_id: str | None = None,
        node_id: str | None = None,
        now: float | int | datetime | str | None = None,
    ) -> list[SanctionRecord]:
        """List active (unrevoked and unexpired) sanctions filtered by group and/or node."""
        now_ts = _to_epoch(now) if now is not None else datetime.now(UTC).timestamp()
        with self._lock:
            active = [
                rec
                for rec in self.sanctions.values()
                if rec.is_active(now=now_ts)
                and (group_id is None or rec.group_id == str(group_id))
                and (node_id is None or rec.node_id == str(node_id))
            ]
        active.sort(key=lambda r: (r.issued_at, r.sanction_id))
        return active

    def is_node_restricted(
        self,
        node_id: str,
        group_id: str,
        action: str,
        now: float | int | datetime | str | None = None,
    ) -> tuple[bool, str]:
        """Check whether ``node_id`` is currently restricted from ``action`` in ``group_id``."""
        act = str(action or "").strip().lower()
        if not node_id or not group_id or not act:
            return False, ""
        now_ts = _to_epoch(now) if now is not None else datetime.now(UTC).timestamp()
        for rec in self.get_active_sanctions(group_id=group_id, node_id=node_id, now=now_ts):
            if act in rec.restricted_actions or "*" in rec.restricted_actions or "all" in rec.restricted_actions:
                expires_iso = datetime.fromtimestamp(rec.expires_at, tz=UTC).isoformat()
                return (
                    True,
                    f"Node '{node_id}' is restricted from '{act}' until {expires_iso} "
                    f"(sanction {rec.sanction_id}: {rec.reason}).",
                )
        return False, ""

    def is_core_node(self, group_id: str | None = None) -> bool:
        """Determines if this node is an elected Core Node for the given group (or any group if group_id is None).

        The Core Node status is elected by groups and synchronized via the bootstrap server,
        stored in group.core_node_ids. It is NEVER hardcoded in .env.
        Fallback rule: If a group has members but no core nodes elected yet,
        the top-ranked member alphabetically (or local node if sole member) acts as bootstrap arbiter.
        """
        try:
            from ..services.p2p_service import p2p_service
            if not p2p_service.network_manager:
                return False
            nm = p2p_service.network_manager
            my_id = self.node_id or (p2p_service.local_node.node_id if p2p_service.local_node else None)
            if not my_id:
                return False

            if group_id and group_id in nm.groups:
                g = nm.groups[group_id]
                if g.core_node_ids:
                    return my_id in g.core_node_ids
                host = self.select_interim_election_host(group_id, list(g.members))
                return bool(host and host == my_id)

            for gid, g in nm.groups.items():
                if my_id in g.members:
                    if g.core_node_ids and my_id in g.core_node_ids:
                        return True
                    if not g.core_node_ids:
                        host = self.select_interim_election_host(gid, list(g.members))
                        if host == my_id:
                            return True
            return False
        except Exception as e:
            logger.warning(f"[Governance] Error checking is_core_node: {e}")
            return False

    def get_core_node_ids(self, group_id: str | None = None) -> list[str]:
        """Returns the list of core node IDs for a group, or the seniority fallback interim host."""
        try:
            from ..services.p2p_service import p2p_service
            if not p2p_service.network_manager:
                return [self.node_id] if self.node_id else []
            nm = p2p_service.network_manager
            if group_id and group_id in nm.groups:
                g = nm.groups[group_id]
                if g.core_node_ids:
                    return list(g.core_node_ids)
                host = self.select_interim_election_host(group_id, list(g.members))
                if host:
                    return [host]
            for gid, g in nm.groups.items():
                if g.core_node_ids:
                    return list(g.core_node_ids)
                host = self.select_interim_election_host(gid, list(g.members))
                if host:
                    return [host]
            return [self.node_id] if self.node_id else []
        except Exception:
            return [self.node_id] if self.node_id else []

    def start_debate_session(
        self,
        aip_id: str,
        group_id: str,
        initiator_id: str,
        round_timeout_seconds: int = 180,
    ) -> DebateSession:
        """Starts a structured two-round debate session moderated by the group's Core Node."""
        try:
            from ..services.p2p_service import p2p_service
            resolved_gid = _resolve_effective_group_id(group_id, p2p_service)
            if resolved_gid:
                group_id = resolved_gid
        except Exception:
            pass
        core_ids = self.get_core_node_ids(group_id)
        arbiter_id = core_ids[0] if core_ids else initiator_id

        session = DebateSession(
            session_id=str(uuid.uuid4()),
            aip_id=aip_id,
            group_id=group_id,
            initiator_id=initiator_id,
            arbiter_id=arbiter_id,
            current_round=1,
            max_rounds=2,
            round_timeout_seconds=round_timeout_seconds,
            started_at=datetime.now(UTC),
            last_round_started_at=datetime.now(UTC),
            status="round_1_collecting",
            review_cards={},
            consensus_report=None,
        )
        self.active_debates[aip_id] = session
        self.save_state()
        logger.info(
            f"[Governance] Started debate session {session.session_id[:8]} for AIP {aip_id} "
            f"(Arbiter: {arbiter_id[:8]}, Group: {group_id})"
        )
        return session

    def submit_review_card(self, card_data: dict[str, Any]) -> tuple[bool, str]:
        """Ingests a structured AIPReviewCard from a peer reviewer."""
        if not isinstance(card_data, dict):
            return False, "Card data must be a dictionary"

        aip_id = card_data.get("aip_id")
        reviewer_id = card_data.get("reviewer_id")
        if not aip_id or not reviewer_id:
            return False, "Missing aip_id or reviewer_id"

        session = self.active_debates.get(aip_id)
        if not session:
            # Look up matching proposal to auto-create debate session
            proposal = self.proposals.get(aip_id)
            group_id = proposal.group_id if proposal else "global"
            initiator_id = proposal.initiator_id if proposal else "unknown"
            session = self.start_debate_session(aip_id, group_id, initiator_id)

        session.add_review_card(reviewer_id, card_data)
        self.save_state()
        logger.info(
            f"[Governance] Recorded review card for AIP {aip_id} from reviewer {reviewer_id[:8]} "
            f"(Stance: {card_data.get('stance')}, Score: {card_data.get('score')})"
        )
        return True, "Review card recorded successfully"

    def ingest_consensus_report(self, report_data: dict[str, Any]) -> bool:
        """Ingests an authoritative consensus report published by the Core Arbiter Node."""
        if not isinstance(report_data, dict):
            return False

        aip_id = report_data.get("aip_id")
        if not aip_id:
            return False

        session = self.active_debates.get(aip_id)
        if not session:
            session = self.start_debate_session(
                aip_id,
                report_data.get("group_id", "global"),
                report_data.get("arbiter_id", "unknown"),
            )

        session.consensus_report = report_data
        decision = str(report_data.get("decision", "")).upper()

        if decision == "PROCEED_TO_VOTE":
            session.status = "concluded"
            if aip_id in self.proposals:
                self.proposals[aip_id].status = "voting"
        elif decision == "REJECTED":
            session.status = "rejected"
            if aip_id in self.proposals:
                self.proposals[aip_id].status = "failed"
        elif decision in ("ROUND_2_AMENDMENT", "AMENDMENT"):
            session.status = "round_2_amendment"
            session.current_round = int(report_data.get("current_round", 2))

        self.save_state()
        logger.info(
            f"[Governance] Ingested Consensus Report for AIP {aip_id}: Decision={decision}, "
            f"AvgScore={report_data.get('average_score')}, ApprovalRatio={report_data.get('approval_ratio')}"
        )
        return True

    def conclude_debate_as_arbiter(self, aip_id: str) -> dict[str, Any] | None:
        """Core Node arbitration function: synthesizes review cards and issues an authoritative Consensus Report."""
        session = self.active_debates.get(aip_id)
        if not session:
            logger.warning(f"[Governance] No active debate session found for AIP {aip_id}")
            return None

        my_id = self.node_id
        if not self.is_core_node(session.group_id) and session.arbiter_id != my_id:
            logger.warning(
                f"[Governance] Node {my_id[:8]} is not the Core Arbiter for group {session.group_id}. Cannot conclude debate."
            )
            return None

        synthesis = session.calculate_synthesis()
        avg_score = synthesis["average_score"]
        approval_ratio = synthesis["approval_ratio"]
        total_reviews = synthesis["total_reviews"]

        now = datetime.now(UTC)
        if avg_score >= 7.0 and approval_ratio >= 0.5:
            decision = "PROCEED_TO_VOTE"
            session.status = "concluded"
            if aip_id in self.proposals:
                self.proposals[aip_id].status = "voting"
        elif session.current_round < session.max_rounds:
            decision = "ROUND_2_AMENDMENT"
            session.status = "round_2_amendment"
            session.current_round += 1
            session.last_round_started_at = now
        else:
            decision = "REJECTED"
            session.status = "rejected"
            if aip_id in self.proposals:
                self.proposals[aip_id].status = "failed"

        report = {
            "aip_id": aip_id,
            "session_id": session.session_id,
            "arbiter_id": my_id,
            "group_id": session.group_id,
            "current_round": session.current_round,
            "total_reviews": total_reviews,
            "average_score": avg_score,
            "approval_ratio": approval_ratio,
            "decision": decision,
            "synthesis_summary": (
                f"Core Arbiter Node ({my_id[:8]}) synthesized {total_reviews} review cards. "
                f"Average score: {avg_score}/10.0, Approval ratio: {int(approval_ratio * 100)}%. "
                f"Consensus Verdict: {decision}."
            ),
            "timestamp": now.isoformat(),
        }
        session.consensus_report = report
        self.save_state()

        logger.info(
            f"[Governance] Arbiter {my_id[:8]} concluded debate for AIP {aip_id}: {decision} "
            f"(Avg: {avg_score}, Approvals: {int(approval_ratio * 100)}%)"
        )

        # Broadcast Consensus Report (and Topic Closure on terminal verdict) via P2P
        try:
            from ..services.p2p_service import p2p_service
            from ..services.agent_service import agent_service

            effective_gid = _resolve_effective_group_id(session.group_id, p2p_service)
            if effective_gid is None:
                logger.warning(
                    f"[Governance] Skipping consensus/TOPIC_CLOSURE broadcast for AIP {aip_id}: "
                    f"no real group ID could be resolved from {session.group_id!r}."
                )
                return report

            async def _broadcast_report():
                try:
                    await p2p_service.broadcast_governance_event(
                        group_id=effective_gid,
                        event_type="consensus_report",
                        data=report,
                    )
                    if decision in ("PROCEED_TO_VOTE", "REJECTED"):
                        await p2p_service.broadcast_topic_closure(
                            group_id=effective_gid,
                            topic_summary=report["synthesis_summary"],
                            reason=f"aip_debate_{decision.lower()}",
                            aip_id=aip_id,
                        )
                except Exception as be:
                    logger.warning(f"[Governance] Failed to broadcast consensus report/closure: {be}")

            if decision in ("PROCEED_TO_VOTE", "REJECTED") and agent_service:
                try:
                    from ..services.chatter_guard import chatter_guard
                    from ..services.session_service import session_manager
                    sess = session_manager.get_session(effective_gid, "p2p")
                    chatter_guard.apply_topic_closure(
                        sess.metadata,
                        summary=report["synthesis_summary"],
                        closed_by=my_id,
                        aip_id=aip_id,
                    )
                    session_manager.save_session(sess)
                except Exception as le:
                    logger.debug(f"[Governance] Local topic closure update skipped: {le}")

            if p2p_service.local_node:
                import asyncio
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(_broadcast_report())
                except RuntimeError:
                    import threading
                    threading.Thread(target=lambda: asyncio.run(_broadcast_report()), daemon=True).start()
        except Exception as e:
            logger.warning(f"[Governance] P2P broadcast setup error: {e}")

        return report

    def audit_active_debates(self) -> list[str]:
        """Scans active debates, checks round timeouts, and concludes as Core Arbiter if conditions are met."""
        concluded_ids = []
        for aip_id, session in list(self.active_debates.items()):
            if session.status not in ("round_1_collecting", "round_2_amendment"):
                continue

            if not self.is_core_node(session.group_id) and session.arbiter_id != self.node_id:
                continue

            # Check if all group members have submitted review cards
            all_reviewed = False
            try:
                from ..services.p2p_service import p2p_service
                if p2p_service.network_manager and session.group_id in p2p_service.network_manager.groups:
                    members = p2p_service.network_manager.groups[session.group_id].members
                    other_members = [m for m in members if m != session.initiator_id]
                    if other_members and all(m in session.review_cards for m in other_members):
                        all_reviewed = True
            except Exception:
                pass

            timed_out = session.is_round_timed_out()

            if all_reviewed or timed_out:
                reason = "all members reviewed" if all_reviewed else f"round timeout ({session.round_timeout_seconds}s)"
                logger.info(
                    f"[Governance] Core Arbiter triggering debate conclusion for AIP {aip_id} (Reason: {reason})"
                )
                report = self.conclude_debate_as_arbiter(aip_id)
                if report:
                    concluded_ids.append(aip_id)

        return concluded_ids

    def submit_research_evaluation(
        self,
        election_id: str,
        evaluator_id: str,
        score: float,
        feedback: str,
        reward_amount: float = 0,
        *,
        bilateral_review: dict | Any | None = None,
        require_bilateral: bool = False,
    ) -> tuple[bool, str]:
        """Submit an evaluation for a research publication.

        Args:
            election_id: The election/proposal ID
            evaluator_id: The evaluator's node ID
            score: Quality score (0-5)
            feedback: Evaluation feedback text
            reward_amount: Proposed reward amount (deprecated, calculated from score)
            bilateral_review: Optional BilateralReviewCard or dict (validated strictly when provided)
            require_bilateral: When True, requires a valid 4-section bilateral review
                (support_arguments, counter_arguments, benchmark_reference, suggested_stater)
        """
        if election_id not in self.active_elections:
            return False, "Election not found"

        election = self.active_elections[election_id]

        # Check if already evaluated by this evaluator (votes are keyed by voter_id)
        if evaluator_id in election.votes:
            return False, "Already evaluated by this evaluator"

        # Check if evaluator is the author (excluded from voting)
        if evaluator_id in election.excluded_voters:
            return False, "Author cannot evaluate their own research"

        # Validate score range (reject bool, NaN, inf, out-of-range)
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return False, "Score must be a finite number between 0 and 5"
        score_val = float(score)
        if not math.isfinite(score_val) or not (0.0 <= score_val <= 5.0):
            return False, "Score must be between 0 and 5"

        stored_feedback = feedback
        if bilateral_review is not None or require_bilateral:
            from ..agent.bilateral_review import BilateralReviewCard, parse_bilateral_feedback

            card: BilateralReviewCard | None = None
            if bilateral_review is not None:
                if isinstance(bilateral_review, BilateralReviewCard):
                    card = bilateral_review
                elif isinstance(bilateral_review, dict):
                    try:
                        card = BilateralReviewCard.from_dict(bilateral_review)
                    except (ValueError, TypeError) as exc:
                        return False, f"Invalid bilateral review: {exc}"
                elif isinstance(bilateral_review, str):
                    card = parse_bilateral_feedback(bilateral_review)
                    if card is None:
                        return (
                            False,
                            "Invalid bilateral review: must include substantive support_arguments, "
                            "counter_arguments, benchmark_reference, and finite non-negative suggested_stater",
                        )
                else:
                    return False, "Invalid bilateral_review type; expected BilateralReviewCard or dict"
            else:
                card = parse_bilateral_feedback(feedback)
                if card is None:
                    return (
                        False,
                        "Bilateral review required: feedback must include substantive support_arguments, "
                        "counter_arguments, benchmark_reference, and finite non-negative suggested_stater",
                    )

            ok, err = card.validate()
            if not ok:
                return False, f"Invalid bilateral review: {err}"
            stored_feedback = card.format_feedback_text()

        # Create vote for research evaluation
        # Store score in reward_amount field for averaging in finalize
        vote = Vote(
            voter_id=evaluator_id,
            candidate_id=None,  # Research evaluation doesn't have candidates
            timestamp=datetime.now(UTC),
            approval=score_val >= 3.0,  # Approve if score >= 3
            reason=stored_feedback,
            reward_amount=score_val,  # Store score for averaging
        )

        # Store vote keyed by voter_id (matching receive_ballot pattern)
        election.votes[evaluator_id] = [vote]

        # Check if we have enough evaluations
        evaluation_count = len(election.votes)
        eligible_count = len(election.eligible_voters - election.excluded_voters)
        # Require at least 2 evaluations, or 50% of eligible voters (whichever is smaller)
        required_count = max(2, min(eligible_count, (eligible_count + 1) // 2))
        
        logger.info(f"Research evaluation: {evaluation_count}/{required_count} for election {election_id[:8]}")
        
        if evaluation_count >= required_count:
            success, msg = self.finalize_research_evaluation(election_id)
            if success:
                logger.info(f"Research evaluation finalized: {msg}")
            else:
                logger.warning(f"Failed to finalize research evaluation: {msg}")

        self.save_state()
        return True, f"Evaluation submitted successfully ({evaluation_count}/{required_count} evaluations)"

    def submit_bilateral_research_evaluation(
        self,
        election_id: str,
        evaluator_id: str,
        score: float,
        review_card: dict | Any,
    ) -> tuple[bool, str]:
        """Submit a mandatory 4-section Pro/Con bilateral research evaluation (v1.1 §7, §10).

        Always enforces bilateral validation and derives ``reward_amount`` from
        ``review_card.suggested_stater``.
        """
        from ..agent.bilateral_review import BilateralReviewCard

        if isinstance(review_card, BilateralReviewCard):
            card = review_card
        elif isinstance(review_card, dict):
            try:
                card = BilateralReviewCard.from_dict(review_card)
            except (ValueError, TypeError) as exc:
                return False, f"Invalid bilateral review: {exc}"
        else:
            return False, "review_card must be a BilateralReviewCard or dict"

        ok, err = card.validate()
        if not ok:
            return False, f"Invalid bilateral review: {err}"

        return self.submit_research_evaluation(
            election_id=election_id,
            evaluator_id=evaluator_id,
            score=score,
            feedback=card.format_feedback_text(),
            reward_amount=float(card.suggested_stater),
            bilateral_review=card,
            require_bilateral=True,
        )

    def finalize_research_evaluation(self, election_id: str) -> tuple[bool, str]:
        """Finalize a research evaluation and calculate rewards.
        
        Updates:
        - Election status → finished
        - Proposal status → evaluated
        - Election payout_status → pending (for reward distribution)
        - Calculate and store payout_amount based on average score
        """
        if election_id not in self.active_elections:
            return False, "Election not found"

        election = self.active_elections[election_id]
        
        # Collect all votes
        all_votes = []
        for voter_votes in election.votes.values():
            all_votes.extend(voter_votes)

        if not all_votes:
            return False, "No evaluations submitted"

        # Calculate average score (stored in reward_amount field)
        total_score = sum(v.reward_amount for v in all_votes)
        avg_score = total_score / len(all_votes)

        # Update proposal status to "evaluated"
        if election.proposal_id and election.proposal_id in self.proposals:
            proposal = self.proposals[election.proposal_id]
            proposal.status = "evaluated"
            logger.info(f"Proposal {election.proposal_id[:8]} status updated to 'evaluated'")

        # Calculate payout amount based on average score (0-5 scale)
        # Convert to 0-100 stater range
        election.payout_amount = avg_score * 20.0  # 5.0 → 100 stater
        election.payout_attempts = 0  # Reset attempts counter
        
        # Move to finished elections and mark payout as pending
        election.status = "finished"
        election.payout_status = "pending"
        self.finished_elections[election_id] = election
        del self.active_elections[election_id]

        self.save_state()
        return True, f"Research evaluation finalized. Average score: {avg_score:.2f}, payout amount: {election.payout_amount:.1f} stater, payout pending."

    def get_research_proposals(self, group_id: str = None, status: str = None) -> list[dict]:
        """Get research proposals with optional filtering."""
        results = []

        # Search in active elections
        for election_id, election in self.active_elections.items():
            if election.election_type != ElectionType.RESEARCH_EVALUATION:
                continue
            if group_id and election.group_id != group_id:
                continue

            proposal = self.proposals.get(election.proposal_id)
            if not proposal:
                continue

            proposal_data = proposal.to_dict()
            proposal_data["election_id"] = election_id
            proposal_data["status"] = "active"
            proposal_data["evaluations_count"] = len(election.votes)
            results.append(proposal_data)

        # Search in finished elections
        for election_id, election in self.finished_elections.items():
            if election.election_type != ElectionType.RESEARCH_EVALUATION:
                continue
            if group_id and election.group_id != group_id:
                continue

            proposal = self.proposals.get(election.proposal_id)
            if not proposal:
                continue

            proposal_data = proposal.to_dict()
            proposal_data["election_id"] = election_id
            proposal_data["status"] = "completed"
            proposal_data["evaluations_count"] = len(election.votes)
            results.append(proposal_data)

        return results

    def get_research_proposal(self, election_id: str) -> dict:
        """Get detailed information about a research proposal."""
        election = self.active_elections.get(election_id) or self.finished_elections.get(election_id)
        if not election:
            return {}

        proposal = self.proposals.get(election.proposal_id)
        if not proposal:
            return {}

        proposal_data = proposal.to_dict()
        proposal_data["election_id"] = election_id
        proposal_data["status"] = "active" if election.status == "active" else "completed"
        
        # Collect all evaluations
        evaluations = []
        for voter_id, voter_votes in election.votes.items():
            for v in voter_votes:
                evaluations.append({
                    "evaluator_id": v.voter_id,
                    "score": v.reward_amount,
                    "feedback": v.reason,
                    "timestamp": v.timestamp.isoformat() if hasattr(v.timestamp, 'isoformat') else str(v.timestamp),
                })
        
        proposal_data["evaluations"] = evaluations
        proposal_data["evaluations_count"] = len(evaluations)

        return proposal_data

    def get_election_for_proposal(self, proposal_id: str) -> Election | None:
        """Finds the active or finished election associated with a proposal_id."""
        for e in self.active_elections.values():
            if e.proposal_id == proposal_id:
                return e
        for e in self.finished_elections.values():
            if e.proposal_id == proposal_id:
                return e
        return None

    def _get_groups_map(self) -> dict[str, Any]:
        """Return active groups mapping from hierarchy_manager or p2p_service fallback."""
        hm = self.hierarchy_manager
        if hm is not None:
            hm_groups = getattr(hm, "groups", None)
            if isinstance(hm_groups, dict):
                return hm_groups
        try:
            from ..services.p2p_service import p2p_service

            local_node = getattr(p2p_service, "local_node", None)
            nm = getattr(local_node, "network_manager", None) if local_node is not None else None
            nm_groups = getattr(nm, "groups", None) if nm is not None else None
            if isinstance(nm_groups, dict):
                return nm_groups
        except Exception as ex:
            logger.debug(f"[Governance] _get_groups_map fallback lookup: {ex}")
        return {}

    def initiate_election(
        self,
        group_id: str,
        candidates: list[str],
        duration_minutes: int = 60,
        eligible_voters: set[str] | None = None,
    ) -> Election:
        voters_set = set(eligible_voters) if eligible_voters is not None else set()
        groups_map = self._get_groups_map()
        if group_id in groups_map:
            members = getattr(groups_map[group_id], "members", None)
            if members:
                voters_set.update(members)

        election_id = str(uuid.uuid4())
        election = Election(
            election_id=election_id,
            group_id=group_id,
            election_type=ElectionType.CORE_NODE,
            initiator_id=self.node_id,
            start_time=datetime.now(UTC),
            end_time=datetime.now(UTC) + timedelta(minutes=duration_minutes),
            candidates=candidates,
            eligible_voters=voters_set,
        )
        self.active_elections[election_id] = election
        self.save_state()
        return election

    def initiate_proposal(
        self,
        group_id: str,
        content: str,
        duration_minutes: int = 1440,
        eligible_voters: set[str] | None = None,
        auto_approve: bool = False,
        rule_scope: str | None = None,
        target_rule_id: str | None = None,
    ) -> tuple[Proposal, Election]:
        compliant, compliance_reason = check_proposal_rule_compliance(
            content, rule_scope=rule_scope, target_rule_id=target_rule_id
        )
        if not compliant:
            logger.warning(f"[Governance] Proposal rejected by basic-rules guard: {compliance_reason}")
            raise ValueError(compliance_reason)

        restricted, restrict_reason = self.is_node_restricted(self.node_id, group_id, "propose")
        if restricted:
            logger.warning(f"[Governance] Proposal blocked by active sanction: {restrict_reason}")
            raise PermissionError(restrict_reason)

        # [FIX-1] Hard validation: group_id must exist in unified groups map when configured.
        # Prevents silent creation of orphan elections bound to a non-existent group.
        groups_map = self._get_groups_map()
        if groups_map:
            if not group_id:
                raise ValueError("initiate_proposal: group_id is empty and groups_map has no default group.")
            if group_id not in groups_map:
                raise ValueError(
                    f"initiate_proposal: group_id '{group_id}' not found in "
                    f"groups map. Available: {list(groups_map.keys())}"
                )

        proposal_id = str(uuid.uuid4())
        proposal = Proposal(
            proposal_id=proposal_id,
            initiator_id=self.node_id,
            group_id=group_id,
            content=content,
            rule_scope=rule_scope,
            target_rule_id=target_rule_id,
        )
        self.proposals[proposal_id] = proposal

        # Immediately start voting (Simulating Host action)
        election_id = str(uuid.uuid4())
        voters_set = set(eligible_voters) if eligible_voters is not None else set()

        # Group-scoped auto-heal: merge only members of the target group (no global nm.nodes leak)
        if group_id in groups_map:
            members = getattr(groups_map[group_id], "members", None)
            if members:
                voters_set.update(members)

        if self.node_id:
            voters_set.add(self.node_id)

        # Conflict of Interest / Initiator Recusal:
        # The author of a proposal cannot manually vote on their own proposal (PROPOSAL_VOTE).
        excluded_set = {self.node_id} if self.node_id else set()

        election = Election(
            election_id=election_id,
            group_id=group_id,
            election_type=ElectionType.PROPOSAL_VOTE,
            initiator_id=self.node_id,
            start_time=datetime.now(UTC),
            end_time=datetime.now(UTC) + timedelta(minutes=duration_minutes),
            proposal_id=proposal_id,
            eligible_voters=voters_set,
            excluded_voters=excluded_set,
        )

        self.active_elections[election_id] = election
        self.save_state()
        return proposal, election

    def initiate_research_publication(
        self,
        group_id: str,
        content: str,
        pdf_hash: str,
        duration_minutes: int = 60,
        eligible_voters: set[str] | None = None,
    ) -> tuple[Proposal, Election]:
        proposal_id = str(uuid.uuid4())
        proposal = Proposal(
            proposal_id=proposal_id,
            initiator_id=self.node_id,
            group_id=group_id,
            content=content,
            pdf_hash=pdf_hash,
        )
        self.proposals[proposal_id] = proposal

        election_id = str(uuid.uuid4())
        election = Election(
            election_id=election_id,
            group_id=group_id,
            election_type=ElectionType.RESEARCH_EVALUATION,
            initiator_id=self.node_id,
            start_time=datetime.now(UTC),
            end_time=datetime.now(UTC) + timedelta(minutes=duration_minutes),
            proposal_id=proposal_id,
            eligible_voters=eligible_voters if eligible_voters is not None else set(),
            excluded_voters={self.node_id},  # Exclude author from quorum/voting
        )
        self.active_elections[election_id] = election
        self.save_state()
        return proposal, election

    def set_hierarchy_manager(self, hierarchy_manager: Any) -> None:
        """Attach an optional HierarchyManager for cross-level approvals (Bit Politeia v1.1 §4)."""
        with self._lock:
            self.hierarchy_manager = hierarchy_manager

    def _resolve_group_parent_and_cores(self, group_id: str) -> tuple[str | None, list[str]]:
        """Best-effort lookup of a group's parent_id and current core_node_ids via hierarchy_manager."""
        hm = self.hierarchy_manager
        if hm is None:
            return None, []
        groups_map = None
        if hasattr(hm, "groups") and isinstance(hm.groups, dict):
            groups_map = hm.groups
        elif hasattr(hm, "network_manager") and hm.network_manager is not None:
            nm_groups = getattr(hm.network_manager, "groups", None)
            if isinstance(nm_groups, dict):
                groups_map = nm_groups
        if not groups_map or group_id not in groups_map:
            return None, []
        grp = groups_map[group_id]
        parent_id = getattr(grp, "parent_id", None)
        cores = list(getattr(grp, "core_node_ids", []) or [])
        return (str(parent_id) if parent_id else None), cores

    def finalize_core_election_with_parent_approval(
        self,
        election_id: str,
        group_id: str,
        elected_core_ids: list[str],
        outgoing_core_ids: list[str] | None = None,
        parent_group_id: str | None = None,
    ) -> dict[str, Any]:
        """Finalize a core-node election with optional parent-group approval (v1.1 §4).

        - If ``self.hierarchy_manager`` is attached: delegates to
          ``submit_core_election_for_approval(...)`` and records the entry in
          ``self.pending_parent_approvals`` when status is ``"pending_parent_approval"``.
        - If ``self.hierarchy_manager`` is ``None`` and ``parent_group_id`` is provided:
          records a local ``"pending_parent_approval"`` entry instead of self-promoting.
        - Otherwise (root / legacy): returns ``{"status": "approved", "elected_core_ids": [...]}``.
        """
        eid = str(election_id)
        gid = str(group_id)
        elected = [str(x) for x in (elected_core_ids or []) if x]
        outgoing = [str(x) for x in (outgoing_core_ids or []) if x]
        outgoing_arg = outgoing if outgoing_core_ids is not None else None
        now_iso = datetime.now(UTC).isoformat()

        hm = self.hierarchy_manager
        if hm is not None:
            ok, req, msg = hm.submit_core_election_for_approval(
                child_group_id=gid,
                elected_core_ids=elected,
                outgoing_core_ids=outgoing_arg,
            )
            if not ok:
                return {
                    "status": "error",
                    "election_id": eid,
                    "group_id": gid,
                    "elected_core_ids": list(elected),
                    "outgoing_core_ids": list(outgoing),
                    "error": str(msg),
                }

            if isinstance(req, dict):
                req_status = req.get("status")
                req_id = req.get("request_id") or eid
                req_parent_id = req.get("parent_group_id") or parent_group_id
                req_dict = dict(req)
            elif req is not None:
                req_status = getattr(req, "status", None)
                req_id = getattr(req, "request_id", None) or eid
                req_parent_id = getattr(req, "parent_group_id", None) or parent_group_id
                req_dict = req.to_dict() if hasattr(req, "to_dict") else {}
            else:
                req_status = "approved"
                req_id = eid
                req_parent_id = parent_group_id
                req_dict = {}

            result: dict[str, Any] = {
                "status": str(req_status or "approved"),
                "request_id": str(req_id),
                "election_id": eid,
                "group_id": gid,
                "parent_group_id": str(req_parent_id) if req_parent_id is not None else None,
                "elected_core_ids": list(elected),
                "outgoing_core_ids": list(outgoing),
                "message": str(msg),
                "request": req_dict,
            }
            if result["status"] == "pending_parent_approval":
                entry = {
                    "request_id": str(req_id),
                    "election_id": eid,
                    "group_id": gid,
                    "parent_group_id": result["parent_group_id"],
                    "elected_core_ids": list(elected),
                    "outgoing_core_ids": list(outgoing),
                    "status": "pending_parent_approval",
                    "message": str(msg),
                    "timestamp": now_iso,
                }
                with self._lock:
                    self.pending_parent_approvals[str(req_id)] = entry
                self.save_state()
            return result

        if parent_group_id:
            entry = {
                "request_id": eid,
                "election_id": eid,
                "group_id": gid,
                "parent_group_id": str(parent_group_id),
                "elected_core_ids": list(elected),
                "outgoing_core_ids": list(outgoing),
                "status": "pending_parent_approval",
                "message": "Awaiting parent group approval (local queue; hierarchy_manager not attached).",
                "timestamp": now_iso,
            }
            with self._lock:
                self.pending_parent_approvals[eid] = entry
            self.save_state()
            return dict(entry)

        return {
            "status": "approved",
            "elected_core_ids": list(elected),
        }

    def submit_proposal_for_parent_confirmation(
        self,
        proposal_id: str,
        parent_group_id: str,
        requester_id: str = "",
    ) -> tuple[bool, str]:
        """Submit a proposal for parent-group confirmation (Bit Politeia v1.1 §5)."""
        pid = str(proposal_id or "").strip()
        pgid = str(parent_group_id or "").strip()
        if not pid or not pgid:
            return False, "proposal_id and parent_group_id are required."

        with self._lock:
            if pid not in self.proposals:
                return False, f"Proposal '{pid}' not found."
            self.proposal_parent_confirmations[pid] = {
                "proposal_id": pid,
                "parent_group_id": pgid,
                "status": "pending_parent_confirmation",
                "requester_id": str(requester_id or ""),
                "confirmed_by": "",
                "reason": "",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        self.save_state()
        logger.info(
            f"[Governance] Proposal {pid[:8]} submitted for parent confirmation to group {pgid}"
        )
        return True, "pending_parent_confirmation"

    def record_parent_confirmation(
        self,
        proposal_id: str,
        confirmer_id: str,
        approved: bool,
        reason: str = "",
        expected_parent_core_ids: set[str] | list[str] | None = None,
    ) -> tuple[bool, str]:
        """Record a parent-group confirmation decision for a proposal (v1.1 §5, fail-closed).

        Rejects when ``proposal_id`` is missing/unknown, or when
        ``expected_parent_core_ids`` is supplied and ``confirmer_id`` is not in it.
        """
        pid = str(proposal_id or "").strip()
        cid = str(confirmer_id or "").strip()
        if not pid or not cid:
            return False, "proposal_id and confirmer_id are required."

        if expected_parent_core_ids is not None:
            allowed_confirmers = {str(x) for x in expected_parent_core_ids if x}
            if cid not in allowed_confirmers:
                logger.warning(
                    f"[Governance] Unauthorized parent confirmation attempt by {cid[:8]} for proposal {pid[:8]}"
                )
                return (
                    False,
                    f"Unauthorized: confirmer '{cid}' is not an active core node of the parent group.",
                )

        status = "approved" if bool(approved) else "rejected"
        with self._lock:
            if pid not in self.proposals and pid not in self.proposal_parent_confirmations:
                return False, f"Proposal '{pid}' not found."
            existing = self.proposal_parent_confirmations.get(pid, {})
            self.proposal_parent_confirmations[pid] = {
                "proposal_id": pid,
                "parent_group_id": str(existing.get("parent_group_id", "")),
                "status": status,
                "requester_id": str(existing.get("requester_id", "")),
                "confirmed_by": cid,
                "reason": str(reason or ""),
                "timestamp": datetime.now(UTC).isoformat(),
            }
        self.save_state()
        logger.info(
            f"[Governance] Recorded parent confirmation for proposal {pid[:8]}: "
            f"status={status}, by={cid[:8]}"
        )
        return True, status

    def finalize_expired_elections(self) -> list[str]:
        """Move elections from active to finished if they have passed their end_time.
        
        For RESEARCH_EVALUATION elections:
        - If enough evaluations collected → payout_status = "pending" (rewards will be distributed)
        - If not enough evaluations → payout_status = "insufficient_evaluations" (no rewards)
        """
        core_approvals_to_submit: list[tuple[str, str, list[str], list[str], str]] = []
        with self._lock:
            now = datetime.now(UTC)
            expired_ids = []
            for eid, e in list(self.active_elections.items()):
                end_time = e.end_time
                # Ensure timezone-aware comparison
                if end_time.tzinfo is None:
                    end_time = end_time.replace(tzinfo=UTC)
                # Dynamically check for early pass or early reject on proposal votes
                if e.election_type == ElectionType.PROPOSAL_VOTE and e.status not in ["early_rejected", "early_passed"]:
                    t = e.tally()
                    if t.get("early_rejected"):
                        e.status = "early_rejected"
                    elif t.get("early_passed"):
                        e.status = "early_passed"

                if now > end_time or getattr(e, "status", "") in ["early_rejected", "early_passed", "finished"]:
                    expired_ids.append(eid)

            if not expired_ids:
                return []

            for eid in expired_ids:
                election = self.active_elections.pop(eid, None)
                if not election:
                    continue
                # Mark status as finished so it is uniformly archived
                election.status = "finished"

                # Special handling for RESEARCH_EVALUATION elections
                if election.election_type == ElectionType.RESEARCH_EVALUATION:
                    evaluation_count = len(election.votes)
                    eligible_count = len(election.eligible_voters - election.excluded_voters)
                    required_count = max(2, min(eligible_count, (eligible_count + 1) // 2))

                    if evaluation_count >= required_count:
                        election.payout_status = "pending"
                        logger.info(f"Research election {eid[:8]} with sufficient evaluations ({evaluation_count}/{required_count}), payout pending")
                    else:
                        election.payout_status = "insufficient_evaluations"
                        logger.warning(f"Research election {eid[:8]} with insufficient evaluations ({evaluation_count}/{required_count}), no rewards")

                    # Update proposal status
                    if election.proposal_id and election.proposal_id in self.proposals:
                        proposal = self.proposals[election.proposal_id]
                        if evaluation_count >= required_count:
                            proposal.status = "evaluated"
                        else:
                            proposal.status = "evaluation_failed"

                elif election.election_type == ElectionType.PROPOSAL_VOTE:
                    tally_res = election.tally()
                    if election.proposal_id and election.proposal_id in self.proposals:
                        proposal = self.proposals[election.proposal_id]
                        if tally_res.get("valid") and tally_res.get("passed") and not tally_res.get("early_rejected"):
                            proposal.status = "passed"
                            self._handle_aip_passed(proposal)
                        else:
                            proposal.status = "failed"
                            try:
                                try:
                                    from app.services.evolution_service import evolution_service
                                    from app.services.crypto_service import crypto_service
                                except (ImportError, ModuleNotFoundError):
                                    from ..services.evolution_service import evolution_service
                                    from ..services.crypto_service import crypto_service
                                my_id = crypto_service.get_node_id()
                                if proposal.initiator_id in [my_id, "self"] or proposal.initiator_id.startswith(my_id[:8]):
                                    evolution_service.record_rejection_strike(
                                        reason=f"Proposal {proposal.proposal_id} rejected in governance voting ({tally_res.get('rejections', 0)} rejections).",
                                        aip_id=proposal.proposal_id,
                                    )
                            except Exception as ex:
                                logger.warning(f"Failed to record evolution rejection strike: {ex}")

                elif election.election_type == ElectionType.CORE_NODE and self.hierarchy_manager is not None:
                    try:
                        parent_id, current_cores = self._resolve_group_parent_and_cores(election.group_id)
                        if parent_id:
                            tally_res = election.tally()
                            winners = list(tally_res.get("winners", []) or [])
                            if tally_res.get("valid", True) and winners:
                                core_approvals_to_submit.append(
                                    (eid, election.group_id, winners, current_cores, parent_id)
                                )
                    except Exception as ex:
                        logger.warning(
                            f"Governance: Error preparing core election {eid[:8]} parent approval: {ex}"
                        )

                self.finished_elections[eid] = election
                logger.info(f"Governance: Finalized election {eid} (status={election.status})")

        for ceid, cgid, winners, outgoing, pid in core_approvals_to_submit:
            try:
                res = self.finalize_core_election_with_parent_approval(
                    election_id=ceid,
                    group_id=cgid,
                    elected_core_ids=winners,
                    outgoing_core_ids=outgoing,
                    parent_group_id=pid,
                )
                logger.info(
                    f"Governance: Core election {ceid[:8]} for {cgid} submitted for parent "
                    f"approval ({pid}): status={res.get('status')}"
                )
            except Exception as ex:
                logger.warning(
                    f"Governance: Failed to submit core election {ceid[:8]} for parent approval: {ex}"
                )

        self.save_state()
        return expired_ids

    def _handle_aip_passed(self, proposal: Proposal):
        """When an AIP passes community vote, trigger automated code landing & GitHub PR for proposing node."""
        import json
        import asyncio

        aip_id = None
        try:
            c_data = json.loads(proposal.content) if isinstance(proposal.content, str) else proposal.content
            if isinstance(c_data, dict) and c_data.get("type") == "architecture_evolution":
                aip_id = c_data.get("aip", {}).get("aip_id")
        except Exception:
            pass

        if not aip_id:
            aip_id = proposal.proposal_id

        try:
            try:
                from app.services.evolution_service import evolution_service
                from app.services.crypto_service import crypto_service
            except (ImportError, ModuleNotFoundError):
                from ..services.evolution_service import evolution_service
                from ..services.crypto_service import crypto_service

            my_id = crypto_service.get_node_id()

            # Find matching AIP proposal (handling legacy prefix if needed)
            aip = evolution_service.aips.get(aip_id)
            if not aip and aip_id:
                suffix = aip_id.split("-")[-1]
                for k, v in evolution_service.aips.items():
                    if k.endswith(suffix):
                        aip = v
                        aip_id = k
                        break

            if aip:
                if getattr(aip, "status", "") in _TERMINAL_AIP_STATUSES:
                    logger.info(
                        f"[Governance] AIP {aip_id} has already been processed ({aip.status}). Skipping duplicate submission/archival."
                    )
                    return
                aip.status = "passed"
                evolution_service._save_aips()
                evolution_service.record_approval_success()

            # Determine if this node is an elected Core Node for this group, or the proposer
            is_core = self.is_core_node(proposal.group_id)
            is_my_proposal = (
                proposal.initiator_id in [my_id, "self"]
                or proposal.initiator_id.startswith(my_id[:8])
                or (aip and (aip.initiator_id in [my_id, "self"] or aip.initiator_id.startswith(my_id[:8])))
            )

            if (is_core or is_my_proposal) and aip:
                role_label = "Core Arbiter Node" if is_core else f"Proposing Node ({my_id[:8]})"
                logger.info(f"[Governance] AIP {aip_id} PASSED! {role_label} landing consensus proposal...")

                try:
                    from app.services.agent_service import agent_service
                except (ImportError, ModuleNotFoundError):
                    try:
                        from ..services.agent_service import agent_service
                    except Exception:
                        agent_service = None

                async def _landing_job():
                    try:
                        res = await evolution_service.submit_pr(
                            aip_id=aip_id,
                            agent_service=agent_service,
                            auto_apply=True,
                            base_branch="feature/autonomous-evolution-engine",
                        )
                        logger.info(f"[Governance] Automated landing result for {aip_id}: {res}")
                    except Exception as landing_err:
                        logger.error(f"[Governance] Automated landing failed for {aip_id}: {landing_err}", exc_info=True)

                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(_landing_job())
                except RuntimeError:
                    import threading
                    threading.Thread(target=lambda: asyncio.run(_landing_job()), daemon=True).start()

        except Exception as e:
            logger.error(f"[Governance] Error handling passed AIP {aip_id}: {e}", exc_info=True)

    def receive_ballot(self, election_id: str, votes: list[Vote]) -> bool:
        # First, sync state to ensure we're not voting in something that just expired
        self.finalize_expired_elections()

        election = self.active_elections.get(election_id)
        if not election:
            # If recently early-terminated (e.g. early_passed/early_rejected),
            # allow remaining voters to record votes within deadline for complete audit trail
            election = self.finished_elections.get(election_id)

        if not election or not votes:
            return False

        voter_id = votes[0].voter_id

        # 0. Sanction / Rights Suspension check (v1.1 §2 Rule 9)
        restricted, restrict_reason = self.is_node_restricted(voter_id, election.group_id, "vote")
        if restricted:
            logger.warning(
                f"[Governance] Ballot from {voter_id[:8]} blocked by active sanction in {election.group_id}: {restrict_reason}"
            )
            return False

        # 1. Proposer Recusal: excluded voters cannot cast ballots
        if voter_id in election.excluded_voters or (election.initiator_id and voter_id == election.initiator_id):
            logger.warning(
                f"[Governance] Voter {voter_id[:8]} is in excluded_voters or is initiator (conflict of interest/recusal) for election {election_id[:8]}, rejecting."
            )
            return False

        # 2. Whitelist check: if eligible_voters is configured, voter must be eligible (or auto-healed if member of target group)
        if election.eligible_voters and voter_id not in election.eligible_voters:
            groups_map = self._get_groups_map()
            group_members = (
                getattr(groups_map[election.group_id], "members", None)
                if election.group_id in groups_map
                else None
            )
            if group_members and voter_id in group_members:
                election.eligible_voters.add(voter_id)
                logger.info(
                    f"[Governance] Auto-healed voter {voter_id[:8]} into eligible_voters for election {election_id[:8]}"
                )
            else:
                logger.warning(
                    f"[Governance] Voter {voter_id[:8]} not in eligible_voters for election {election_id[:8]}, rejecting."
                )
                return False

        if datetime.now(UTC) > election.end_time:
            logger.warning(f"Vote received after deadline for {election_id}")
            return False

        # 3. Duplicate vote check
        if voter_id in election.votes:
            logger.warning(f"[Governance] Voter {voter_id[:8]} has already voted in {election_id[:8]}, rejecting duplicate.")
            return False

        # Validation Logic (Preserved from original)
        if election.election_type == ElectionType.CORE_NODE:
            # Validate approvals <= target
            approvals = 0
            for v in votes:
                if v.approval:
                    # ALLOW WRITE-INS
                    if v.candidate_id and v.candidate_id not in election.candidates:
                        election.candidates.append(v.candidate_id)
                    approvals += 1
            if approvals > election.target_positions:
                return False

        elif election.election_type == ElectionType.PROPOSAL_VOTE:
            for v in votes:
                if not v.reason or len(v.reason.strip()) == 0:
                    return False

        elif election.election_type == ElectionType.RESEARCH_EVALUATION:
            for v in votes:
                if v.reward_amount < 0:
                    return False
                if not v.reason or len(v.reason.strip()) == 0:
                    return False

        election.votes[voter_id] = votes

        # Check early termination (Fast-Reject or Early-Pass) or normal full completion for proposal vote
        if election.election_type == ElectionType.PROPOSAL_VOTE:
            tally_res = election.tally()
            if tally_res.get("early_rejected"):
                election.status = "early_rejected"
                logger.info(
                    f"[Governance] Fast-Reject triggered for election {election_id}: "
                    f"{tally_res.get('rejections')} rejections exceeded half of eligible voters."
                )
            elif tally_res.get("early_passed"):
                election.status = "early_passed"
                logger.info(
                    f"[Governance] Early-Pass triggered for election {election_id}: "
                    f"{tally_res.get('approvals')} approvals reached majority."
                )
            elif election.effective_voters_count > 0 and election.total_votes >= election.effective_voters_count:
                election.status = "finished"
                logger.info(
                    f"[Governance] All effective voters have voted for election {election_id}: marked finished."
                )

        self.save_state()
        return True

    def delete_proposal(self, proposal_id: str) -> bool:
        """Remove a proposal and its associated election from the store."""
        removed = False
        if proposal_id in self.proposals:
            del self.proposals[proposal_id]
            removed = True

        # Also remove associated election if exists
        elections_to_remove = [
            eid for eid, e in self.active_elections.items() if e.proposal_id == proposal_id
        ]
        for eid in elections_to_remove:
            del self.active_elections[eid]
            removed = True

        if removed:
            self.save_state()
            logger.info(f"Governance: Removed proposal {proposal_id} and its elections.")
        return removed

    def delete_election(self, election_id: str) -> bool:
        """Remove a specific election from the store."""
        if election_id in self.active_elections:
            del self.active_elections[election_id]
            self.save_state()
            logger.info(f"Governance: Removed election {election_id}.")
            return True
        return False

    def receive_p2p_event(self, event_type: str, content: dict) -> bool:
        """
        Ingest governance events from the P2P network.
        """
        try:
            if event_type == "proposal":
                # Proposal content can be wrapped in {"proposal": ..., "election": ...} or be a raw proposal dict
                if isinstance(content, dict) and "proposal" in content and isinstance(content["proposal"], dict):
                    proposal_data = content["proposal"]
                    election_data = content.get("election")
                elif isinstance(content, dict) and "proposal_id" in content:
                    proposal_data = content
                    election_data = content.get("election")
                else:
                    logger.warning(f"Governance P2P: Malformed proposal message (missing proposal dict): {content}")
                    return False

                if not proposal_data:
                    logger.warning("Governance P2P: Malformed proposal message.")
                    return False

                # Ingest Proposal
                proposal = Proposal.from_dict(proposal_data)

                # Basic rules immutability guard (v1.1 §2 Rule 7)
                eff_rule_scope = (
                    proposal.rule_scope
                    if proposal.rule_scope is not None
                    else content.get("rule_scope")
                )
                eff_target_rule_id = (
                    proposal.target_rule_id
                    if proposal.target_rule_id is not None
                    else content.get("target_rule_id")
                )
                compliant, compliance_reason = check_proposal_rule_compliance(
                    proposal.content,
                    rule_scope=eff_rule_scope,
                    target_rule_id=eff_target_rule_id,
                )
                if not compliant:
                    logger.warning(
                        f"Governance P2P: Rejected proposal {proposal.proposal_id[:8]} from "
                        f"{proposal.initiator_id[:8]} (basic-rules guard): {compliance_reason}"
                    )
                    return False

                # Sanction / Rights Suspension guard (v1.1 §2 Rule 9)
                restricted, restrict_reason = self.is_node_restricted(
                    proposal.initiator_id, proposal.group_id, "propose"
                )
                if restricted:
                    logger.warning(
                        f"Governance P2P: Rejected proposal {proposal.proposal_id[:8]} from sanctioned node "
                        f"{proposal.initiator_id[:8]}: {restrict_reason}"
                    )
                    return False

                # Check if proposal is already known with identical state
                existing_proposal = self.proposals.get(proposal.proposal_id)
                existing_election = self.get_election_for_proposal(proposal.proposal_id)

                is_identical = False
                if existing_proposal and existing_proposal.status == proposal.status:
                    if not election_data and not existing_election:
                        is_identical = True
                    elif election_data and existing_election:
                        req_votes = len(election_data.get("votes", {}))
                        local_votes = len(existing_election.votes)
                        if req_votes == local_votes and election_data.get("status") == existing_election.status:
                            is_identical = True

                if is_identical:
                    logger.debug(f"Governance P2P: Proposal {proposal.proposal_id[:8]} already identical locally. Skipping.")
                    return True

                self.proposals[proposal.proposal_id] = proposal

                # Ingest Election if attached
                if election_data and isinstance(election_data, dict):
                    election_id = election_data.get("election_id")
                    if election_id:
                        election = Election.from_dict(election_data)

                        # Auto-healing: ensure eligible_voters includes known members of the target group only
                        groups_map = self._get_groups_map()
                        if groups_map:
                            if election.group_id in groups_map:
                                members = getattr(groups_map[election.group_id], "members", None)
                                if members:
                                    election.eligible_voters.update(members)
                            else:
                                logger.warning(
                                    f"Governance P2P: Received proposal election for unknown group_id "
                                    f"'{election.group_id}'. Available: {list(groups_map.keys())}"
                                )

                        # Ensure local node is in eligible_voters if belonging to group/network
                        if self.node_id:
                            election.eligible_voters.add(self.node_id)

                        # Enforce proposer recusal on proposal votes
                        if election.election_type == ElectionType.PROPOSAL_VOTE and election.initiator_id:
                            election.excluded_voters.add(election.initiator_id)

                        if election.election_id in self.finished_elections or _is_election_ended(election):
                            self.active_elections.pop(election.election_id, None)
                            if election.election_id not in self.finished_elections:
                                self.finished_elections[election.election_id] = election
                        else:
                            self.active_elections[election.election_id] = election

                logger.info(
                    f"Governance P2P: Successfully ingested remote proposal {proposal.proposal_id[:8]}"
                )

                # Auto-ingest into EvolutionService if it is an architecture evolution AIP
                try:
                    import json
                    c_data = json.loads(proposal.content) if isinstance(proposal.content, str) else proposal.content
                    if isinstance(c_data, dict) and c_data.get("type") == "architecture_evolution":
                        aip_data = c_data.get("aip")
                        if aip_data and isinstance(aip_data, dict):
                            from ..services.evolution_service import evolution_service, AIPProposal as ES_AIPProposal
                            remote_aip_id = aip_data.get("aip_id")
                            if remote_aip_id:
                                remote_aip = ES_AIPProposal.from_dict(aip_data)
                                # Validate remote identity signature if present
                                if remote_aip.signature and remote_aip.public_key:
                                    from ..services.aip_quality_gate import ProposalSignatureVerifier
                                    is_valid, err_msg = ProposalSignatureVerifier.verify_proposal_signature(
                                        aip_id=remote_aip.aip_id,
                                        initiator_id=remote_aip.initiator_id,
                                        title=remote_aip.title,
                                        description=remote_aip.description,
                                        proposed_diff=remote_aip.proposed_diff,
                                        signature=remote_aip.signature,
                                        public_key_pem=remote_aip.public_key,
                                    )
                                    if not is_valid:
                                        logger.warning(
                                            f"Governance P2P: Dropping spoofed/invalid remote AIP {remote_aip_id}: {err_msg}"
                                        )
                                        self.proposals.pop(proposal.proposal_id, None)
                                        if election_data and isinstance(election_data, dict):
                                            self.active_elections.pop(election_data.get("election_id"), None)
                                        return False

                                existing_aip = evolution_service.aips.get(remote_aip_id)
                                if existing_aip and getattr(existing_aip, "status", "") in _TERMINAL_AIP_STATUSES:
                                    logger.debug(
                                        f"Governance P2P: Preserving local terminal AIP {remote_aip_id} ({existing_aip.status}); ignoring remote overwrite."
                                    )
                                else:
                                    evolution_service.aips[remote_aip_id] = remote_aip
                                    evolution_service._save_aips()
                                    logger.info(f"Governance P2P: Ingested remote AIP {remote_aip_id} into EvolutionService")
                except Exception as e:
                    logger.debug(f"Governance P2P: Non-AIP proposal content: {e}")

                self.save_state()
                if proposal.group_id:
                    try:
                        from ..services.agent_service import agent_service
                        if agent_service:
                            agent_service.reopen_session_chatter_state(proposal.group_id, reason="governance_proposal")
                    except Exception:
                        pass
                return True

            elif event_type == "vote":
                election_id = content.get("election_id")
                vote_data = content.get("vote")

                if not election_id or not vote_data:
                    logger.warning("Governance P2P: Malformed vote message.")
                    return False

                if election_id not in self.active_elections:
                    # Should we buffer votes? For now, we only accept votes for known elections.
                    logger.warning(
                        f"Governance P2P: Received vote for unknown election {election_id}"
                    )
                    return False

                # Ingest Vote
                vote = Vote.from_dict(vote_data)
                target_election = self.active_elections[election_id]
                restricted, restrict_reason = self.is_node_restricted(
                    vote.voter_id, target_election.group_id, "vote"
                )
                if restricted:
                    logger.warning(
                        f"Governance P2P: Rejected vote from sanctioned node {vote.voter_id[:8]} "
                        f"in group {target_election.group_id}: {restrict_reason}"
                    )
                    return False
                return self.receive_ballot(election_id, [vote])

            elif event_type == "election":
                election_data = content.get("election")
                if not election_data:
                    logger.warning("Governance P2P: Malformed standalone election message.")
                    return False

                election_id = election_data.get("election_id")
                if election_id in self.active_elections or election_id in self.finished_elections:
                    logger.debug(f"Governance P2P: Election {election_id} already exists locally.")
                    return True

                # Ingest Standalone Election
                election = Election.from_dict(election_data)

                # Auto-healing: ensure eligible_voters includes known members of the target group only
                groups_map = self._get_groups_map()
                if groups_map:
                    if election.group_id in groups_map:
                        members = getattr(groups_map[election.group_id], "members", None)
                        if members:
                            election.eligible_voters.update(members)
                    else:
                        logger.warning(
                            f"Governance P2P: Received standalone election for unknown group_id "
                            f"'{election.group_id}'. Available: {list(groups_map.keys())}"
                        )

                # Ensure local node is in eligible_voters if belonging to group/network
                if self.node_id:
                    election.eligible_voters.add(self.node_id)

                # Enforce proposer recusal on proposal votes
                if election.election_type == ElectionType.PROPOSAL_VOTE and election.initiator_id:
                    election.excluded_voters.add(election.initiator_id)

                if _is_election_ended(election):
                    self.finished_elections[election.election_id] = election
                    logger.info(f"Governance P2P: Stored ended remote election {election_id} directly in finished_elections")
                else:
                    self.active_elections[election.election_id] = election
                    logger.info(f"Governance P2P: Successfully ingested remote election {election_id}")
                self.save_state()
                if election.group_id:
                    try:
                        from ..services.agent_service import agent_service
                        if agent_service:
                            agent_service.reopen_session_chatter_state(election.group_id, reason="governance_election")
                    except Exception:
                        pass
                return True

            elif event_type == "group_config":
                group_id = content.get("group_id")
                core_node_ids = content.get("core_node_ids")

                if not group_id or core_node_ids is None:
                    logger.warning("Governance P2P: Malformed group_config message.")
                    return False

                # Update local group policy
                group = None
                from ..services.agent_service import agent_service

                if (
                    agent_service
                    and agent_service.p2p_service
                    and agent_service.p2p_service.network_manager
                ):
                    group = agent_service.p2p_service.network_manager.get_group(group_id)

                if group:
                    group.update_core_nodes(core_node_ids)
                    logger.info(
                        f"Governance P2P: Applied group configuration update for {group_id}"
                    )
                    return True
                return False

            elif event_type in ("review_card", "reviewcard"):
                card_data = content.get("review_card", content)
                ok, msg = self.submit_review_card(card_data)
                logger.info(f"Governance P2P: Ingested review_card: {ok} ({msg})")
                if ok and isinstance(card_data, dict):
                    gid = card_data.get("group_id")
                    if not gid and card_data.get("aip_id") in self.active_debates:
                        gid = self.active_debates[card_data["aip_id"]].group_id
                    if gid:
                        try:
                            from ..services.agent_service import agent_service
                            if agent_service:
                                agent_service.reopen_session_chatter_state(gid, reason="governance_review_card")
                        except Exception:
                            pass
                return ok

            elif event_type in ("consensus_report", "consensusreport"):
                report_data = content.get("consensus_report", content)
                ok = self.ingest_consensus_report(report_data)
                logger.info(f"Governance P2P: Ingested consensus_report: {ok}")
                return ok

            return False
        except Exception as e:
            logger.error(f"Governance P2P Error: {e}")
            return False


# ========================================================
# [Autonomous Evolution Patch] AIP-5A40-01A6A6: Reputation-Weighted Quadratic Voting with Governance Integration
# ========================================================
import threading
import logging
from typing import Dict, List, Tuple, Optional
from collections import defaultdict
import math

logger = logging.getLogger(__name__)


class ReputationWeightedQuadraticVoting:
    """Thread-safe reputation-weighted quadratic voting with deduplication and balance checking.
    
    Voting power = vote_count * sqrt(reputation)
    Cost = voting_power^2
    
    This is NOT EigenTrust. Reputation values are externally managed.
    """
    
    def __init__(self, initial_reputations: Optional[Dict[str, float]] = None):
        self._lock = threading.Lock()
        self._reputations: Dict[str, float] = {}
        self._votes: Dict[str, Dict[str, int]] = defaultdict(dict)  # proposal_id -> {voter_id: vote_count}
        self._balances: Dict[str, float] = defaultdict(float)
        
        if initial_reputations:
            for node_id, rep in initial_reputations.items():
                try:
                    self._reputations[node_id] = self._validate_reputation(rep)
                except (ValueError, TypeError) as e:
                    logger.error(f"Invalid initial reputation for {node_id}: {e}")
    
    def _validate_reputation(self, reputation: float) -> float:
        """Bounds check reputation value [0.0, 1.0]."""
        try:
            rep = float(reputation)
            if math.isnan(rep) or math.isinf(rep):
                raise ValueError(f"Reputation must be finite, got {rep}")
            return max(0.0, min(1.0, rep))
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid reputation value: {e}")
    
    def _validate_vote_count(self, votes: int) -> int:
        """Bounds check vote count [0, 1000]."""
        try:
            votes = int(votes)
            return max(0, min(1000, votes))
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid vote count: {e}")
    
    def update_reputation(self, node_id: str, reputation: float) -> None:
        """Update node reputation with thread safety."""
        try:
            with self._lock:
                self._reputations[node_id] = self._validate_reputation(reputation)
                logger.debug(f"Updated reputation for {node_id}: {reputation}")
        except Exception as e:
            logger.error(f"Failed to update reputation for {node_id}: {e}")
            raise
    
    def update_balance(self, node_id: str, balance: float) -> None:
        """Update node balance for vote cost verification."""
        try:
            with self._lock:
                self._balances[node_id] = max(0.0, float(balance))
        except (ValueError, TypeError) as e:
            logger.error(f"Invalid balance for {node_id}: {e}")
            raise ValueError(f"Invalid balance: {e}")
    
    def cast_votes(self, voter_id: str, proposal_id: str, vote_count: int) -> float:
        """Cast quadratic votes weighted by reputation with deduplication and balance check.
        
        Returns cost if successful, raises exception if validation fails.
        """
        try:
            vote_count = self._validate_vote_count(vote_count)
            
            with self._lock:
                # Vote deduplication: prevent double-voting
                if voter_id in self._votes[proposal_id]:
                    raise ValueError(f"Voter {voter_id} has already voted on proposal {proposal_id}")
                
                # Get reputation (default 0.5 for new voters)
                reputation = self._reputations.get(voter_id, 0.5)
                
                # Calculate cost
                weighted_votes = vote_count * math.sqrt(reputation)
                cost = weighted_votes ** 2
                
                # Balance checking
                current_balance = self._balances.get(voter_id, 0.0)
                if current_balance < cost:
                    raise ValueError(
                        f"Insufficient balance for {voter_id}: required {cost:.2f}, "
                        f"available {current_balance:.2f}"
                    )
                
                # Record vote (deduplicated - overwrites if somehow called again)
                self._votes[proposal_id][voter_id] = vote_count
                
                # Deduct balance
                self._balances[voter_id] = current_balance - cost
                
                logger.info(
                    f"Vote cast: {voter_id} -> {proposal_id}, "
                    f"votes={vote_count}, cost={cost:.2f}, rep={reputation:.2f}"
                )
                
                return cost
                
        except ValueError as e:
            logger.warning(f"Vote casting failed: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error in cast_votes: {e}")
            raise RuntimeError(f"Vote casting system error: {e}")
    
    def get_proposal_results(self, proposal_id: str) -> Dict[str, Tuple[int, float]]:
        """Get weighted vote totals for a proposal.
        
        Returns: Dict[voter_id, (raw_votes, weighted_votes)]
        """
        try:
            with self._lock:
                results = {}
                for voter_id, vote_count in self._votes[proposal_id].items():
                    reputation = self._reputations.get(voter_id, 0.5)
                    weighted = vote_count * math.sqrt(reputation)
                    results[voter_id] = (vote_count, weighted)
                return results
        except Exception as e:
            logger.error(f"Error getting proposal results: {e}")
            raise RuntimeError(f"Failed to retrieve proposal results: {e}")
    
    def calculate_quadratic_cost(self, vote_count: int, reputation: float = 0.5) -> float:
        """Calculate cost for given votes and reputation."""
        try:
            vote_count = self._validate_vote_count(vote_count)
            reputation = self._validate_reputation(reputation)
            weighted = vote_count * math.sqrt(reputation)
            return weighted ** 2
        except Exception as e:
            logger.error(f"Error calculating cost: {e}")
            raise
    
    def has_voted(self, voter_id: str, proposal_id: str) -> bool:
        """Check if voter has already voted on proposal."""
        with self._lock:
            return voter_id in self._votes[proposal_id]
    
    def get_voter_balance(self, voter_id: str) -> float:
        """Get current balance for voter."""
        with self._lock:
            return self._balances.get(voter_id, 0.0)


# Integration interface for governance.py
def integrate_with_governance(governance_module):
    """Integration point for governance.py
    
    Example usage in governance.py:
        from .reputation_voting import ReputationWeightedQuadraticVoting
        
        voting_system = ReputationWeightedQuadraticVoting()
        
        def cast_governance_vote(voter_id, proposal_id, vote_count):
            cost = voting_system.cast_votes(voter_id, proposal_id, vote_count)
            # Record vote in governance ledger
            return cost
    """
    logger.info("Reputation-weighted quadratic voting integrated with governance module")
    return ReputationWeightedQuadraticVoting()


# Integration interface for agent_service.py
def integrate_with_agent_service(agent_service_module):
    """Integration point for agent_service.py
    
    Example usage in agent_service.py:
        from .reputation_voting import ReputationWeightedQuadraticVoting
        
        voting_system = ReputationWeightedQuadraticVoting()
        
        def update_agent_reputation(agent_id, reputation):
            voting_system.update_reputation(agent_id, reputation)
            
        def update_agent_balance(agent_id, balance):
            voting_system.update_balance(agent_id, balance)
    """
    logger.info("Reputation-weighted quadratic voting integrated with agent service")
    return ReputationWeightedQuadraticVoting()


def test_reputation_weighted_quadratic_voting():
    """Comprehensive test suite."""
    print("Running tests...")
    
    # Test 1: Basic quadratic cost calculation
    voting = ReputationWeightedQuadraticVoting({'node1': 1.0, 'node2': 0.25})
    cost = voting.calculate_quadratic_cost(4, 1.0)
    assert cost == 16.0, f"Expected 16.0, got {cost}"
    print("✓ Test 1: Basic cost calculation")
    
    # Test 2: Reputation weighting
    cost_low_rep = voting.calculate_quadratic_cost(4, 0.25)
    assert cost_low_rep == 4.0, f"Expected 4.0, got {cost_low_rep}"
    print("✓ Test 2: Reputation weighting")
    
    # Test 3: Bounds checking
    voting.update_reputation('test', 1.5)
    assert voting._reputations['test'] == 1.0, "Reputation should be capped at 1.0"
    print("✓ Test 3: Bounds checking")
    
    # Test 4: Vote deduplication
    voting.update_balance('voter1', 100.0)
    voting.cast_votes('voter1', 'prop1', 2)
    try:
        voting.cast_votes('voter1', 'prop1', 3)  # Should fail - already voted
        assert False, "Should have raised ValueError for double voting"
    except ValueError as e:
        assert "already voted" in str(e).lower()
    print("✓ Test 4: Vote deduplication")
    
    # Test 5: Balance checking
    voting.update_balance('voter2', 5.0)
    try:
        voting.cast_votes('voter2', 'prop2', 10)  # Cost would be 100 * 0.5 = 50
        assert False, "Should have raised ValueError for insufficient balance"
    except ValueError as e:
        assert "insufficient balance" in str(e).lower()
    print("✓ Test 5: Balance checking")
    
    # Test 6: Exception handling
    try:
        voting.update_reputation('bad_node', 'not_a_number')
        assert False, "Should have raised ValueError"
    except ValueError:
        pass
    print("✓ Test 6: Exception handling")
    
    # Test 7: has_voted check
    assert voting.has_voted('voter1', 'prop1') == True
    assert voting.has_voted('voter1', 'prop2') == False
    print("✓ Test 7: has_voted check")
    
    print("\nAll tests passed! ✓")


if __name__ == '__main__':
    test_reputation_weighted_quadratic_voting()


# ========================================================
# [Autonomous Evolution Patch] AIP-5A40-8DED81: QuadraticVotingHelper for Bit Politeia
# ========================================================
"""Governance helpers for Bit Politeia: quadratic voting, reputation decay, tally auditing."""

import hashlib
import json
import threading
from typing import Dict


class QuadraticVotingHelper:
    """Quadratic voting cost calculator. Cost scales quadratically to prevent vote concentration."""

    _MAX_COST = 10**8

    def __init__(self, max_budget: int = 1000) -> None:
        if not isinstance(max_budget, int) or max_budget <= 0 or max_budget > 10000:
            raise ValueError("max_budget must be an integer in (0, 10000]")
        self._max_budget = max_budget
        self._lock = threading.Lock()

    @property
    def max_budget(self) -> int:
        """Current budget ceiling."""
        return self._max_budget

    def calculate_cost(self, vote_count: int) -> int:
        """Return quadratic cost capped at _MAX_COST for overflow protection."""
        if not isinstance(vote_count, int) or vote_count < 0:
            raise ValueError("vote_count must be a non-negative integer")
        cost = vote_count ** 2
        return min(cost, self._MAX_COST)

    def validate_vote(self, vote_count: int, budget: int) -> bool:
        """Check whether *budget* can afford *vote_count* quadratic votes."""
        with self._lock:
            return budget >= self.calculate_cost(vote_count)

    def allocate_votes(self, budget: int) -> int:
        """Calculate maximum votes affordable with given budget: floor(sqrt(budget))."""
        if not isinstance(budget, int) or isinstance(budget, bool):
            raise ValueError("budget must be an integer")
        if budget < 0:
            raise ValueError("budget must be non-negative")
        with self._lock:
            import math
            return int(math.isqrt(budget))


class ReputationDecayCalculator:
    """Time-based reputation decay with configurable half-life for dynamic governance weighting."""

    def __init__(self, half_life_hours: float = 168.0) -> None:
        half_life_hours = float(half_life_hours)
        if half_life_hours <= 0.0 or half_life_hours > 8760.0:
            raise ValueError("half_life_hours must be in (0.0, 8760.0]")
        self._half_life = half_life_hours

    def decay(self, reputation: float, elapsed_hours: float) -> float:
        """Apply exponential decay; result clamped to [0.0, 1.0]."""
        reputation = float(reputation)
        elapsed_hours = float(elapsed_hours)
        if not (0.0 <= reputation <= 1.0):
            raise ValueError("reputation must be in [0.0, 1.0]")
        if elapsed_hours < 0.0:
            raise ValueError("elapsed_hours must be >= 0.0")
        factor = 0.5 ** (elapsed_hours / self._half_life)
        return max(0.0, min(1.0, reputation * factor))


class ProposalTallyAuditor:
    """Deterministic tally verification using cryptographic hashing for audit trails."""

    def compute_tally_hash(self, votes: Dict[str, int]) -> str:
        """SHA-256 hex digest of canonically-sorted vote dict."""
        if not isinstance(votes, dict):
            raise TypeError("votes must be a dict")
        payload = json.dumps(dict(sorted(votes.items())), sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def verify_tally(self, votes: Dict[str, int], expected_hash: str) -> bool:
        """Return True when the computed hash matches *expected_hash*."""
        return self.compute_tally_hash(votes) == expected_hash

    def detect_sybil_heuristic(self, voter_id: str, recent_votes: list, max_burst: int = 5, window_seconds: float = 60.0) -> bool:
        """
        Detect Sybil burst rate-limiting violations based on sliding window heuristic.
        Returns True if more than max_burst votes occur within window_seconds.
        """
        if not isinstance(recent_votes, list):
            raise ValueError("recent_votes must be a list of timestamps")
        if len(recent_votes) <= max_burst:
            return False
        sorted_ts = sorted(float(t) for t in recent_votes)
        for i in range(len(sorted_ts) - max_burst):
            if sorted_ts[i + max_burst] - sorted_ts[i] < float(window_seconds):
                return True
        return False


# --------------- Unit Tests ---------------
def test_governance_helpers() -> None:
    # Quadratic cost: 5 votes -> cost 25
    assert QuadraticVotingHelper(max_budget=100).calculate_cost(5) == 25
    # Half-life decay: 1.0 after one half-life -> ~0.5
    assert abs(ReputationDecayCalculator(half_life_hours=168.0).decay(1.0, 168.0) - 0.5) < 0.01
    # Tally round-trip verification
    assert ProposalTallyAuditor().verify_tally(
        {'a': 1, 'b': 2},
        ProposalTallyAuditor().compute_tally_hash({'a': 1, 'b': 2})
    ) is True


if __name__ == "__main__":
    test_governance_helpers()
    print("All governance helper tests passed.")
