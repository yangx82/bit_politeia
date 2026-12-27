"""Memory system for persistent agent memory (Long-term & Daily Notes)."""

import difflib
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc

logger = logging.getLogger(__name__)

_SECTION_SPLIT_RE = re.compile(r"^## (?!#)", re.MULTILINE)
_HEADING_TAG_RE = re.compile(r"^\[([^\[\]]+)\]\s*")
_WORD_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)


def _normalize_topic_key(raw: str) -> str:
    """Normalize a topic key into a lowercase ASCII/CJK slug (max 48 chars)."""
    if not raw:
        return ""
    slug = raw.strip().lower()
    slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_", slug, flags=re.UNICODE)
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug[:48].rstrip("_")


def _extract_heading_tags(heading_line: str) -> tuple[bool, str, str]:
    """Parse optional leading [pinned] and [topic_key] tags from a ## heading."""
    rest = heading_line.strip()
    if rest.startswith("## "):
        rest = rest[3:].strip()
    pinned = False
    explicit_key = ""
    for _ in range(2):
        match = _HEADING_TAG_RE.match(rest)
        if not match:
            break
        tag = match.group(1).strip()
        if tag.lower() == "pinned" and not pinned:
            pinned = True
        elif not explicit_key:
            explicit_key = _normalize_topic_key(tag)
        else:
            break
        rest = rest[match.end():].strip()
    title = rest or explicit_key or "Untitled"
    return pinned, explicit_key, title


def _strip_separator_lines(text: str) -> str:
    """Strip leading/trailing standalone markdown horizontal-rule lines."""
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].strip() == "---"):
        lines.pop(0)
    while lines and (not lines[-1].strip() or lines[-1].strip() == "---"):
        lines.pop()
    return "\n".join(lines).strip()


def _format_section_raw(section: dict[str, Any]) -> str:
    """Format a single section dict into canonical Markdown."""
    tags = ""
    if section.get("pinned"):
        tags += "[pinned]"
    if section.get("topic_key"):
        tags += f"[{section['topic_key']}]"
    heading = f"## {tags} {section['title']}".rstrip() if tags else f"## {section['title']}"
    body = (section.get("body") or "").strip()
    return f"{heading}\n\n{body}" if body else heading


