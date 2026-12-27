# -*- coding: utf-8 -*-
"""
Test Suite: Memory System v2 (3-Tier Policy, Topic-Keyed Upsert, Caps & Sleep Compaction)
=========================================================================================
100% offline and deterministic: uses tmp_path for all MemoryStore / archive I/O and mocks
knowledge_base.ingest_insights and LLM calls. Never mutates live backend/memory/.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.agent.capability_policy import (
    ExecutionOrigin,
    build_permission_policy_prompt,
    evaluate_tool_access,
    format_blocked_message,
    reset_current_origin,
    set_current_origin,
)
from app.agent.tools import append_daily_note, manage_memory, update_core_memory
import app.services.consolidation as consolidation_mod
import app.services.knowledge_base as kb_mod
import app.services.memory_store as ms_mod
from app.services.consolidation import ConsolidationService
from app.services.memory_store import MemoryStore, _parse_memory_sections
from app.services.resident_memory_service import ResidentMemory

UTC = timezone.utc


@pytest.fixture
def isolated_memory_env(tmp_path, monkeypatch):
    """Provide an isolated MemoryStore and mocked knowledge_base.ingest_insights."""
    store = MemoryStore(workspace_root=str(tmp_path))
    kb_spy = MagicMock()

    monkeypatch.setattr(ms_mod, "memory_store", store)
    monkeypatch.setattr(consolidation_mod, "memory_store", store)
    monkeypatch.setattr(kb_mod.knowledge_base, "ingest_insights", kb_spy)
    monkeypatch.setattr(consolidation_mod, "knowledge_base", SimpleNamespace(ingest_insights=kb_spy))

    return store, kb_spy


# ---------------------------------------------------------------------------
# 1. Permission Boundaries (Policy Matrix + Direct Defense-in-Depth + Prompt)
# ---------------------------------------------------------------------------


def test_memory_permission_policy_matrix():
    # P2P_PEER: append_daily_note + manage_memory(read) allowed; all MEMORY/USER writes blocked
    dec_daily = evaluate_tool_access(ExecutionOrigin.P2P_PEER, "append_daily_note", {"content": "note"})
    assert dec_daily.allowed is True
    assert dec_daily.reason == "allowed_safe_p2p_tool"

    for tgt in ("agent", "user"):
        dec_read = evaluate_tool_access(
            ExecutionOrigin.P2P_PEER, "manage_memory", {"target": tgt, "action": "read"}
        )
        assert dec_read.allowed is True
        assert dec_read.reason == "allowed_safe_p2p_tool"

        for act in ("append", "update", "upsert", "", None):
            dec_write = evaluate_tool_access(
                ExecutionOrigin.P2P_PEER, "manage_memory", {"target": tgt, "action": act, "content": "x"}
            )
            assert dec_write.allowed is False
            assert dec_write.reason == "blocked_p2p_memory_write"

    dec_core = evaluate_tool_access(ExecutionOrigin.P2P_PEER, "update_core_memory", {"content": "x"})
    assert dec_core.allowed is False
    assert dec_core.reason == "blocked_high_risk_tool:update_core_memory"

    # SYSTEM_INTERNAL: MEMORY.md & daily notes allowed; USER.md read-only
    assert evaluate_tool_access(ExecutionOrigin.SYSTEM_INTERNAL, "append_daily_note", {"content": "x"}).allowed is True
    assert evaluate_tool_access(ExecutionOrigin.SYSTEM_INTERNAL, "update_core_memory", {"content": "x"}).allowed is True
    for act in ("read", "append", "upsert", "update"):
        assert evaluate_tool_access(
            ExecutionOrigin.SYSTEM_INTERNAL, "manage_memory", {"target": "agent", "action": act}
        ).allowed is True

    assert evaluate_tool_access(
        ExecutionOrigin.SYSTEM_INTERNAL, "manage_memory", {"target": "user", "action": "read"}
    ).allowed is True
    for act in ("append", "update", "upsert", ""):
        dec_user = evaluate_tool_access(
            ExecutionOrigin.SYSTEM_INTERNAL, "manage_memory", {"target": "user", "action": act, "content": "x"}
        )
        assert dec_user.allowed is False
        assert dec_user.reason == "system_internal_user_profile_forbidden"

    # RESIDENT: all memory operations allowed
    assert evaluate_tool_access(ExecutionOrigin.RESIDENT, "append_daily_note", {"content": "x"}).allowed is True
    assert evaluate_tool_access(ExecutionOrigin.RESIDENT, "update_core_memory", {"content": "x"}).allowed is True
    for tgt in ("agent", "user"):
        for act in ("read", "append", "upsert", "update"):
            assert evaluate_tool_access(
                ExecutionOrigin.RESIDENT, "manage_memory", {"target": tgt, "action": act, "content": "x"}
            ).allowed is True


@pytest.mark.asyncio
async def test_memory_tools_defense_in_depth_by_origin(isolated_memory_env):
    store, _ = isolated_memory_env
    store.write_long_term("## [pinned][core] Core\n\nBaseline rule.\n")
    store.write_user_profile("Resident prefers concise answers.")

    # P2P_PEER direct tool calls
    tok = set_current_origin(ExecutionOrigin.P2P_PEER)
    try:
        res_daily = await append_daily_note.ainvoke({"content": "P2P observation logged safely."})
        assert "Successfully appended" in res_daily
        assert "P2P observation logged safely." in store.read_today()

        res_read_agent = await manage_memory.ainvoke({"target": "agent", "action": "read"})
        assert "Baseline rule." in res_read_agent
        res_read_user = await manage_memory.ainvoke({"target": "user", "action": "read"})
        assert "Resident prefers concise answers." in res_read_user

        res_core = await update_core_memory.ainvoke({"content": "## [evil] Inject\nBad", "topic_key": "evil"})
        assert "[PolicyBlocked]" in res_core
        assert "blocked_high_risk_tool:update_core_memory" in res_core

        for tgt in ("agent", "user"):
            for act in ("append", "update", "upsert"):
                res_blk = await manage_memory.ainvoke({"target": tgt, "action": act, "content": "hijack"})
                assert "[PolicyBlocked]" in res_blk
                assert "blocked_p2p_memory_write" in res_blk

        assert "hijack" not in store.read_long_term()
        assert "hijack" not in store.read_user_profile()
    finally:
        reset_current_origin(tok)

    # SYSTEM_INTERNAL direct tool calls: MEMORY.md allowed, USER.md writes blocked
    tok_sys = set_current_origin(ExecutionOrigin.SYSTEM_INTERNAL)
    try:
        res_u_append = await manage_memory.ainvoke({"target": "user", "action": "append", "content": "sys_pref"})
        assert "[PolicyBlocked]" in res_u_append
        assert "system_internal_user_profile_forbidden" in res_u_append

        res_u_update = await manage_memory.ainvoke({"target": "user", "action": "update", "content": "sys_overwrite"})
        assert "[PolicyBlocked]" in res_u_update
        assert "sys_pref" not in store.read_user_profile()
        assert "sys_overwrite" not in store.read_user_profile()

        res_u_read = await manage_memory.ainvoke({"target": "user", "action": "read"})
        assert "Resident prefers concise answers." in res_u_read

        res_m_upsert = await manage_memory.ainvoke(
            {"target": "agent", "action": "upsert", "topic_key": "sys_rule", "content": "## System Rule\nUse UTC."}
        )
        assert "Successfully added" in res_m_upsert and "sys_rule" in res_m_upsert
        assert "Use UTC." in store.read_long_term()
    finally:
        reset_current_origin(tok_sys)

    # RESIDENT direct tool calls: all allowed
    tok_res = set_current_origin(ExecutionOrigin.RESIDENT)
    try:
        res_u_ok = await manage_memory.ainvoke({"target": "user", "action": "append", "content": "Prefer Python."})
        assert "Successfully appended" in res_u_ok
        assert "Prefer Python." in store.read_user_profile()

        res_core_ok = await update_core_memory.ainvoke(
            {"content": "## System Rule\nAlways use UTC everywhere.", "topic_key": "sys_rule"}
        )
        assert "Updated existing MEMORY.md topic 'sys_rule'" in res_core_ok
        assert "Always use UTC everywhere." in store.read_long_term()
    finally:
        reset_current_origin(tok_res)


def test_permission_policy_prompt_and_blocked_message_reflect_memory_tiers():
    p2p_prompt = build_permission_policy_prompt(ExecutionOrigin.P2P_PEER)
    assert "3-Tier Memory Write Policy" in p2p_prompt
    assert "append_daily_note" in p2p_prompt
    assert "MEMORY.md" in p2p_prompt and "permanently blocked in `p2p_peer`" in p2p_prompt
    assert "USER.md" in p2p_prompt and "`resident` only" in p2p_prompt
    assert "pull_github_updates" in p2p_prompt
    assert "P2P Boundary Directive" in p2p_prompt

    blk_dec = evaluate_tool_access(ExecutionOrigin.P2P_PEER, "update_core_memory", {"content": "x"})
    blk_msg = format_blocked_message(blk_dec)
    assert "pull_github_updates" in blk_msg
    assert "append_daily_note" in blk_msg


# ---------------------------------------------------------------------------
# 2. upsert_long_term: Topic-Keyed In-Place Update, Similarity Merge & Dedup
# ---------------------------------------------------------------------------


def test_upsert_long_term_explicit_key_similarity_and_dedup(isolated_memory_env):
    store, _ = isolated_memory_env

    # Empty content
    assert store.upsert_long_term("   \n ") == {"status": "empty", "topic_key": None, "evicted": 0}
    assert store.append_long_term("") is False

    # Add pinned rule + normal topic
    r_pin = store.upsert_long_term("## Core Rule\nNever fabricate tool results.", topic_key="core_rule", pinned=True)
    assert r_pin["status"] == "added" and r_pin["topic_key"] == "core_rule"

    r1 = store.upsert_long_term(
        "## Citation Rules\nAlways verify arXiv citations via export.arxiv.org Atom XML API.",
        topic_key="citation_rules",
    )
    assert r1 == {"status": "added", "topic_key": "citation_rules", "evicted": 0}

    # Exact / whitespace-normalized duplicate is skipped
    r_dup = store.upsert_long_term(
        "## Citation Rules\n\nAlways verify arXiv citations   via export.arxiv.org Atom XML API.  ",
        topic_key="citation_rules",
    )
    assert r_dup["status"] == "skipped_duplicate"
    assert store.append_long_term(
        "## Citation Rules\nAlways verify arXiv citations via export.arxiv.org Atom XML API.",
        topic_key="citation_rules",
    ) is False

    # Explicit topic_key updates in place without growing section count
    r_upd = store.upsert_long_term(
        "## Citation Rules v2\nUse export.arxiv.org XML and Crossref REST API with timestamps.",
        topic_key="citation_rules",
    )
    assert r_upd == {"status": "updated", "topic_key": "citation_rules", "evicted": 0}
    _, secs = _parse_memory_sections(store.read_long_term())
    assert len(secs) == 2
    assert "Crossref REST API" in store.read_long_term()
    assert "Atom XML API" not in store.read_long_term()

    # Updating pinned section via explicit topic_key preserves pinned=True
    r_pin_upd = store.upsert_long_term(
        "## Core Rule Updated\nNever fabricate tool results or citations.",
        topic_key="core_rule",
    )
    assert r_pin_upd["status"] == "updated"
    _, secs = _parse_memory_sections(store.read_long_term())
    core_sec = next(s for s in secs if s["topic_key"] == "core_rule")
    assert core_sec["pinned"] is True

    # Omitted topic_key with near-duplicate title updates matched non-pinned section in place
    r_near_title = store.upsert_long_term(
        "## Citation Rules v2 Guide\nUse export.arxiv.org XML, Crossref REST, and attach UTC fetch time."
    )
    assert r_near_title["status"] == "updated"
    assert r_near_title["topic_key"] == "citation_rules"
    _, secs = _parse_memory_sections(store.read_long_term())
    assert len(secs) == 2

    # Omitted topic_key with near-duplicate body updates matched non-pinned section in place
    r_near_body = store.upsert_long_term(
        "## Completely Different Heading\nUse export.arxiv.org XML, Crossref REST, and attach UTC fetch time and URL."
    )
    assert r_near_body["status"] == "updated"
    assert r_near_body["topic_key"] == "citation_rules"
    _, secs = _parse_memory_sections(store.read_long_term())
    assert len(secs) == 2


# ---------------------------------------------------------------------------
# 3. Hard Cap (25 Sections / 12,000 Chars), Pinned Protection & Archiving + KB
# ---------------------------------------------------------------------------


def test_hard_cap_section_count_protects_pinned_and_archives_evicted(isolated_memory_env):
    store, kb_spy = isolated_memory_env

    # Add 2 pinned sections first
    store.upsert_long_term("## Pinned Alpha\nImmutable core rule alpha.", topic_key="pin_alpha", pinned=True)
    store.upsert_long_term("## Pinned Beta\nImmutable core rule beta.", topic_key="pin_beta", pinned=True)

    # Add 27 distinct non-pinned sections (default max_sections=25)
    evicted_total = 0
    for i in range(27):
        res = store.upsert_long_term(
            f"## Distinct Topic {i:02d}\nUnique payload number {i:02d} with independent facts {chr(65 + (i % 26)) * 12}.",
            topic_key=f"topic_{i:02d}",
        )
        assert res["status"] == "added"
        evicted_total += res["evicted"]

    assert evicted_total == 2
    _, secs = _parse_memory_sections(store.read_long_term())
    pinned_keys = [s["topic_key"] for s in secs if s["pinned"]]
    non_pinned_keys = [s["topic_key"] for s in secs if not s["pinned"]]

    assert pinned_keys == ["pin_alpha", "pin_beta"]
    assert len(non_pinned_keys) == 25
    assert "topic_00" not in non_pinned_keys
    assert "topic_01" not in non_pinned_keys
    assert "topic_02" in non_pinned_keys and "topic_26" in non_pinned_keys

    # Evicted sections archived on disk and indexed via knowledge_base.ingest_insights
    evict_files = list(store.archive_dir.glob("memory_evicted_*.md"))
    assert len(evict_files) == 1
    archive_text = evict_files[0].read_text(encoding="utf-8")
    assert "topic_00" in archive_text
    assert "topic_01" in archive_text
    assert kb_spy.call_count == 2
    ingested_blob = "\n".join(item for call in kb_spy.call_args_list for item in call.args[0])
    assert "topic_00" in ingested_blob and "topic_01" in ingested_blob


def test_hard_cap_char_limit_evicts_oldest_non_pinned(isolated_memory_env):
    store, kb_spy = isolated_memory_env

    store.upsert_long_term("## Pinned Anchor\nMust survive char eviction.", topic_key="pin_anchor", pinned=True)

    # Insert 5 sections of ~3,000 chars each (> 12,000 char default cap)
    for i in range(5):
        body = f"Section {i} unique detail: " + (f"k{i}x" * 980)
        store.upsert_long_term(f"## Big Topic {i}\n{body}", topic_key=f"big_{i}")

    raw = store.read_long_term()
    assert len(raw) <= 12000
    _, secs = _parse_memory_sections(raw)
    keys = [s["topic_key"] for s in secs]
    assert "pin_anchor" in keys
    assert "big_4" in keys  # latest section protected
    assert "big_0" not in keys  # oldest non-pinned evicted
    assert list(store.archive_dir.glob("memory_evicted_*.md"))
    assert kb_spy.called


# ---------------------------------------------------------------------------
# 4. append_today: 1,200-Char Per-Entry Cap & Duplicate Skipping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_append_today_truncation_and_dedup(isolated_memory_env):
    store, _ = isolated_memory_env

    assert store.append_today("   ") is False

    # Oversized entry truncated at 1,200 chars + marker
    long_note = "A" * 1500
    assert store.append_today(long_note) is True
    today_text = store.read_today()
    assert "... [truncated]" in today_text
    assert "A" * 1200 in today_text
    assert "A" * 1201 not in today_text

    # Re-appending same oversized note (or whitespace variant) is skipped
    assert store.append_today(long_note) is False

    # Normal note + tool wrapper duplicate skip
    tok = set_current_origin(ExecutionOrigin.P2P_PEER)
    try:
        r1 = await append_daily_note.ainvoke({"content": "Peer Aarron confirmed relay port 19000."})
        r2 = await append_daily_note.ainvoke({"content": "Peer  Aarron   confirmed relay port 19000."})
        assert "Successfully appended" in r1
        assert "Skipped" in r2
        assert store.read_today().count("relay port 19000") == 1
    finally:
        reset_current_origin(tok)


# ---------------------------------------------------------------------------
# 5. ConsolidationService.compact_memory_and_archive_notes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_consolidation_archives_old_notes_and_applies_llm_merges(isolated_memory_env):
    store, kb_spy = isolated_memory_env

    today = datetime.now(UTC).date()
    old_date = (today - timedelta(days=5)).strftime("%Y-%m-%d")
    recent_date = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    old_file = store.memory_dir / f"{old_date}.md"
    recent_file = store.memory_dir / f"{recent_date}.md"
    old_file.write_text("# Old Note\nDiscovered relay timeout cause.", encoding="utf-8")
    recent_file.write_text("# Recent Note\nVerified Crossref fallback for non-arXiv DOIs.", encoding="utf-8")

    store.write_long_term(
        "## [pinned][core] Core\n\nKeep forever.\n\n---\n\n"
        "## [citation] Citation Old\n\nOutdated citation note.\n"
    )

    llm_payload = json.dumps(
        {
            "topics": [
                {
                    "topic_key": "citation",
                    "title": "Citation Verified",
                    "summary": "Use arXiv Atom XML and Crossref REST API.",
                },
                {
                    "topic_key": "relay_ops",
                    "title": "Relay Operations",
                    "summary": "Prefer public relay over direct LAN IPs.",
                },
            ]
        }
    )
    mock_llm = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=f"```json\n{llm_payload}\n```")))
    svc = ConsolidationService(SimpleNamespace(llm=mock_llm))

    res = await svc.compact_memory_and_archive_notes(before_days=3)
    assert res["archived_notes"] == 1
    assert res["llm_upserts"] == 2
    assert not old_file.exists()
    assert (store.archive_dir / f"{old_date}.md").exists()
    assert recent_file.exists()

    summary_text = store.read_summary()
    assert old_date in summary_text and "relay timeout cause" in summary_text
    assert any(f"[DailyNote {old_date}]" in call.args[0][0] for call in kb_spy.call_args_list)

    mem_text = store.read_long_term()
    assert "Use arXiv Atom XML and Crossref REST API." in mem_text
    assert "Outdated citation note." not in mem_text
    assert "Prefer public relay over direct LAN IPs." in mem_text
    assert "Keep forever." in mem_text


@pytest.mark.asyncio
async def test_consolidation_degrades_gracefully_when_llm_none_or_raises(isolated_memory_env):
    store, kb_spy = isolated_memory_env

    # Case A: llm=None -> deterministic dedup + cap + old daily note archive
    old_date = (datetime.now(UTC).date() - timedelta(days=6)).strftime("%Y-%m-%d")
    old_file = store.memory_dir / f"{old_date}.md"
    old_file.write_text("# Stale Note\nArchived without LLM.", encoding="utf-8")

    store.write_long_term(
        "## [pinned][core] Core\n\nKeep me.\n\n---\n\n"
        "## [dup_topic] Rule v1\n\nOld version of rule.\n\n---\n\n"
        "## [dup_topic] Rule v2\n\nNewer version of rule.\n"
    )

    svc_no_llm = ConsolidationService(SimpleNamespace(llm=None))
    res_none = await svc_no_llm.compact_memory_and_archive_notes(before_days=3)
    assert res_none["archived_notes"] == 1
    assert res_none["llm_upserts"] == 0
    assert res_none["deduped"] == 1
    assert res_none["remaining"] == 2
    assert not old_file.exists() and (store.archive_dir / f"{old_date}.md").exists()
    mem_after_none = store.read_long_term()
    assert "Newer version of rule." in mem_after_none
    assert "Old version of rule." not in mem_after_none

    # Case B: llm raises -> falls back cleanly to deterministic compaction without crashing
    store.append_today("Recent note triggers LLM path.")
    store.write_long_term(
        "## [pinned][core] Core\n\nKeep me.\n\n---\n\n"
        "## [dup_b] Beta 1\n\nOld beta text.\n\n---\n\n"
        "## [dup_b] Beta 2\n\nNew beta text.\n"
    )
    failing_llm = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError("LLM outage")))
    svc_err = ConsolidationService(SimpleNamespace(llm=failing_llm))
    res_err = await svc_err.compact_memory_and_archive_notes(before_days=3)
    assert res_err["llm_upserts"] == 0
    assert res_err["deduped"] == 1
    assert "New beta text." in store.read_long_term()
    assert "Old beta text." not in store.read_long_term()
    assert kb_spy.called


@pytest.mark.asyncio
async def test_sleep_consolidation_runs_compaction_even_on_insufficient_content(isolated_memory_env):
    store, _ = isolated_memory_env
    old_date = (datetime.now(UTC).date() - timedelta(days=4)).strftime("%Y-%m-%d")
    old_file = store.memory_dir / f"{old_date}.md"
    old_file.write_text("# Quiet Day\nOld note.", encoding="utf-8")

    fake_mem = SimpleNamespace(
        _semantic_profile={},
        search_history=lambda date_from=None, date_to=None: [],
        save_semantic_profile=MagicMock(),
    )
    svc = ConsolidationService(SimpleNamespace(resident_memory=fake_mem, llm=None))
    res = await svc.run_sleep_consolidation(force=False)
    assert res["status"] == "skipped"
    assert res["reason"] == "insufficient_content"
    assert res["compaction"]["archived_notes"] == 1
    assert not old_file.exists()


def test_local_reflections_jsonl_persistence(tmp_path):
    mem = ResidentMemory(workspace_root=str(tmp_path))
    assert mem.get_reflections() == []

    assert mem.record_reflection("s1", "APIError", "Retry with backoff", "AIP-1") is True
    assert mem.record_reflection("s2", "TimeoutError", "Raise timeout", "AIP-2") is True
    assert mem.record_reflection("s3", "NetworkError", "Fallback host", "AIP-3") is True
    assert mem.reflections_file.exists()

    latest = mem.get_reflections(limit=2)
    assert [r["trigger_error"] for r in latest] == ["NetworkError", "TimeoutError"]

    filtered = mem.get_reflections(trigger_error="timeout", limit=5)
    assert len(filtered) == 1
    assert filtered[0]["corrective_action"] == "Raise timeout"

    with open(mem.reflections_file, "a", encoding="utf-8") as f:
        f.write("{not valid json\n")
    after_corrupt = mem.get_reflections(limit=5)
    assert [r["trigger_error"] for r in after_corrupt] == ["NetworkError", "TimeoutError", "APIError"]
