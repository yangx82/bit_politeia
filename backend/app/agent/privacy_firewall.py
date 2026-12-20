"""Unified deterministic outbound privacy & secret firewall for P2P paths.

Inspects all text leaving the node via P2P channels (both pipeline NotifyStage
and direct ``agent_service.send_p2p_message`` calls) to block or redact:
- Private key PEM blocks
- API keys, cloud/VCS tokens, bearer tokens, and secret assignments
- Raw ``.env`` secret dumps
- Local absolute filesystem paths
- Resident PII (emails, phone numbers, ID cards, configured identifiers)
- Legacy resident-internal directive keywords
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any


@dataclass(frozen=True)
class PrivacyCheckResult:
    """Outcome of inspecting outbound P2P text."""

    blocked: bool
    sanitized_text: str
    findings: list[str] = field(default_factory=list)
    severity: str = "NONE"  # "NONE" | "LOW" | "HIGH" | "CRITICAL"


_SEVERITY_RANK: dict[str, int] = {
    "NONE": 0,
    "LOW": 1,
    "HIGH": 2,
    "CRITICAL": 3,
}

# Preserve backward compatibility with pipeline.py's legacy internal-report check
LEGACY_INTERNAL_KEYWORDS: tuple[str, ...] = (
    "居民",
    "指示",
    "汇报",
    "请示",
    "Owner",
    "Resident",
    "報告",
    "請示",
)

# CRITICAL patterns: always block and redact matched spans
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?",
    re.MULTILINE,
)

_API_KEY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("critical:api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    (
        "critical:github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    ),
    ("critical:aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("critical:google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("critical:slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("critical:bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE)),
)

_ENV_SECRET_DUMP_RE = re.compile(
    r"\b(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|GOOGLE_API_KEY|GEMINI_API_KEY|"
    r"DEEPSEEK_API_KEY|LLM_API_KEY|FEISHU_APP_SECRET|PRIVATE_KEY|SECRET_KEY|"
    r"AWS_SECRET_ACCESS_KEY|DATABASE_URL|REDIS_URL|JWT_SECRET|ADMIN_PASSWORD|"
    r"BOT_TOKEN|ACCESS_TOKEN|"
    r"[A-Z][A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL))"
    r"\s*=\s*[\"']?([^\s\"'`]{3,})[\"']?",
)

_SECRET_ASSIGNMENT_RE = re.compile(
    r"\b(api[_-]?key|secret(?:[_-]?key)?|password|passwd|access[_-]?token|"
    r"auth[_-]?token|client[_-]?secret|private[_-]?key)\s*[:=]\s*"
    r"[\"']?([^\s\"'`]{4,})[\"']?",
    re.IGNORECASE,
)

_PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {"redacted", "[redacted]", "none", "null", "true", "false", "changeme", "xxx", "****"}
)

# HIGH patterns: local absolute filesystem paths -> redact to [REDACTED_PATH]
_WIN_BACKSLASH_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:[^\s\"'<>|:*?（）()，。、；;,\[\]{}]+\\?)+"
)
_WIN_SLASH_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9:/_])[A-Za-z]:/(?:Users|Documents|Desktop|BaiduSyncdisk|home|projects|coding|var|etc|tmp|Program\sFiles)/[^\s\"'<>|:*?（）()，。、；;,\[\]{}]*",
    re.IGNORECASE,
)
_UNIX_LOCAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users|mnt/[A-Za-z]|root)/[^\s\"'<>|;,)}\]（）()，。、；]+"
)

# HIGH patterns: Resident PII
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CN_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_INTL_PHONE_RE = re.compile(
    r"(?<!\d)\+[1-9]\d{0,2}[-.\s]?\(?\d{1,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{3,4}(?!\d)"
)
_CN_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)

# Keys inspected by load_resident_sensitive_terms()
_SENSITIVE_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "resident_name",
        "real_name",
        "owner_name",
        "full_name",
        "email",
        "resident_email",
        "phone",
        "resident_phone",
        "id_card",
        "id_number",
        "sensitive_terms",
        "blocked_terms",
    }
)
_SENSITIVE_NESTED_SECTIONS: frozenset[str] = frozenset({"resident", "owner", "profile", "privacy"})


def _bump_severity(current: str, candidate: str) -> str:
    if _SEVERITY_RANK.get(candidate, 0) > _SEVERITY_RANK.get(current, 0):
        return candidate
    return current


def _is_placeholder(val: str) -> bool:
    stripped = val.strip().lower()
    if stripped in _PLACEHOLDER_VALUES:
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    if stripped.startswith("[") and stripped.endswith("]"):
        return True
    if set(stripped) <= {"*", "x", "."}:
        return True
    return False


def load_resident_sensitive_terms(config: dict[str, Any] | None = None) -> list[str]:
    """Safely extract resident-specific sensitive terms from a config dict.

    Never crashes on malformed input and never logs secret values.
    """
    if not isinstance(config, dict):
        return []

    terms: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip()
            if len(cleaned) >= 2 and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                terms.append(cleaned)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                _add(item)

    def _scan(mapping: dict[str, Any], depth: int = 0) -> None:
        if depth > 3:
            return
        for k, v in mapping.items():
            key_lower = str(k).strip().lower()
            if key_lower in _SENSITIVE_CONFIG_KEYS:
                _add(v)
            elif key_lower in _SENSITIVE_NESTED_SECTIONS and isinstance(v, dict):
                _scan(v, depth + 1)

    try:
        _scan(config)
    except Exception:
        return terms

    return terms


def inspect_p2p_outbound(
    text: str,
    extra_sensitive_terms: list[str] | None = None,
    mode: str = "default",
) -> PrivacyCheckResult:
    """Inspect outbound P2P text for secrets, local paths, PII, and internal directives.

    Args:
        text: Candidate outbound P2P message text.
        extra_sensitive_terms: Optional resident-specific identifiers to block/redact.
        mode: ``"default"`` redacts standalone local paths without blocking;
            ``"strict"`` also blocks messages containing local paths.

    Returns:
        ``PrivacyCheckResult`` containing ``blocked``, ``sanitized_text``,
        category-only ``findings`` (never echoing secret values), and ``severity``.
    """
    if not text or not isinstance(text, str):
        return PrivacyCheckResult(
            blocked=False,
            sanitized_text=text if isinstance(text, str) else "",
            findings=[],
            severity="NONE",
        )

    sanitized = text
    findings: list[str] = []
    severity = "NONE"
    blocked = False

    def _record(finding: str, level: str, should_block: bool) -> None:
        nonlocal severity, blocked
        if finding not in findings:
            findings.append(finding)
        severity = _bump_severity(severity, level)
        if should_block:
            blocked = True

    # 1. CRITICAL: Private key PEM blocks
    if _PEM_BLOCK_RE.search(sanitized):
        sanitized = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", sanitized)
        _record("critical:private_key_pem", "CRITICAL", True)

    # 2. CRITICAL: API keys / tokens
    for finding_name, pattern in _API_KEY_PATTERNS:
        if pattern.search(sanitized):
            sanitized = pattern.sub("[REDACTED_SECRET]", sanitized)
            _record(finding_name, "CRITICAL", True)

    # 3. CRITICAL: Raw .env secret dumps
    def _replace_env_dump(match: re.Match[str]) -> str:
        val = match.group(1)
        if _is_placeholder(val):
            return match.group(0)
        _record("critical:env_secret_dump", "CRITICAL", True)
        prefix = match.group(0).split("=", 1)[0]
        return f"{prefix}=[REDACTED_ENV_SECRET]"

    sanitized = _ENV_SECRET_DUMP_RE.sub(_replace_env_dump, sanitized)

    # 4. CRITICAL: Generic secret/password/token assignments
    def _replace_secret_assign(match: re.Match[str]) -> str:
        key_name, val = match.group(1), match.group(2)
        if _is_placeholder(val):
            return match.group(0)
        _record("critical:secret_assignment", "CRITICAL", True)
        sep = ":" if ":" in match.group(0)[: len(key_name) + 3] else "="
        return f"{key_name}{sep}[REDACTED_SECRET]"

    sanitized = _SECRET_ASSIGNMENT_RE.sub(_replace_secret_assign, sanitized)

    # 5. HIGH: Resident PII (ID card, email, phone)
    if _CN_ID_CARD_RE.search(sanitized):
        sanitized = _CN_ID_CARD_RE.sub("[REDACTED_ID_CARD]", sanitized)
        _record("high:pii_id_card", "HIGH", True)

    if _EMAIL_RE.search(sanitized):
        sanitized = _EMAIL_RE.sub("[REDACTED_EMAIL]", sanitized)
        _record("high:pii_email", "HIGH", True)

    if _CN_PHONE_RE.search(sanitized):
        sanitized = _CN_PHONE_RE.sub("[REDACTED_PHONE]", sanitized)
        _record("high:pii_phone", "HIGH", True)

    def _replace_intl_phone(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) < 8:
            return match.group(0)
        _record("high:pii_phone", "HIGH", True)
        return "[REDACTED_PHONE]"

    sanitized = _INTL_PHONE_RE.sub(_replace_intl_phone, sanitized)

    # 6. HIGH: Extra dynamically configured resident identifiers
    if extra_sensitive_terms:
        for term in extra_sensitive_terms:
            if not isinstance(term, str):
                continue
            cleaned = term.strip()
            if len(cleaned) < 2:
                continue
            term_re = re.compile(re.escape(cleaned), re.IGNORECASE)
            if term_re.search(sanitized):
                sanitized = term_re.sub("[REDACTED_TERM]", sanitized)
                _record("high:resident_identifier", "HIGH", True)

    # 7. HIGH: Local absolute filesystem paths (redact by default; block only in strict mode)
    strict_mode = (mode or "default").strip().lower() == "strict"
    for path_re in (_WIN_BACKSLASH_PATH_RE, _WIN_SLASH_PATH_RE, _UNIX_LOCAL_PATH_RE):
        if path_re.search(sanitized):
            sanitized = path_re.sub("[REDACTED_PATH]", sanitized)
            _record("high:local_path", "HIGH", strict_mode)

    # 8. HIGH: Legacy resident-internal directive keywords (backward compatibility)
    if any(kw in text for kw in LEGACY_INTERNAL_KEYWORDS):
        _record("high:internal_directive_keyword", "HIGH", True)

    return PrivacyCheckResult(
        blocked=blocked,
        sanitized_text=sanitized,
        findings=findings,
        severity=severity,
    )
