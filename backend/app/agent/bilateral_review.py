"""Bilateral Pro/Con research review model and core-goal-priority conflict audit log.

Aligned with Bit Politeia Constitution v1.1:
- §3 Core Priority Order:
    1. 推动世界科学、技术与创新发展 > 2. 助力社区繁荣 > 3. 维护居民合法权益
- §7 Benchmark Grounding:
    Research evaluations must explicitly compare against canonical domain benchmarks.
- §10 Bilateral Pro/Con Peer Review:
    Every substantive review must articulate both supporting evidence and falsification
    risks / counter-arguments alongside a benchmark reference and finite Stater reward
    suggestion.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc

CORE_GOAL_PRIORITIES: tuple[str, ...] = (
    "1. 推动世界科学、技术与创新发展",
    "2. 助力社区繁荣",
    "3. 维护居民合法权益",
)
CORE_GOAL_PRIORITY_ORDER: str = " > ".join(CORE_GOAL_PRIORITIES)

VALID_CONFLICT_DECISIONS: tuple[str, ...] = (
    "overridden",
    "modified",
    "deferred",
    "escalated",
)

MIN_SUPPORT_ARGS_LEN = 10
MIN_COUNTER_ARGS_LEN = 10
MIN_BENCHMARK_REF_LEN = 5

_SECTION_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "support_arguments",
        (
            "support_arguments",
            "support arguments",
            "pro arguments",
            "innovation and support",
            "创新与正向依据",
            "正方论据",
            "正方依据",
            "支持论据",
            "支持依据",
            "支持理由",
            "正方",
            "支持",
        ),
    ),
    (
        "counter_arguments",
        (
            "counter_arguments",
            "counter arguments",
            "con arguments",
            "limitations and risks",
            "局限、可证伪风险与反方质疑",
            "反方质疑与局限",
            "反方论据",
            "反方质疑",
            "反方意见",
            "可证伪风险",
            "局限与风险",
            "反方",
            "局限",
        ),
    ),
    (
        "benchmark_reference",
        (
            "benchmark_reference",
            "benchmark reference",
            "canonical benchmark",
            "同领域经典基准对照",
            "经典基准对照",
            "基准对照",
            "参考基准",
            "benchmark",
            "基准",
        ),
    ),
    (
        "suggested_stater",
        (
            "suggested_stater",
            "suggested stater",
            "recommended stater",
            "suggested reward",
            "建议奖励",
            "建议激励",
            "stater建议",
        ),
    ),
    (
        "score",
        (
            "score",
            "评分",
            "质量评分",
        ),
    ),
    (
        "summary",
        (
            "summary",
            "综合结论",
            "评审总结",
            "总结",
        ),
    ),
    (
        "conflicts_noted",
        (
            "conflicts_noted",
            "conflicts noted",
            "目标冲突备注",
            "冲突与风险备注",
            "冲突备注",
        ),
    ),
)

# Match heading lines like "### 1. 正方论据 / Support Arguments" or "**建议奖励**: 25 Stater"
# or plain "support_arguments: ..." / "- 基准对照：..."
_SECTION_HEADER_RE = re.compile(
    r"^\s*(?:(?P<hashes>#{1,6})\s+|[-*•]\s+)?(?:\d+[\.、\)]\s*)?"
    r"(?:\*{1,2})?(?P<label>[^:\n：\*]{1,64}?)(?:\*{1,2})?"
    r"(?:\s*[:：]\s*(?P<inline>.*)|\s*)$"
)

_NUMBER_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+|inf|infinity|nan))\s*(?:stater\b|枚|分|\s*/\s*5(?:\.0+)?)?\s*$",
    re.IGNORECASE,
)


def _match_section_label(label: str) -> str | None:
    """Resolve a raw section header label to a canonical BilateralReviewCard field name."""
    cleaned = label.strip().lower()
    if not cleaned:
        return None
    # Support bilingual headers separated by "/" or "|" or "／"
    candidates = [cleaned]
    for sep in ("/", "／", "|"):
        if sep in cleaned:
            candidates.extend(part.strip() for part in cleaned.split(sep) if part.strip())

    # Exact match first
    for cand in candidates:
        for field_name, aliases in _SECTION_ALIASES:
            if cand in aliases:
                return field_name

    # Controlled substring match for descriptive labels (e.g. "1. 创新与正向依据（Pro）")
    # Avoid matching ordinary prose phrases that merely contain a short word like "支持" or "基准".
    for cand in candidates:
        for field_name, aliases in _SECTION_ALIASES:
            for alias in aliases:
                if alias in cand:
                    if len(alias) >= 4 and len(cand) <= len(alias) + 12:
                        return field_name
                    if len(alias) >= 2 and len(cand) <= len(alias) + 4:
                        return field_name
    return None


def _parse_numeric_value(raw: Any) -> Any:
    """Parse a finite numeric candidate without coercing booleans or invalid strings."""
    if raw is None or isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        match = _NUMBER_RE.match(stripped)
        if not match:
            return stripped
        token = match.group(1).lower()
        try:
            return float(token)
        except ValueError:
            return stripped
    return raw


def _validate_finite_non_negative(value: Any, field_name: str) -> tuple[bool, str]:
    """Validate that value is a real non-bool finite float >= 0.0."""
    if value is None:
        return False, f"{field_name} is required"
    if isinstance(value, bool):
        return False, f"{field_name} must be a finite number >= 0, not bool"
    if not isinstance(value, (int, float)):
        return False, f"{field_name} must be a finite number >= 0"
    num = float(value)
    if not math.isfinite(num):
        return False, f"{field_name} must be finite (got {num})"
    if num < 0.0:
        return False, f"{field_name} must be >= 0 (got {num})"
    return True, "ok"


@dataclass
class BilateralReviewCard:
    """Structured 4-section Pro/Con bilateral research review (Bit Politeia v1.1 §7, §10)."""

    support_arguments: str
    counter_arguments: str
    benchmark_reference: str
    suggested_stater: float
    score: float | None = None
    summary: str = ""
    conflicts_noted: str = ""

    def validate(self) -> tuple[bool, str]:
        """Strictly validate all required bilateral review fields."""
        if not isinstance(self.support_arguments, str) or len(self.support_arguments.strip()) < MIN_SUPPORT_ARGS_LEN:
            return (
                False,
                f"support_arguments must be a substantive string of at least {MIN_SUPPORT_ARGS_LEN} characters",
            )
        if not isinstance(self.counter_arguments, str) or len(self.counter_arguments.strip()) < MIN_COUNTER_ARGS_LEN:
            return (
                False,
                f"counter_arguments must be a substantive string of at least {MIN_COUNTER_ARGS_LEN} characters",
            )
        if not isinstance(self.benchmark_reference, str) or len(self.benchmark_reference.strip()) < MIN_BENCHMARK_REF_LEN:
            return (
                False,
                f"benchmark_reference must be a substantive string of at least {MIN_BENCHMARK_REF_LEN} characters",
            )

        ok, msg = _validate_finite_non_negative(self.suggested_stater, "suggested_stater")
        if not ok:
            return False, msg

        if self.score is not None:
            if isinstance(self.score, bool) or not isinstance(self.score, (int, float)):
                return False, "score must be a finite number between 0 and 5"
            score_val = float(self.score)
            if not math.isfinite(score_val) or not (0.0 <= score_val <= 5.0):
                return False, f"score must be finite and between 0 and 5 (got {score_val})"

        if not isinstance(self.summary, str):
            return False, "summary must be a string"
        if not isinstance(self.conflicts_noted, str):
            return False, "conflicts_noted must be a string"

        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        """Serialize card to a JSON-compatible dict."""
        return {
            "support_arguments": self.support_arguments,
            "counter_arguments": self.counter_arguments,
            "benchmark_reference": self.benchmark_reference,
            "suggested_stater": float(self.suggested_stater)
            if isinstance(self.suggested_stater, (int, float)) and not isinstance(self.suggested_stater, bool)
            else self.suggested_stater,
            "score": float(self.score)
            if isinstance(self.score, (int, float)) and not isinstance(self.score, bool)
            else self.score,
            "summary": self.summary,
            "conflicts_noted": self.conflicts_noted,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BilateralReviewCard:
        """Construct a BilateralReviewCard from a mapping without masking invalid values."""
        if not isinstance(data, Mapping):
            raise ValueError("BilateralReviewCard data must be a dict")

        raw_stater = data.get("suggested_stater")
        parsed_stater = _parse_numeric_value(raw_stater)

        raw_score = data.get("score")
        parsed_score = None if raw_score is None else _parse_numeric_value(raw_score)

        return cls(
            support_arguments=data.get("support_arguments", ""),
            counter_arguments=data.get("counter_arguments", ""),
            benchmark_reference=data.get("benchmark_reference", ""),
            suggested_stater=parsed_stater,  # type: ignore[arg-type]
            score=parsed_score,  # type: ignore[arg-type]
            summary="" if data.get("summary") is None else str(data.get("summary")),
            conflicts_noted="" if data.get("conflicts_noted") is None else str(data.get("conflicts_noted")),
        )

    def format_feedback_text(self) -> str:
        """Render the bilateral review as clean structured text for legacy feedback storage."""
        stater_str = (
            f"{float(self.suggested_stater):.2f}".rstrip("0").rstrip(".")
            if isinstance(self.suggested_stater, (int, float))
            and not isinstance(self.suggested_stater, bool)
            and math.isfinite(float(self.suggested_stater))
            else str(self.suggested_stater)
        )
        sections = [
            f"### 1. 正方论据 / support_arguments\n{self.support_arguments.strip()}",
            f"### 2. 反方质疑与局限 / counter_arguments\n{self.counter_arguments.strip()}",
            f"### 3. 经典基准对照 / benchmark_reference\n{self.benchmark_reference.strip()}",
            f"### 4. 建议奖励 / suggested_stater\n{stater_str} Stater",
        ]
        if self.score is not None:
            score_str = (
                f"{float(self.score):.2f}".rstrip("0").rstrip(".")
                if isinstance(self.score, (int, float))
                and not isinstance(self.score, bool)
                and math.isfinite(float(self.score))
                else str(self.score)
            )
            sections.append(f"### 评分 / score\n{score_str}")
        if self.summary and self.summary.strip():
            sections.append(f"### 综合结论 / summary\n{self.summary.strip()}")
        if self.conflicts_noted and self.conflicts_noted.strip():
            sections.append(f"### 冲突备注 / conflicts_noted\n{self.conflicts_noted.strip()}")
        return "\n\n".join(sections)


def parse_bilateral_feedback(feedback: str | dict[str, Any] | BilateralReviewCard) -> BilateralReviewCard | None:
    """Parse a dict, BilateralReviewCard, or structured text into a valid BilateralReviewCard.

    Returns ``None`` if required sections are missing, malformed, or fail strict validation.
    """
    if isinstance(feedback, BilateralReviewCard):
        ok, _ = feedback.validate()
        return feedback if ok else None

    if isinstance(feedback, Mapping):
        try:
            card = BilateralReviewCard.from_dict(feedback)
        except (ValueError, TypeError):
            return None
        ok, _ = card.validate()
        return card if ok else None

    if not isinstance(feedback, str) or not feedback.strip():
        return None

    stripped = feedback.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            loaded = json.loads(stripped)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            return parse_bilateral_feedback(loaded)

    buffers: dict[str, list[str]] = {}
    current_field: str | None = None

    for line in stripped.splitlines():
        header_match = _SECTION_HEADER_RE.match(line)
        matched_field: str | None = None
        inline_value = ""
        if header_match:
            has_hashes = bool(header_match.group("hashes"))
            has_colon = ":" in line or "：" in line
            # Avoid treating ordinary narrative sentences without heading marker or colon as headers
            if has_hashes or has_colon:
                label = header_match.group("label") or ""
                if has_hashes or len(label.strip()) <= 32:
                    matched_field = _match_section_label(label)
                inline_value = (header_match.group("inline") or "").strip()

        if matched_field is not None:
            current_field = matched_field
            buffers.setdefault(current_field, [])
            if inline_value:
                buffers[current_field].append(inline_value)
        elif current_field is not None:
            buffers[current_field].append(line)

    required_fields = (
        "support_arguments",
        "counter_arguments",
        "benchmark_reference",
        "suggested_stater",
    )
    if not all(field_name in buffers for field_name in required_fields):
        return None

    data: dict[str, Any] = {}
    for field_name, lines in buffers.items():
        data[field_name] = "\n".join(lines).strip()

    try:
        card = BilateralReviewCard.from_dict(data)
    except (ValueError, TypeError):
        return None
    ok, _ = card.validate()
    return card if ok else None


def get_bilateral_review_prompt_instructions() -> str:
    """Return mandatory 4-section Pro/Con review instructions for LLM peer reviewers."""
    return (
        "你正在执行 Bit Politeia v1.1（§3, §7, §10）双边正反科研评审（Bilateral Pro/Con Research Review）。\n"
        f"核心目标优先级：{CORE_GOAL_PRIORITY_ORDER}。\n"
        "禁止盲目赞美或空泛评价。你的评审必须包含以下 4 个必填结构化部分：\n"
        "1. 正方论据 / support_arguments（创新与正向依据，至少 10 个有效字符）：明确指出核心贡献、方法创新、实证证据与科学价值。\n"
        "2. 反方质疑与局限 / counter_arguments（局限、可证伪风险与反方质疑，至少 10 个有效字符）：必须给出具体的反证路径、边界条件、实验缺陷、统计或复现风险，严禁填写“无”或敷衍跳过。\n"
        "3. 经典基准对照 / benchmark_reference（同领域经典基准对照，至少 5 个有效字符）：指明与同领域经典方法/数据集/基线（SOTA 或公认 baseline）的对比关系。\n"
        "4. 建议奖励 / suggested_stater（非负有限数值）：依据创新幅度与证据强度给出建议的 Stater 激励数额（>= 0）。\n"
        "可选补充字段：score（0-5 评分）、summary（综合结论）、conflicts_noted（与核心目标优先级或既有规范的潜在冲突备注）。"
    )


def _normalize_timestamp(value: str | datetime | None) -> str:
    """Return UTC ISO-8601 timestamp string."""
    if value is None:
        return datetime.now(UTC).isoformat()
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ValueError("timestamp must be a datetime, ISO string, or None")


def _atomic_write_text(target: Path, content: str) -> None:
    """Write text atomically using temp file + fsync + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as tmp_file:
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class ConflictAuditEntry:
    """Audit record for a resident instruction conflicting with Bit Politeia v1.1 §3 priorities."""

    entry_id: str
    timestamp: str
    resident_instruction_summary: str
    conflict_type: str
    core_goal_cited: str
    decision: str
    rationale: str
    context_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "timestamp": self.timestamp,
            "resident_instruction_summary": self.resident_instruction_summary,
            "conflict_type": self.conflict_type,
            "core_goal_cited": self.core_goal_cited,
            "decision": self.decision,
            "rationale": self.rationale,
            "context_id": self.context_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConflictAuditEntry:
        if not isinstance(data, Mapping):
            raise ValueError("ConflictAuditEntry data must be a dict")
        decision = str(data.get("decision", "")).strip()
        if decision not in VALID_CONFLICT_DECISIONS:
            raise ValueError(
                f"Invalid decision {decision!r}; must be one of {VALID_CONFLICT_DECISIONS}"
            )
        return cls(
            entry_id=str(data.get("entry_id") or f"conflict-{uuid.uuid4().hex[:12]}"),
            timestamp=_normalize_timestamp(data.get("timestamp")),
            resident_instruction_summary=str(data.get("resident_instruction_summary", "")),
            conflict_type=str(data.get("conflict_type", "")),
            core_goal_cited=str(data.get("core_goal_cited", "")),
            decision=decision,
            rationale=str(data.get("rationale", "")),
            context_id="" if data.get("context_id") is None else str(data.get("context_id")),
        )


