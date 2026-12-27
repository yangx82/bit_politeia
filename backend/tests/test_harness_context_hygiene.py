"""Tests for H1-H6 harness context, memory budget, receipt filtering, auto-resume, and policy hints."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent import capability_policy
from app.agent.capability_policy import (
    ExecutionOrigin,
    evaluate_tool_access,
    format_blocked_message,
    reset_current_origin,
    set_current_origin,
)
from app.agent.checkpoint_manager import PipelineCheckpointManager
from app.agent.context import ContextBuilder
from app.agent.pipeline import SenseStage, PipelineContext
from app.agent.tools import ask_resident, manage_memory, update_core_memory
from app.bus.events import InboundMessage
from app.models.schemas import Message
from app.models.session import Session
from app.services.agent_p2p_router import AgentP2PRouter
from app.services.agent_service import agent_service
from app.services.memory_store import MemoryStore
from app.services.resident_memory_service import ResidentMemory, _parse_ts_utc

UTC = timezone.utc


# ---------------------------------------------------------------------------
# H1: Timezone normalization, sorting, and dual-timezone clock
# ---------------------------------------------------------------------------


def test_h1_mixed_tz_log_and_sort_order(tmp_path):
    mem = ResidentMemory()
    mem.memory_dir = tmp_path
    mem.topic_files = {
        "chat": tmp_path / "chat.jsonl",
        "system": tmp_path / "system.jsonl",
        "research": tmp_path / "research.jsonl",
        "agent": tmp_path / "agent.jsonl",
    }

    local_tz = datetime.now().astimezone().tzinfo
    # Older resident msg written as naive local time (e.g. 10:00 local)
    t_old_local = datetime(2026, 12, 27, 10, 0, 0)
    t_old_utc = t_old_local.replace(tzinfo=local_tz).astimezone(UTC)
    # Newer P2P msg 2 hours later written as aware UTC
    t_new_utc = t_old_utc + timedelta(hours=2)

    # Seed legacy naive local line directly
    mem.topic_files["chat"].write_text(
        json.dumps(
            {
                "id": "old",
                "timestamp": t_old_local.isoformat(),
                "sender": "resident",
                "content": "older local",
                "type": "chat",
                "session_id": "resident",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    mem.log_interaction("peer_a", "newer utc", msg_type="chat", session_id="peer_a", timestamp=t_new_utc)
    mem.log_interaction("agent", "auto now", msg_type="chat", session_id="resident")

    history = mem.get_all_history()
    assert [e["content"] for e in history[:2]] == ["older local", "newer utc"]
    # Newly written timestamps are always UTC-aware (+00:00)
    assert history[1]["timestamp"].endswith("+00:00")
    assert history[2]["timestamp"].endswith("+00:00")

    # search_history handles mixed naive & UTC bounds without TypeError
    hits = mem.search_history(date_from=(t_old_utc + timedelta(minutes=30)).isoformat())
    contents = [h["content"] for h in hits]
    assert "older local" not in contents
    assert "newer utc" in contents


def test_h1_context_prompt_shows_local_and_utc_clock():
    cb = ContextBuilder()
    _, _, dynamic_tail = cb.build_system_prompt(name="TestAgent", channel="resident")
    assert "Local Server Time" in dynamic_tail
    assert "UTC Time" in dynamic_tail
    assert "always compare timestamps in UTC" in dynamic_tail


# ---------------------------------------------------------------------------
# H2: Per-section memory budgets & MEMORY.md dedup guard
# ---------------------------------------------------------------------------


def test_h2_per_section_memory_budget_protects_user_and_today(tmp_path):
    store = MemoryStore(workspace_root=str(tmp_path))
    store.write_user_profile("USER_DIRECTIVE_KEEP_ME: prefer concise reports.")
    for i in range(10):
        store.append_today(f"OLD_NOTE_{i} " * 90)
    store.append_today("LATEST_VERIFIED_FINDING_TODAY")
    huge_mem = (
        "CORE_RULE_HEADER_KEEP\n"
        + ("STALE_MIDDLE_NOISE " * 2500)
        + "\nLATEST_LONG_TERM_MEMORY_ENTRY"
    )
    store.write_long_term(huge_mem)

    compiled = store.get_memory_context(max_total_chars=20000)
    assert len(compiled) <= 20500
    assert "USER_DIRECTIVE_KEEP_ME" in compiled
    assert "LATEST_VERIFIED_FINDING_TODAY" in compiled
    assert "CORE_RULE_HEADER_KEEP" in compiled
    assert "LATEST_LONG_TERM_MEMORY_ENTRY" in compiled
    assert "Middle historical memory omitted" in compiled


@pytest.mark.asyncio
async def test_h2_memory_append_dedup(tmp_path, monkeypatch):
    from app.services import memory_store as ms_mod

    store = MemoryStore(workspace_root=str(tmp_path))
    monkeypatch.setattr(ms_mod, "memory_store", store)

    entry = "## Rule Alpha\nAlways verify citations with fetch_web_page before casting a governance vote."
    assert store.append_long_term(entry) is True
    assert store.append_long_term(entry) is False
    assert store.append_long_term("  " + entry.replace("\n", "  \n") + "  ") is False

    res_tool = await update_core_memory.ainvoke({"content": entry})
    assert "Skipped" in res_tool

    res_mgr = await manage_memory.ainvoke({"target": "agent", "action": "append", "content": entry})
    assert "Skipped" in res_mgr

    assert store.read_long_term().count("Rule Alpha") == 1


# ---------------------------------------------------------------------------
# H3 & H5: P2P receipt interception, notification filtering, ask_resident, cross-session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_h3_h5_receipt_packet_intercepted_and_updates_status(monkeypatch):
    update_mock = lambda *a, **kw: calls.append((a, kw))
    calls = []
    monkeypatch.setattr(agent_service.resident_memory, "update_message_status", update_mock)

    raw_items = [
        {
            "message_id": "rcpt_1",
            "sender_id": "peer_abc",
            "recipient_id": "me",
            "message_type": "receipt",
            "content": {"target_message_id": "msg_99", "receipt_status": "replied"},
        },
        {
            "message_id": "rcpt_2",
            "sender_id": "peer_abc",
            "recipient_id": "me",
            "message_type": "direct",
            "content": "{'target_message_id': 'msg_100', 'receipt_status': 'thinking'}",
        },
    ]
    grouped = await agent_service._group_inbox_by_session(raw_items)
    assert grouped == {}
    assert (("msg_99", "replied"), {}) in calls
    assert (("msg_100", "thinking"), {}) in calls

    # Belt-and-suspenders check in AgentP2PRouter
    router = AgentP2PRouter(agent_service)
    assert router.is_automated_error_notification("{'target_message_id': 'x', 'receipt_status': 'replied'}") is True


@pytest.mark.asyncio
async def test_h5_ask_resident_tags_p2p_and_deduplicates(monkeypatch):
    notify_mock = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(agent_service, "notify_resident", notify_mock)

    tok = set_current_origin(ExecutionOrigin.P2P_PEER)
    try:
        r1 = await ask_resident.ainvoke({"question": "Need resident check"})
        r2 = await ask_resident.ainvoke({"question": "Need resident check"})
    finally:
        reset_current_origin(tok)

    assert "Question sent to resident" in r1
    assert "Duplicate report suppressed" in r2
    first_call_args = notify_mock.call_args_list[0]
    assert "[来自 P2P 会话汇报 |" in first_call_args.args[0]
    assert first_call_args.kwargs.get("msg_type") == "p2p_report"


@pytest.mark.asyncio
async def test_h3_sense_stage_filters_noise_and_injects_resident_context_in_p2p(monkeypatch):
    now = datetime.now(UTC)
    history = [
        Message(id="1", content="Please keep community_rules clean", sender="resident", timestamp=now, session_id="resident", msg_type="chat"),
        Message(id="2", content="Weekly GitHub radar spam", sender="agent", timestamp=now, session_id="resident", msg_type="notification"),
        Message(id="3", content="{'target_message_id': 'x', 'receipt_status': 'thinking'}", sender="peer_1", timestamp=now, session_id="grp_1", msg_type="chat"),
        Message(id="4", content="Real peer message", sender="peer_1", timestamp=now, session_id="grp_1", msg_type="chat"),
    ]
    captured = {}

    async def fake_opt(session_id, query, lc_history, channel, force_compact=False):
        captured["lc_history"] = [m.content for m in lc_history]
        return lc_history, None, ""

    def fake_build_messages(**kwargs):
        captured["recent_resident_context"] = kwargs.get("recent_resident_context")
        captured["recent_global_events"] = kwargs.get("recent_global_events")
        return []

    dummy_agent = SimpleNamespace(
        name="Bit Plato",
        personality="Helpful",
        research_field="AI",
        history=history,
        resident_memory=SimpleNamespace(get_full_context_text=lambda peer_id=None: ""),
        context_manager=SimpleNamespace(get_optimized_messages=fake_opt),
        context_builder=SimpleNamespace(build_messages=fake_build_messages),
        _get_host_info=lambda: "",
    )
    ctx = PipelineContext(
        session=Session(session_id="grp_1", entity_id="grp_1", channel="p2p"),
        input_message=InboundMessage(channel="p2p", sender_id="peer_1", session_id="grp_1", content="hello"),
    )

    monkeypatch.setattr(agent_service, "get_elections", AsyncMock(return_value=[]))
    await SenseStage().run(ctx, dummy_agent)

    # Noise (receipt & notification) excluded from both session history and global events
    assert all("receipt_status" not in c for c in captured["lc_history"])
    assert "Weekly GitHub radar spam" not in (captured["recent_global_events"] or "")
    # P2P turn receives private resident directive context
    assert "Please keep community_rules clean" in (captured["recent_resident_context"] or "")
    assert "Weekly GitHub radar spam" not in (captured["recent_resident_context"] or "")

    # ContextBuilder attaches privacy firewall header on P2P turns
    cb = ContextBuilder()
    msgs = cb.build_messages(
        history=[],
        current_message="ping",
        channel="p2p",
        recent_resident_context="Resident: keep rules clean",
    )
    sys_text = msgs[0].content
    assert "PRIVATE INTERNAL CONTEXT" in sys_text
    assert "PRIVACY FIREWALL" in sys_text


# ---------------------------------------------------------------------------
# H4: Checkpoint TTL, ENABLE_AUTO_RESUME, and pytest isolation
# ---------------------------------------------------------------------------


def test_h4_checkpoint_ttl_and_pytest_isolation(tmp_path, monkeypatch):
    # Explicit temp dir works normally
    mgr = PipelineCheckpointManager(data_dir=tmp_path)
    stale_payload = {
        "session_id": "resident",
        "channel": "resident",
        "sender_id": "resident",
        "input_message_content": "Run echo ok",
        "thoughts": [],
        "tool_results": [],
        "status": "IN_PROGRESS",
        "timestamp": (datetime.now(UTC) - timedelta(seconds=601)).isoformat(),
    }
    mgr.checkpoint_file.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert mgr.load_checkpoint(max_age_seconds=600) is None
    assert not mgr.checkpoint_file.exists()

    fresh_payload = {**stale_payload, "timestamp": datetime.now(UTC).isoformat()}
    mgr.checkpoint_file.write_text(json.dumps(fresh_payload), encoding="utf-8")
    loaded = mgr.load_checkpoint(max_age_seconds=600)
    assert loaded is not None and loaded["input_message_content"] == "Run echo ok"

    # Default live dir refuses writes during pytest (never creates or overwrites live backend checkpoint)
    live_mgr = PipelineCheckpointManager()
    assert os.environ.get("PYTEST_CURRENT_TEST")
    existed_before = live_mgr.checkpoint_file.exists()
    content_before = live_mgr.checkpoint_file.read_bytes() if existed_before else None
    live_mgr.save_checkpoint("resident", "resident", "resident", "should_not_persist", [], [])
    if existed_before:
        assert live_mgr.checkpoint_file.read_bytes() == content_before
    else:
        assert not live_mgr.checkpoint_file.exists()


@pytest.mark.asyncio
async def test_h4_auto_resume_disabled_via_env(monkeypatch):
    monkeypatch.setenv("ENABLE_AUTO_RESUME", "false")
    from app.agent.checkpoint_manager import checkpoint_manager

    load_mock = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not load when disabled"))
    monkeypatch.setattr(checkpoint_manager, "load_checkpoint", load_mock)
    await agent_service.check_and_resume_interrupted_tasks()


# ---------------------------------------------------------------------------
# H6: community_rules.json blocked message hints update_system_parameter
# ---------------------------------------------------------------------------


def test_h6_community_rules_blocked_message_hints_update_system_parameter(monkeypatch):
    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "readonly")
    dec = evaluate_tool_access(
        ExecutionOrigin.RESIDENT,
        "edit_file",
        {"path": "backend/app/agent/protocol/community_rules.json", "old_text": "a", "new_text": "b"},
    )
    assert dec.allowed is False
    assert dec.reason == "code_write_policy_readonly:community_rules"
    msg = format_blocked_message(dec)
    assert "update_system_parameter" in msg