def _parse_memory_sections(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Split MEMORY.md into (preamble, sections) where each section starts with '## '."""
    if not raw_text:
        return "", []
    text = raw_text.replace("\r\n", "\n")
    matches = list(_SECTION_SPLIT_RE.finditer(text))
    if not matches:
        return _strip_separator_lines(text), []

    preamble = _strip_separator_lines(text[:matches[0].start()])
    sections: list[dict[str, Any]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        chunk = _strip_separator_lines(text[start:end])
        lines = chunk.splitlines()
        heading_line = lines[0] if lines else "## Untitled"
        body = _strip_separator_lines("\n".join(lines[1:])) if len(lines) > 1 else ""
        pinned, explicit_key, title = _extract_heading_tags(heading_line)
        topic_key = explicit_key or _normalize_topic_key(title) or "general"
        section: dict[str, Any] = {
            "topic_key": topic_key,
            "pinned": pinned,
            "title": title,
            "body": body,
            "raw": chunk,
        }
        sections.append(section)
    return preamble, sections


def _render_memory_sections(preamble: str, sections: list[dict[str, Any]]) -> str:
    """Deterministically render preamble and sections back to Markdown."""
    blocks: list[str] = []
    clean_preamble = _strip_separator_lines(preamble)
    if clean_preamble:
        blocks.append(clean_preamble)
    for sec in sections:
        blocks.append(_format_section_raw(sec))
    return ("\n\n---\n\n".join(blocks) + "\n") if blocks else ""


def _norm_text(text: str) -> str:
    """Collapse whitespace and lowercase text for comparison."""
    return " ".join((text or "").lower().split())


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _title_tokens(title: str) -> set[str]:
    norm = _norm_text(title)
    if not norm:
        return set()
    tokens = set(_WORD_TOKEN_RE.findall(norm))
    compact = re.sub(r"\s+", "", norm)
    if len(compact) >= 2:
        tokens.update(compact[i:i + 2] for i in range(len(compact) - 1))
    else:
        tokens.add(compact)
    return tokens


def _char_ngrams(text: str, n: int = 3) -> set[str]:
    if not text:
        return set()
    if len(text) < n:
        return {text}
    return {text[i:i + n] for i in range(len(text) - n + 1)}


def _section_similarity(
    a_title: str, a_body: str, b_title: str, b_body: str
) -> tuple[float, float]:
    """Compute (title_similarity, body_similarity) supporting Chinese + English."""
    title_sim = _jaccard(_title_tokens(a_title), _title_tokens(b_title))
    norm_a = _norm_text(a_body)[:1500]
    norm_b = _norm_text(b_body)[:1500]
    if not norm_a or not norm_b:
        return title_sim, 0.0
    seq_ratio = difflib.SequenceMatcher(None, norm_a, norm_b).ratio()
    trigram_sim = _jaccard(_char_ngrams(norm_a, 3), _char_ngrams(norm_b, 3))
    return title_sim, max(seq_ratio, trigram_sim)


def ensure_dir(path: Path) -> Path:
    """Ensure directory exists."""
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
    return path


def today_date() -> str:
    """Get today's date string."""
    return datetime.now(UTC).strftime("%Y-%m-%d")


class MemoryStore:
    """
    Memory system for the agent.

    Supports daily notes (memory/YYYY-MM-DD.md) and long-term memory (MEMORY.md).
    Also supports compressed summaries (memory/daily_notes_summary.md).
    """

    def __init__(self, workspace_root: str = None):
        import threading
        self._lock = threading.RLock()

        # Default to backend/memory if not specified
        if not workspace_root:
            # Assuming this file is in backend/app/services/
            # We want backend/memory/
            current_file = Path(__file__)
            self.workspace = current_file.parent.parent.parent  # backend/
        else:
            self.workspace = Path(workspace_root)

        self.memory_dir = ensure_dir(self.workspace / "memory")
        self.memory_file = self.memory_dir / "MEMORY.md"
        self.user_file = self.memory_dir / "USER.md"
        self.summary_file = self.memory_dir / "daily_notes_summary.md"
        self.history_summary_file = self.memory_dir / "history_summary.md"
        self.archive_dir = ensure_dir(self.memory_dir / "archive")

        self._cached_memory_context: str | None = None
        self._dirty_flag: bool = True

        logger.info(f"MemoryStore initialized at {self.memory_dir}")

    def invalidate_cache(self) -> None:
        """Invalidate the in-memory compiled snapshot cache for prefix-caching."""
        self._dirty_flag = True
        self._cached_memory_context = None

    def _get_today_date(self) -> str:
        """Get today's date string."""
        return today_date()

    def get_today_file(self) -> Path:
        """Get path to today's memory file."""
        return self.memory_dir / f"{today_date()}.md"

    def read_today(self) -> str:
        """Read today's memory notes."""
        with self._lock:
            today_file = self.get_today_file()
            if today_file.exists():
                return today_file.read_text(encoding="utf-8")
            return ""

    def append_today(self, content: str, max_entry_chars: int = 1200) -> bool:
        """Append content to today's memory notes with truncation and dedup.

        Returns True if appended, False if empty or duplicate.
        """
        entry = (content or "").strip()
        if not entry:
            return False
        if len(entry) > max_entry_chars:
            entry = entry[:max_entry_chars].rstrip() + "\n... [truncated]"

        norm_entry = " ".join(entry.split())
        probe = norm_entry[:200] if len(norm_entry) > 200 else norm_entry

        with self._lock:
            today_file = self.get_today_file()

            if today_file.exists():
                existing = today_file.read_text(encoding="utf-8")
                norm_existing = " ".join(existing.split())
                if norm_entry in norm_existing or (len(probe) >= 60 and probe in norm_existing):
                    logger.info("MemoryStore: Skipped duplicate daily note append.")
                    return False
                new_content = existing.rstrip() + "\n" + entry + "\n"
            else:
                header = f"# {today_date()}\n\n"
                new_content = header + entry + "\n"

            today_file.write_text(new_content, encoding="utf-8")
            self.invalidate_cache()
            return True

    def read_long_term(self) -> str:
        """Read long-term memory (MEMORY.md)."""
        with self._lock:
            if self.memory_file.exists():
                return self.memory_file.read_text(encoding="utf-8")
            return ""

    def write_long_term(self, content: str) -> None:
        """Write to long-term memory (MEMORY.md)."""
        with self._lock:
            self.memory_file.write_text(content, encoding="utf-8")
            self.invalidate_cache()

    def _evict_sections(
        self,
        preamble: str,
        sections: list[dict[str, Any]],
        max_sections: int,
        max_chars: int,
        protected_idx: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Evict oldest non-pinned sections until within caps (never evicts pinned)."""
        evicted: list[dict[str, Any]] = []
        while True:
            non_pinned = [i for i, s in enumerate(sections) if not s.get("pinned")]
            rendered = _render_memory_sections(preamble, sections)
            if len(non_pinned) <= max_sections and len(rendered) <= max_chars:
                break
            candidates = [i for i in non_pinned if i != protected_idx]
            if not candidates:
                break
            evict_i = candidates[0]
            removed = sections.pop(evict_i)
            removed["raw"] = _format_section_raw(removed)
            evicted.append(removed)
            if protected_idx is not None and evict_i < protected_idx:
                protected_idx -= 1
        return sections, evicted

    def _archive_and_index_evicted(self, evicted_sections: list[dict[str, Any]]) -> None:
        """Archive evicted MEMORY.md sections and best-effort index them into KB."""
        if not evicted_sections:
            return
        ensure_dir(self.archive_dir)
        month_str = datetime.now(UTC).strftime("%Y-%m")
        archive_file = self.archive_dir / f"memory_evicted_{month_str}.md"
        stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        body = "\n\n---\n\n".join(s["raw"] for s in evicted_sections)
        block = f"<!-- Evicted at {stamp} ({len(evicted_sections)} sections) -->\n\n{body}\n"
        if archive_file.exists():
            existing = archive_file.read_text(encoding="utf-8").rstrip()
            archive_file.write_text(f"{existing}\n\n---\n\n{block}", encoding="utf-8")
        else:
            header = f"# Evicted MEMORY.md Sections ({month_str})\n\n"
            archive_file.write_text(header + block, encoding="utf-8")
        try:
            from .knowledge_base import knowledge_base
            knowledge_base.ingest_insights([s["raw"][:2000] for s in evicted_sections])
        except Exception as e:
            logger.debug(f"MemoryStore: KB index of evicted sections skipped: {e}")

    def upsert_long_term(
        self,
        content: str,
        topic_key: str | None = None,
        pinned: bool = False,
        max_sections: int = 25,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        """Insert, update, or skip a topic-keyed section in MEMORY.md with hard caps."""
        raw = (content or "").strip()
        if not raw:
            return {"status": "empty", "topic_key": None, "evicted": 0}

        norm_explicit_arg = _normalize_topic_key(topic_key) if topic_key else ""
        text_norm = raw.replace("\r\n", "\n")
        if text_norm.startswith("## ") and not text_norm.startswith("### "):
            lines = text_norm.splitlines()
            parsed_pinned, parsed_key, in_title = _extract_heading_tags(lines[0])
            in_body = _strip_separator_lines("\n".join(lines[1:])) if len(lines) > 1 else ""
            has_explicit_key = bool(norm_explicit_arg or parsed_key)
            in_key = norm_explicit_arg or parsed_key or _normalize_topic_key(in_title) or "general"
            in_pinned = bool(pinned or parsed_pinned)
        else:
            non_empty_lines = [ln.strip() for ln in text_norm.splitlines() if ln.strip()]
            first_line = non_empty_lines[0].lstrip("#").strip() if non_empty_lines else ""
            in_title = first_line[:60].strip() if first_line else (norm_explicit_arg or "Untitled")
            in_body = _strip_separator_lines(text_norm)
            has_explicit_key = bool(norm_explicit_arg)
            in_key = norm_explicit_arg or _normalize_topic_key(in_title) or "general"
            in_pinned = bool(pinned)

        incoming: dict[str, Any] = {
            "topic_key": in_key,
            "pinned": in_pinned,
            "title": in_title,
            "body": in_body,
            "raw": "",
        }
        incoming["raw"] = _format_section_raw(incoming)
        in_norm_body = _norm_text(in_body)
        in_norm_title = _norm_text(in_title)

        evicted_sections: list[dict[str, Any]] = []
        result_status = "added"
        result_key = in_key

        with self._lock:
            existing_text = self.memory_file.read_text(encoding="utf-8") if self.memory_file.exists() else ""
            preamble, sections = _parse_memory_sections(existing_text)

            # 1. Exact/normalized duplicate check against all existing sections
            for ex in sections:
                ex_norm_body = _norm_text(ex["body"])
                if not in_norm_body or ex_norm_body != in_norm_body:
                    continue
                if in_pinned and not ex["pinned"]:
                    continue
                t_sim, _ = _section_similarity(in_title, in_body, ex["title"], ex["body"])
                if (
                    ex["topic_key"] == in_key
                    or _norm_text(ex["title"]) == in_norm_title
                    or t_sim >= 0.85
                ):
                    logger.info(f"MemoryStore: Skipped duplicate MEMORY.md section '{ex['topic_key']}'.")
                    return {"status": "skipped_duplicate", "topic_key": ex["topic_key"], "evicted": 0}

            # 2. Match target section for in-place update
            match_idx: int | None = None
            if has_explicit_key:
                for i, ex in enumerate(sections):
                    if ex["topic_key"] == in_key:
                        match_idx = i
                        break
            else:
                best_score = 0.0
                for i, ex in enumerate(sections):
                    if ex["pinned"]:
                        continue
                    t_sim, b_sim = _section_similarity(in_title, in_body, ex["title"], ex["body"])
                    if t_sim >= 0.60 or b_sim >= 0.72:
                        score = max(t_sim, b_sim)
                        if score > best_score:
                            best_score = score
                            match_idx = i

            if match_idx is not None:
                ex = sections[match_idx]
                updated_pinned = bool(ex["pinned"] or in_pinned)
                kept_key = ex["topic_key"]
                updated = {
                    "topic_key": kept_key,
                    "pinned": updated_pinned,
                    "title": in_title,
                    "body": in_body,
                    "raw": "",
                }
                updated["raw"] = _format_section_raw(updated)
                sections[match_idx] = updated
                protected_idx = match_idx
                result_status = "updated"
                result_key = kept_key
            else:
                sections.append(incoming)
                protected_idx = len(sections) - 1
                result_status = "added"
                result_key = in_key

            # 3. Hard-cap eviction (oldest non-pinned first; never evict pinned or protected)
            sections, evicted_sections = self._evict_sections(
                preamble, sections, max_sections=max_sections, max_chars=max_chars, protected_idx=protected_idx
            )
            self.memory_file.write_text(_render_memory_sections(preamble, sections), encoding="utf-8")
            self.invalidate_cache()

        self._archive_and_index_evicted(evicted_sections)
        return {"status": result_status, "topic_key": result_key, "evicted": len(evicted_sections)}

    def compact_long_term_rules(
        self, max_sections: int = 25, max_chars: int = 12000
    ) -> dict[str, int]:
        """Deduplicate non-pinned sections (keeping newer) and enforce hard caps."""
        deduped = 0
        evicted_sections: list[dict[str, Any]] = []
        remaining = 0

        with self._lock:
            if not self.memory_file.exists():
                return {"deduped": 0, "evicted": 0, "remaining": 0}

            existing_text = self.memory_file.read_text(encoding="utf-8")
            preamble, sections = _parse_memory_sections(existing_text)

            kept_rev: list[dict[str, Any]] = []
            for s in reversed(sections):
                if s["pinned"]:
                    kept_rev.append(s)
                    continue
                is_dup = False
                s_norm_body = _norm_text(s["body"])
                for k in kept_rev:
                    k_norm_body = _norm_text(k["body"])
                    if s_norm_body and s_norm_body == k_norm_body:
                        is_dup = True
                        break
                    if k["pinned"]:
                        continue
                    if s["topic_key"] == k["topic_key"]:
                        is_dup = True
                        break
                    t_sim, b_sim = _section_similarity(s["title"], s["body"], k["title"], k["body"])
                    if t_sim >= 0.60 or b_sim >= 0.72:
                        is_dup = True
                        break
                if is_dup:
                    deduped += 1
                else:
                    kept_rev.append(s)

            deduped_sections = list(reversed(kept_rev))
            final_sections, evicted_sections = self._evict_sections(
                preamble, deduped_sections, max_sections=max_sections, max_chars=max_chars, protected_idx=None
            )
            remaining = len(final_sections)
            if deduped > 0 or evicted_sections:
                self.memory_file.write_text(
                    _render_memory_sections(preamble, final_sections), encoding="utf-8"
                )
                self.invalidate_cache()

        self._archive_and_index_evicted(evicted_sections)
        return {"deduped": deduped, "evicted": len(evicted_sections), "remaining": remaining}

    def append_long_term(self, content: str, topic_key: str | None = None) -> bool:
        """Upsert a section into MEMORY.md; returns True if added or updated."""
        res = self.upsert_long_term(content, topic_key=topic_key)
        return res["status"] in ("added", "updated")

    def read_user_profile(self) -> str:
        """Read resident user profile (USER.md)."""
        with self._lock:
            if self.user_file.exists():
                return self.user_file.read_text(encoding="utf-8")
            return ""

    def write_user_profile(self, content: str) -> None:
        """Write resident user profile (USER.md)."""
        with self._lock:
            self.user_file.write_text(content, encoding="utf-8")
            self.invalidate_cache()

    def append_user_profile(self, content: str) -> None:
        """Append to resident user profile (USER.md)."""
        with self._lock:
            existing = self.read_user_profile()
            if existing:
                new_content = existing.strip() + "\n\n" + content.strip()
            else:
                new_content = "# Resident User Profile & Directives\n\n" + content.strip()
            self.user_file.write_text(new_content, encoding="utf-8")
            self.invalidate_cache()

    def get_recent_memories(self, days: int = 7) -> str:
        """Get memories from the last N days."""
        from datetime import timedelta

        memories = []
        today = datetime.now(UTC).date()

        for i in range(days):
            date = today - timedelta(days=i)
            date_str = date.strftime("%Y-%m-%d")
            file_path = self.memory_dir / f"{date_str}.md"

            if file_path.exists():
                content = file_path.read_text(encoding="utf-8")
                memories.append(f"## {date_str}\n{content}")

        return "\n\n".join(memories)

    def get_memory_context(self, max_total_chars: int = 20000) -> str:
        """Get formatted memory context with independent per-section budgets.

        Priority: USER.md (up to 4,000) > Today's Notes tail (up to 6,000) >
        MEMORY.md head core principles + recent tail (remaining budget).
        """
        if max_total_chars == 20000 and not self._dirty_flag and self._cached_memory_context is not None:
            return self._cached_memory_context

        parts = []
        used = 0

        # 1. Resident User Profile (highest priority, never starved by MEMORY.md)
        user_profile = self.read_user_profile().strip()
        if user_profile:
            user_budget = min(4000, max_total_chars)
            if len(user_profile) > user_budget:
                head_len = user_budget // 2
                tail_len = max(0, user_budget - head_len - 40)
                user_profile = (
                    user_profile[:head_len]
                    + "\n...[USER.md middle omitted]...\n"
                    + user_profile[-tail_len:]
                )
            block = "## Resident User Profile & Directives (USER.md)\n" + user_profile
            parts.append(block)
            used += len(block)

        # 2. Today's notes (preserve latest tail so recent verified findings survive)
        today = self.read_today().strip()
        if today:
            today_budget = min(6000, max(0, max_total_chars - used - 2000))
            if today_budget > 0:
                if len(today) > today_budget:
                    marker = "...[earlier today's notes omitted]...\n"
                    keep = max(0, today_budget - len(marker))
                    today = marker + today[-keep:] if keep > 0 else marker
                block = "## Today's Notes\n" + today
                parts.append(block)
                used += len(block)

        # 3. Long-term Agent Memory (preserve head core principles + recent tail)
        long_term = self.read_long_term().strip()
        if long_term:
            remaining = max(0, max_total_chars - used - 80)
            mem_budget = remaining if remaining > 0 else min(len(long_term), 10000)
            if len(long_term) > mem_budget and mem_budget > 200:
                marker = "\n...\n[Middle historical memory omitted to preserve recent entries]\n...\n"
                avail = mem_budget - len(marker)
                head_len = min(2500, avail // 3)
                tail_len = max(0, avail - head_len)
                long_term = long_term[:head_len].rstrip() + marker + long_term[-tail_len:].lstrip()
            elif len(long_term) > mem_budget:
                long_term = long_term[-mem_budget:]
            parts.append("## Long-term Agent Memory (MEMORY.md)\n" + long_term)

        compiled = "\n\n".join(parts) if parts else ""
        if max_total_chars == 20000:
            self._cached_memory_context = compiled
            self._dirty_flag = False
        return compiled

    def read_summary(self) -> str:
        """Read the compressed summary of old daily notes."""
        if self.summary_file.exists():
            return self.summary_file.read_text(encoding="utf-8")
        return ""

    def write_summary(self, content: str) -> None:
        """Write/update the compressed summary."""
        self.summary_file.write_text(content, encoding="utf-8")
        logger.info(f"Updated daily notes summary: {len(content)} chars")

    def append_summary(self, content: str) -> None:
        """Append to existing summary with date marker."""
        existing = self.read_summary()
        date_marker = f"\n\n---\n### 压缩日期: {today_date()}\n\n"

        if existing:
            # Check if we already have content from today
            if f"压缩日期: {today_date()}" in existing:
                # Append to today's section
                self.summary_file.write_text(existing + "\n" + content, encoding="utf-8")
            else:
                # Add new dated section
                self.summary_file.write_text(existing + date_marker + content, encoding="utf-8")
        else:
            # Create new summary with header
            header = "# Daily Notes 历史摘要\n\n此文件包含已压缩的历史 Daily Notes 摘要。\n原始文件已归档至 `archive/` 目录。\n\n"
            self.summary_file.write_text(header + content, encoding="utf-8")

        logger.info(f"Appended to daily notes summary: +{len(content)} chars")

    def get_old_daily_notes(self, before_days: int = 3) -> list[tuple[str, str, Path]]:
        """
        Get daily notes older than specified days.

        Returns:
            List of tuples: (date_str, content, file_path)
        """
        old_notes = []
        today = datetime.now(UTC).date()
        cutoff_date = today - timedelta(days=before_days)

        # Get all .md files that look like dates
        for file_path in sorted(self.memory_dir.glob("*.md")):
            # Skip MEMORY.md and summary files
            if file_path.name in ["MEMORY.md", "daily_notes_summary.md"]:
                continue

            # Try to parse as date
            try:
                date_str = file_path.stem  # YYYY-MM-DD
                file_date = datetime.strptime(date_str, "%Y-%m-%d").date()

                if file_date < cutoff_date:
                    content = file_path.read_text(encoding="utf-8")
                    old_notes.append((date_str, content, file_path))
            except ValueError:
                # Not a date file, skip
                continue

        return old_notes

    def archive_daily_note(self, file_path: Path) -> None:
        """Move a daily note to the archive directory."""
        ensure_dir(self.archive_dir)
        archive_path = self.archive_dir / file_path.name
        file_path.replace(archive_path)
        logger.info(f"Archived daily note: {file_path.name} -> archive/")

    # ============================================================
    # Compressed History Summary
    # ============================================================

    def read_history_summary(self) -> str:
        """Read the compressed summary of archived conversation history."""
        if self.history_summary_file.exists():
            return self.history_summary_file.read_text(encoding="utf-8")
        return ""

    def write_history_summary(self, content: str) -> None:
        """Overwrite the compressed history summary."""
        self.history_summary_file.write_text(content, encoding="utf-8")
        logger.info(f"Updated history summary: {len(content)} chars")

    def append_history_summary(self, content: str) -> None:
        """Append a new compression section to the history summary."""
        existing = self.read_history_summary()
        date_marker = f"\n\n---\n### 压缩批次: {today_date()}\n\n"

        if existing:
            self.history_summary_file.write_text(
                existing + date_marker + content, encoding="utf-8"
            )
        else:
            header = (
                "# 对话历史压缩摘要\n\n"
                "此文件包含已压缩的历史对话摘要。\n"
                "原始记录保留在 JSONL 文件中，此摘要用于启动时快速加载历史上下文。\n\n"
            )
            self.history_summary_file.write_text(
                header + date_marker + content, encoding="utf-8"
            )

        logger.info(f"Appended to history summary: +{len(content)} chars")


# Global instance
memory_store = MemoryStore()