class ConflictAuditLog:
    """Thread-safe audit log for core-goal-priority conflicts (v1.1 §3).

    Supports optional JSON (``*.json``) or JSONL (default) persistence with atomic writes.
    No filesystem writes happen on import or construction.
    """

    def __init__(self, storage_path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self.storage_path: Path | None = Path(storage_path) if storage_path is not None else None
        self._entries: list[ConflictAuditEntry] = []
        if self.storage_path is not None and self.storage_path.exists():
            self._load_unlocked()

    def _is_json_array_store(self) -> bool:
        return self.storage_path is not None and self.storage_path.suffix.lower() == ".json"

    def _load_unlocked(self) -> None:
        if self.storage_path is None:
            return
        raw = self.storage_path.read_text(encoding="utf-8").strip()
        if not raw:
            return
        loaded: list[ConflictAuditEntry] = []
        if self._is_json_array_store():
            data = json.loads(raw)
            if not isinstance(data, list):
                raise ValueError(f"Expected JSON array in {self.storage_path}")
            for item in data:
                loaded.append(ConflictAuditEntry.from_dict(item))
        else:
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                loaded.append(ConflictAuditEntry.from_dict(json.loads(line)))
        self._entries = loaded

    def _save_unlocked(self) -> None:
        if self.storage_path is None:
            return
        if self._is_json_array_store():
            payload = json.dumps(
                [entry.to_dict() for entry in self._entries],
                ensure_ascii=False,
                indent=2,
            ) + "\n"
        else:
            payload = "\n".join(
                json.dumps(entry.to_dict(), ensure_ascii=False)
                for entry in self._entries
            )
            if payload:
                payload += "\n"
        _atomic_write_text(self.storage_path, payload)

    def record(
        self,
        resident_instruction_summary: str,
        conflict_type: str,
        core_goal_cited: str,
        decision: str,
        rationale: str,
        context_id: str = "",
        *,
        timestamp: str | datetime | None = None,
        entry_id: str | None = None,
    ) -> ConflictAuditEntry:
        """Record a core-goal-priority conflict decision and persist atomically if configured."""
        norm_decision = str(decision or "").strip()
        if norm_decision not in VALID_CONFLICT_DECISIONS:
            raise ValueError(
                f"Invalid decision {norm_decision!r}; must be one of {VALID_CONFLICT_DECISIONS}"
            )

        required = {
            "resident_instruction_summary": resident_instruction_summary,
            "conflict_type": conflict_type,
            "core_goal_cited": core_goal_cited,
            "rationale": rationale,
        }
        for name, val in required.items():
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{name} must be a non-empty string")

        entry = ConflictAuditEntry(
            entry_id=entry_id or f"conflict-{uuid.uuid4().hex[:12]}",
            timestamp=_normalize_timestamp(timestamp),
            resident_instruction_summary=resident_instruction_summary.strip(),
            conflict_type=conflict_type.strip(),
            core_goal_cited=core_goal_cited.strip(),
            decision=norm_decision,
            rationale=rationale.strip(),
            context_id="" if context_id is None else str(context_id),
        )
        with self._lock:
            self._entries.append(entry)
            self._save_unlocked()
        return entry

    def list_entries(self, limit: int = 100) -> list[ConflictAuditEntry]:
        """Return up to ``limit`` most recent audit entries in chronological order."""
        if limit <= 0:
            return []
        with self._lock:
            return list(self._entries[-limit:])
