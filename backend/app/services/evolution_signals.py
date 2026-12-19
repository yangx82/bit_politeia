"""
Real-Signal Collector for Bit Politeia Autonomous Evolution Engine v2.

Replaces idle hardcoded-paper polling with zero-token local evidence scanning:
1. Resident explicit evolution requests (highest priority).
2. Recurring backend/app/ Tracebacks & ERROR/CRITICAL entries in backend/data/logs/.
3. Undistilled recurring patterns in .learnings/ and backend/skills/auto_learned/.

If no actionable signal exists, `collect_top_signal()` returns None so the
evolution watcher stays completely silent (0 LLM tokens consumed).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc
logger = logging.getLogger(__name__)


TRANSIENT_NOISE_PATTERNS: tuple[str, ...] = (
    "429",
    "too many requests",
    "rate limit",
    "rate_limit",
    "insufficient_quota",
    "quota exceeded",
    "connection reset",
    "connection aborted",
    "connection timed out",
    "read timed out",
    "network unreachable",
    "temporary failure in name resolution",
    "ssl: wrong_version_number",
    "并发配额超限",
    "速率限制",
)


@dataclass
class EvolutionSignal:
    signal_id: str
    source: str  # "resident_request" | "error_log" | "learning_distill" | "github_radar"
    proposal_kind: str  # "code_patch" | "capability_skill" | "capability_tool"
    severity: str  # "high" | "medium" | "low"
    title: str
    summary: str
    target_files: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    fingerprint: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvolutionSignal":
        return cls(
            signal_id=str(data.get("signal_id") or f"SIG-{uuid.uuid4().hex[:8].upper()}"),
            source=str(data.get("source", "error_log")),
            proposal_kind=str(data.get("proposal_kind", "code_patch")),
            severity=str(data.get("severity", "medium")),
            title=str(data.get("title", "")),
            summary=str(data.get("summary", "")),
            target_files=list(data.get("target_files") or []),
            evidence=dict(data.get("evidence") or {}),
            fingerprint=str(data.get("fingerprint") or ""),
            created_at=str(data.get("created_at") or datetime.now(UTC).isoformat()),
        )


def _normalize_msg(text: str) -> str:
    """Normalizes volatile numbers, hex IDs, UUIDs, and timestamps for clustering."""
    s = (text or "").strip().lower()
    s = re.sub(r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?", "<ts>", s)
    s = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>", s)
    s = re.sub(r"\b[0-9a-f]{12,64}\b", "<hex>", s)
    s = re.sub(r"\b\d+\b", "<n>", s)
    s = re.sub(r"\s+", " ", s)
    return s[:160]


def _make_fingerprint(*parts: str) -> str:
    raw = "|".join(str(p).strip().lower() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _is_transient_noise(text: str) -> bool:
    low = (text or "").lower()
    return any(p in low for p in TRANSIENT_NOISE_PATTERNS)


class EvolutionSignalCollector:
    """Zero-token local scanner producing grounded, deduplicated EvolutionSignals."""

    def __init__(self, data_dir: str | None = None, repo_root: str | None = None):
        backend_dir = Path(__file__).resolve().parent.parent.parent
        self.repo_root = Path(repo_root) if repo_root else backend_dir.parent
        self.data_dir = Path(data_dir) if data_dir else (backend_dir / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "evolution_signal_state.json"
        self.requests_path = self.data_dir / "evolution_requests.json"

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        data.setdefault("processed_fingerprints", {})
                        return data
            except Exception as e:
                logger.debug(f"[EvolutionSignals] Failed to load state: {e}")
        return {"processed_fingerprints": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"[EvolutionSignals] Failed to save state: {e}")

    def _load_requests(self) -> list[dict[str, Any]]:
        if self.requests_path.exists():
            try:
                with open(self.requests_path, encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
            except Exception as e:
                logger.debug(f"[EvolutionSignals] Failed to load requests: {e}")
        return []

    def _save_requests(self, requests: list[dict[str, Any]]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.requests_path, "w", encoding="utf-8") as f:
                json.dump(requests, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"[EvolutionSignals] Failed to save requests: {e}")

    def enqueue_resident_request(
        self,
        title: str,
        description: str,
        proposal_kind: str = "code_patch",
        target_files: list[str] | None = None,
    ) -> EvolutionSignal:
        """Persists an explicit human Resident evolution task request (highest priority)."""
        clean_kind = proposal_kind if proposal_kind in ("code_patch", "capability_skill", "capability_tool") else "code_patch"
        targets = list(target_files or [])
        fp = _make_fingerprint("resident_request", title, description, ",".join(targets))
        sig = EvolutionSignal(
            signal_id=f"REQ-{uuid.uuid4().hex[:8].upper()}",
            source="resident_request",
            proposal_kind=clean_kind,
            severity="high",
            title=title.strip(),
            summary=description.strip(),
            target_files=targets,
            evidence={"requested_by": "resident", "raw_description": description.strip()},
            fingerprint=fp,
        )
        reqs = self._load_requests()
        reqs.append({**sig.to_dict(), "status": "pending"})
        self._save_requests(reqs)
        logger.info(f"[EvolutionSignals] Enqueued resident evolution request {sig.signal_id}: {sig.title}")
        return sig

    def list_pending_requests(self) -> list[EvolutionSignal]:
        reqs = self._load_requests()
        return [
            EvolutionSignal.from_dict(r)
            for r in reqs
            if r.get("status", "pending") == "pending"
        ]

    def mark_signal_processed(
        self,
        fingerprint: str,
        aip_id: str | None = None,
        status: str = "proposed",
    ) -> None:
        if not fingerprint:
            return
        state = self._load_state()
        state["processed_fingerprints"][fingerprint] = {
            "aip_id": aip_id,
            "status": status,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        self._save_state(state)

        # Also update matching resident request if any
        reqs = self._load_requests()
        changed = False
        for r in reqs:
            if r.get("fingerprint") == fingerprint and r.get("status", "pending") == "pending":
                r["status"] = status
                r["aip_id"] = aip_id
                r["processed_at"] = datetime.now(UTC).isoformat()
                changed = True
        if changed:
            self._save_requests(reqs)

    def _get_processed_fps(self, extra_exclude: set[str] | None = None) -> set[str]:
        state = self._load_state()
        fps = set(state.get("processed_fingerprints", {}).keys())
        if extra_exclude:
            fps.update(extra_exclude)
        return fps

    def _extract_app_rel_path(self, raw_path: str) -> str | None:
        norm = (raw_path or "").replace("\\", "/")
        idx = norm.find("backend/app/")
        if idx >= 0:
            candidate = norm[idx:]
            if (self.repo_root / candidate).exists():
                return candidate
        idx2 = norm.find("app/")
        if idx2 >= 0:
            candidate = "backend/" + norm[idx2:]
            if (self.repo_root / candidate).exists():
                return candidate
        return None

    def scan_error_logs(
        self,
        max_bytes: int = 200_000,
        min_occurrences: int = 2,
        exclude_fingerprints: set[str] | None = None,
    ) -> list[EvolutionSignal]:
        """
        Scans `<data_dir>/logs/*.log` for recurring Tracebacks referencing real
        `backend/app/` source files and recurring ERROR/CRITICAL log entries.
        Filters out transient external noise (429, network timeouts, quotas).
        """
        logs_dir = self.data_dir / "logs"
        if not logs_dir.exists():
            return []

        processed = self._get_processed_fps(exclude_fingerprints)
        clusters: dict[tuple[str, str, str], dict[str, Any]] = {}

        frame_re = re.compile(r'File\s+"([^"]+\.py)",\s+line\s+(\d+)')
        exc_re = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Warning|Exit|Interrupt)):\s*(.+)$")
        err_line_re = re.compile(r"\b(ERROR|CRITICAL)\b[\s:|\-\]]+(.+)")

        log_files = sorted(
            [p for p in logs_dir.glob("*.log") if p.is_file() and "冲突文件" not in p.name],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:8]

        for log_path in log_files:
            try:
                file_size = log_path.stat().st_size
                with open(log_path, "rb") as f:
                    if file_size > max_bytes:
                        f.seek(file_size - max_bytes)
                    text = f.read().decode("utf-8", errors="replace")
            except Exception as e:
                logger.debug(f"[EvolutionSignals] Failed reading {log_path}: {e}")
                continue

            lines = text.splitlines()
            i = 0
            while i < len(lines):
                line = lines[i]
                if "Traceback (most recent call last):" in line:
                    tb_lines = [line]
                    app_frames: list[tuple[str, int]] = []
                    exc_type = "Exception"
                    exc_msg = ""
                    j = i + 1
                    while j < len(lines) and j < i + 45:
                        cur = lines[j]
                        tb_lines.append(cur)
                        fm = frame_re.search(cur)
                        if fm:
                            rel = self._extract_app_rel_path(fm.group(1))
                            if rel:
                                app_frames.append((rel, int(fm.group(2))))
                        em = exc_re.match(cur.strip())
                        if em:
                            exc_type = em.group(1)
                            exc_msg = em.group(2).strip()
                            j += 1
                            break
                        j += 1
                    i = j

                    snippet = "\n".join(tb_lines[-8:])
                    if _is_transient_noise(exc_msg) or not app_frames:
                        continue

                    rel_file, line_no = app_frames[-1]
                    norm_sig = _normalize_msg(exc_msg)
                    key = (rel_file, exc_type, norm_sig)
                    entry = clusters.setdefault(
                        key,
                        {
                            "count": 0,
                            "critical": False,
                            "line_no": line_no,
                            "sample": snippet[:1200],
                            "log_file": log_path.name,
                            "exc_msg": exc_msg[:300],
                        },
                    )
                    entry["count"] += 1
                    continue

                m_err = err_line_re.search(line)
                if m_err:
                    level, msg_body = m_err.group(1), m_err.group(2).strip()
                    if not _is_transient_noise(msg_body):
                        # Only keep ERROR/CRITICAL lines referencing a real app file or python module
                        fm = frame_re.search(msg_body)
                        rel_file = self._extract_app_rel_path(fm.group(1)) if fm else None
                        if rel_file:
                            norm_sig = _normalize_msg(msg_body)
                            key = (rel_file, level, norm_sig)
                            entry = clusters.setdefault(
                                key,
                                {
                                    "count": 0,
                                    "critical": level == "CRITICAL",
                                    "line_no": int(fm.group(2)) if fm else 0,
                                    "sample": line[:600],
                                    "log_file": log_path.name,
                                    "exc_msg": msg_body[:300],
                                },
                            )
                            entry["count"] += 1
                            if level == "CRITICAL":
                                entry["critical"] = True
                i += 1

        signals: list[EvolutionSignal] = []
        for (rel_file, exc_type, norm_sig), info in clusters.items():
            if not info["critical"] and info["count"] < min_occurrences:
                continue
            fp = _make_fingerprint("error_log", rel_file, exc_type, norm_sig)
            if fp in processed:
                continue
            severity = "high" if info["critical"] or info["count"] >= 5 else "medium"
            signals.append(
                EvolutionSignal(
                    signal_id=f"ERR-{fp[:8].upper()}",
                    source="error_log",
                    proposal_kind="code_patch",
                    severity=severity,
                    title=f"Fix recurring {exc_type} in {Path(rel_file).name}",
                    summary=(
                        f"Detected {info['count']} occurrence(s) of {exc_type} at "
                        f"{rel_file}:{info['line_no']} ({info['exc_msg']})."
                    ),
                    target_files=[rel_file],
                    evidence={
                        "error_type": exc_type,
                        "line_no": info["line_no"],
                        "occurrences": info["count"],
                        "log_file": info["log_file"],
                        "sample_traceback": info["sample"],
                    },
                    fingerprint=fp,
                )
            )

        signals.sort(
            key=lambda s: (
                0 if s.severity == "high" else 1,
                -int(s.evidence.get("occurrences", 0)),
            )
        )
        return signals

    def scan_learning_backlog(
        self,
        min_cluster_size: int = 3,
        exclude_fingerprints: set[str] | None = None,
    ) -> list[EvolutionSignal]:
        """
        Scans `.learnings/` and `backend/skills/auto_learned/*.md` for recurring
        operational topics/failures ready to be distilled into a reusable Skill.
        """
        candidate_dirs = [
            self.repo_root / ".learnings",
            self.repo_root / "backend" / "skills" / "auto_learned",
        ]
        processed = self._get_processed_fps(exclude_fingerprints)

        topic_counts: Counter[str] = Counter()
        topic_samples: dict[str, list[str]] = defaultdict(list)

        stop_words = {
            "the", "and", "for", "with", "that", "this", "from", "when", "into",
            "have", "will", "error", "learned", "experience", "note", "notes",
            "summary", "task", "agent", "using", "used", "after", "before",
            "file", "code", "true", "false", "none", "auto", "skill", "lesson",
        }

        for d in candidate_dirs:
            if not d.exists():
                continue
            md_files = sorted(
                [p for p in d.glob("*.md") if p.is_file()],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:40]
            for md_path in md_files:
                try:
                    raw = md_path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                if _is_transient_noise(raw):
                    continue
                # Cluster by explicit `category:` / `topic:` / `pattern:` tag if present, else first H1/H2 heading
                tag_match = re.search(r"^(?:category|topic|pattern|tool):\s*(.+)$", raw, flags=re.MULTILINE | re.IGNORECASE)
                if tag_match:
                    topic = tag_match.group(1).strip().lower()[:48]
                else:
                    heading_match = re.search(r"^#+\s+(.+)$", raw, flags=re.MULTILINE)
                    if not heading_match:
                        continue
                    words = [
                        w for w in re.findall(r"[a-zA-Z_]{4,}|[\u4e00-\u9fff]{2,}", heading_match.group(1).lower())
                        if w not in stop_words
                    ]
                    if not words:
                        continue
                    topic = " ".join(words[:2])
                topic_counts[topic] += 1
                if len(topic_samples[topic]) < 3:
                    topic_samples[topic].append(f"{md_path.name}: {raw.strip()[:220]}")

        signals: list[EvolutionSignal] = []
        for topic, cnt in topic_counts.most_common(5):
            if cnt < min_cluster_size:
                continue
            fp = _make_fingerprint("learning_distill", topic)
            if fp in processed:
                continue
            signals.append(
                EvolutionSignal(
                    signal_id=f"LRN-{fp[:8].upper()}",
                    source="learning_distill",
                    proposal_kind="capability_skill",
                    severity="medium",
                    title=f"Distill reusable skill for '{topic}'",
                    summary=(
                        f"Found {cnt} recurring entries around '{topic}' in learning logs. "
                        f"Distill into a standardized SKILL.md workflow."
                    ),
                    target_files=[],
                    evidence={"topic": topic, "occurrences": cnt, "samples": topic_samples[topic]},
                    fingerprint=fp,
                )
            )
        return signals

    def collect_top_signal(self, exclude_fingerprints: set[str] | None = None) -> EvolutionSignal | None:
        """
        Collects the single highest-priority actionable signal across all local sources:
        1. Resident explicit request
        2. Recurring real runtime errors/tracebacks in logs
        3. Recurring undistilled experience patterns in .learnings / auto_learned
        Returns None when the system is healthy and quiet (zero LLM calls).
        """
        processed = self._get_processed_fps(exclude_fingerprints)

        # Priority 1: Resident requests
        for req in self.list_pending_requests():
            if req.fingerprint not in processed:
                return req

        # Priority 2: Recurring runtime errors in logs
        err_signals = self.scan_error_logs(exclude_fingerprints=processed)
        if err_signals:
            return err_signals[0]

        # Priority 3: Recurring undistilled learning patterns
        learn_signals = self.scan_learning_backlog(exclude_fingerprints=processed)
        if learn_signals:
            return learn_signals[0]

        return None


signal_collector = EvolutionSignalCollector()
