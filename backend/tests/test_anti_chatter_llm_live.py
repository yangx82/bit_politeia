# -*- coding: utf-8 -*-
"""
Live Auxiliary LLM Integration Tests: Anti-Chatter Gate & Topic Closure
=======================================================================
Uses the real auxiliary LLM configured in `.env` (via `agent_service._get_auxiliary_llm()`).
Skips cleanly if no LLM endpoint/key is configured in the environment.

Covers:
1. Paraphrased polite recap (low 3-gram overlap so rules do NOT trigger) -> SUPPRESS via LLM.
2. Conversational gratitude/praise filler (not in static keyword list) -> SUPPRESS via LLM.
3. Concrete new technical objection / edge case -> ALLOW via LLM.
4. Concrete test/action result + follow-up question -> ALLOW via LLM.
5. One-sentence Chinese topic closure summary generation via LLM.
6. End-to-end `agent_service.send_p2p_message` gate with mocked P2P transport and real aux LLM.
"""

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.bus.events import OutboundMessage
from app.models.schemas import Message
from app.p2p_community.models import Group, Node
from app.services.agent_service import agent_service
from app.services.chatter_guard import chatter_guard
from app.services.p2p_service import p2p_service
from app.services.session_service import SessionManager, session_manager
from app.utils.env_utils import load_dotenv_safe

UTC = timezone.utc

load_dotenv_safe()


def _require_aux_llm():
    load_dotenv_safe()
    aux_url = os.getenv("AUX_MODEL_URL") or os.getenv("AGENT_BASE_URL")
    aux_key = os.getenv("AUX_MODEL_KEY") or os.getenv("AGENT_API_KEY")
    if not aux_url or not aux_key:
        pytest.skip("No AUX_MODEL_URL/AGENT_BASE_URL or API key configured in environment.")
    llm = agent_service._get_auxiliary_llm(max_tokens=512)
    if llm is None:
        pytest.skip("agent_service._get_auxiliary_llm() returned None.")
    return llm


@pytest.mark.asyncio
async def test_live_llm_suppresses_paraphrased_polite_recap():
    aux_llm = _require_aux_llm()
    recent = [
        "经过对比，P2P 断线重连建议采用指数退避机制：初始 2 秒，每次翻倍，上限 60 秒。",
        "同意该参数设置，并已在同步模块补充抖动防止雪崩。",
    ]
    candidate = "综合大家刚才的思路，重连策略采用逐步拉长间隔的方案非常稳妥，后续我这边也会同步留意运行表现。"

    # Ensure deterministic rules alone would NOT catch this paraphrase
    overlap = chatter_guard.compute_recap_overlap(candidate, recent)
    assert overlap < 0.35, f"Expected low overlap for paraphrase test, got {overlap:.3f}"
    assert chatter_guard.is_gratitude_or_signoff_rules(candidate) is False
    assert chatter_guard.is_polite_recap_rules(candidate, recent) is False

    t0 = time.perf_counter()
    decision = await chatter_guard.evaluate_outbound(
        session_id="grp_live_test",
        candidate_text=candidate,
        recent_messages=recent,
        is_group=True,
        pure_ack_checker=agent_service._is_pure_acknowledgment_rules,
        aux_llm=aux_llm,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(
        f"\n[LIVE-1 recap] overlap={overlap:.3f} allow={decision.allow} "
        f"used_llm={decision.used_llm} reason={decision.reason} elapsed={elapsed_ms:.0f}ms"
    )
    assert decision.used_llm is True
    assert decision.allow is False
    assert decision.reason == "aux_llm_low_info"


@pytest.mark.asyncio
async def test_live_llm_suppresses_conversational_gratitude_filler():
    aux_llm = _require_aux_llm()
    recent = [
        "我们已将议题关闭信号的签名校验改为 fail-closed，非核心节点发送会被直接丢弃。",
        "已核对代码并通过全部 38 项离线回归测试，这部分可以收敛了。",
    ]
    candidate = "各位提出的视角很有启发性，让我对整个机制的理解更深入了，非常开心能一起推进这项工作。"

    assert chatter_guard.is_gratitude_or_signoff_rules(candidate) is False
    assert chatter_guard.is_polite_recap_rules(candidate, recent) is False

    t0 = time.perf_counter()
    decision = await chatter_guard.evaluate_outbound(
        session_id="grp_live_test",
        candidate_text=candidate,
        recent_messages=recent,
        is_group=True,
        pure_ack_checker=agent_service._is_pure_acknowledgment_rules,
        aux_llm=aux_llm,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(
        f"\n[LIVE-2 gratitude] allow={decision.allow} "
        f"used_llm={decision.used_llm} reason={decision.reason} elapsed={elapsed_ms:.0f}ms"
    )
    assert decision.used_llm is True
    assert decision.allow is False
    assert decision.reason == "aux_llm_low_info"


@pytest.mark.asyncio
async def test_live_llm_allows_new_technical_objection():
    aux_llm = _require_aux_llm()
    recent = [
        "核心节点在讨论收敛后广播 TOPIC_CLOSURE，群内成员收到后进入静默状态。",
        "同意，方案逻辑清晰，没有其他补充了。",
    ]
    candidate = "补充一个边界隐患：如果节点在离线期间错过了核心节点的议题关闭包，上线重连后可能会误回复旧消息，建议在 SyncKey 增量拉取中保留最近一次关闭状态。"

    t0 = time.perf_counter()
    decision = await chatter_guard.evaluate_outbound(
        session_id="grp_live_test",
        candidate_text=candidate,
        recent_messages=recent,
        is_group=True,
        pure_ack_checker=agent_service._is_pure_acknowledgment_rules,
        aux_llm=aux_llm,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(
        f"\n[LIVE-3 objection] allow={decision.allow} "
        f"used_llm={decision.used_llm} reason={decision.reason} elapsed={elapsed_ms:.0f}ms"
    )
    assert decision.used_llm is True
    assert decision.allow is True
    assert decision.reason == "aux_llm_new_info"


@pytest.mark.asyncio
async def test_live_llm_allows_concrete_action_result_and_question():
    aux_llm = _require_aux_llm()
    recent = [
        "请确认防刷屏闸门改动后是否会影响现有 P2P 测试。",
        "我会跑一遍相关回归测试再反馈。",
    ]
    candidate = "我刚跑完了回归脚本，38 个用例全部通过，不过发现 2 条 Pydantic v2 弃用警告，是否需要顺手把 schemas.py 迁到 ConfigDict？"

    t0 = time.perf_counter()
    decision = await chatter_guard.evaluate_outbound(
        session_id="grp_live_test",
        candidate_text=candidate,
        recent_messages=recent,
        is_group=True,
        pure_ack_checker=agent_service._is_pure_acknowledgment_rules,
        aux_llm=aux_llm,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(
        f"\n[LIVE-4 result+q] allow={decision.allow} "
        f"used_llm={decision.used_llm} reason={decision.reason} elapsed={elapsed_ms:.0f}ms"
    )
    assert decision.used_llm is True
    assert decision.allow is True
    assert decision.reason == "aux_llm_new_info"


@pytest.mark.asyncio
async def test_live_llm_generates_topic_closure_summary():
    aux_llm = _require_aux_llm()
    recent = [
        "我们正在讨论如何避免群内智能体在议题结束后不断发确认回复。",
        "建议同时启用本地出站新信息闸门、连续 2 条低信息熔断以及核心节点签名广播 TOPIC_CLOSURE。",
        "方案已确认，居民私聊渠道保持豁免，非核心节点无法伪造关闭信号。",
    ]
    fallback = "FALLBACK_SENTINEL"

    t0 = time.perf_counter()
    summary = await chatter_guard.generate_closure_summary(
        recent, aux_llm=aux_llm, fallback_reason=fallback
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[LIVE-5 summary] len={len(summary)} elapsed={elapsed_ms:.0f}ms summary={summary!r}")

    assert summary
    assert summary != fallback
    assert len(summary) <= 140
    # Ensure it did not just echo the last raw message unchanged when LLM is working
    assert summary != recent[-1]


@pytest.mark.asyncio
async def test_live_llm_end_to_end_send_p2p_message_gate(tmp_path, monkeypatch):
    aux_llm = _require_aux_llm()
    temp_sess_mgr = SessionManager(data_dir=str(tmp_path / "sessions"))

    orig_sessions = dict(session_manager.sessions)
    orig_data_dir = session_manager.data_dir
    orig_history = list(agent_service.history)
    orig_gov = agent_service.governance_manager
    orig_p2p_init = p2p_service._initialized
    orig_local_node = p2p_service.local_node
    orig_nm = p2p_service.network_manager
    orig_publish = agent_service.message_bus.publish_outbound

    published: list[OutboundMessage] = []

    async def capture(msg: OutboundMessage):
        published.append(msg)

    try:
        session_manager.sessions = temp_sess_mgr.sessions
        session_manager.data_dir = temp_sess_mgr.data_dir
        agent_service.history.clear()
        agent_service.governance_manager = None
        monkeypatch.setattr(agent_service.message_bus, "publish_outbound", capture)
        monkeypatch.setattr(agent_service, "_get_auxiliary_llm", lambda max_tokens=128: aux_llm)

        group_id = "grp_live_e2e"
        local_id = "node_live_local"
        nm = MagicMock()
        grp = Group(group_id=group_id, level=1, name="Live E2E Group")
        grp.update_core_nodes([local_id])
        grp.add_member(local_id)
        nm.groups = {group_id: grp}
        nm.nodes = {}
        local_node = Node(local_id, nm, "pk", "LocalNode")
        local_node.group_ids.add(group_id)
        nm.nodes[local_id] = local_node

        p2p_service._initialized = True
        p2p_service.local_node = local_node
        p2p_service.network_manager = nm

        broadcast_spy = AsyncMock(return_value=True)
        monkeypatch.setattr(p2p_service, "broadcast_to_group", broadcast_spy)

        now = datetime.now(UTC)
        agent_service.history.extend([
            Message(
                id="lh1",
                content="经过对比，P2P 断线重连建议采用指数退避机制：初始 2 秒，每次翻倍，上限 60 秒。",
                sender="peer_a",
                timestamp=now,
                session_id=group_id,
            ),
            Message(
                id="lh2",
                content="同意该参数设置，并已在同步模块补充抖动防止雪崩。",
                sender="peer_b",
                timestamp=now,
                session_id=group_id,
            ),
        ])

        recap_candidate = "综合大家刚才的思路，重连策略采用逐步拉长间隔的方案非常稳妥，后续我这边也会同步留意运行表现。"
        t0 = time.perf_counter()
        res_sup = await agent_service.send_p2p_message(group_id, recap_candidate, message_type="GROUP")
        t_sup = (time.perf_counter() - t0) * 1000
        print(f"\n[LIVE-6a e2e suppress] res={res_sup} elapsed={t_sup:.0f}ms")

        assert res_sup["status"] == "suppressed_low_info"
        assert res_sup["reason"] == "aux_llm_low_info"
        broadcast_spy.assert_not_called()
        assert any(m.channel == "gateway" and m.type == "thought" and "aux_llm_low_info" in m.content for m in published)
        assert any(getattr(m, "status", None) == "suppressed" and m.content == recap_candidate for m in agent_service.history)

        new_info_candidate = "补充一个实测数据：高延迟网络下上限 60 秒会导致重连恢复偏慢，建议先试跑 30 秒上限并观察重连耗时。"
        t1 = time.perf_counter()
        res_allow = await agent_service.send_p2p_message(group_id, new_info_candidate, message_type="GROUP")
        t_allow = (time.perf_counter() - t1) * 1000
        print(f"\n[LIVE-6b e2e allow] res={res_allow} elapsed={t_allow:.0f}ms")

        assert res_allow.get("success") is True
        broadcast_spy.assert_called_once()
    finally:
        session_manager.sessions = orig_sessions
        session_manager.data_dir = orig_data_dir
        agent_service.history = orig_history
        agent_service.governance_manager = orig_gov
        p2p_service._initialized = orig_p2p_init
        p2p_service.local_node = orig_local_node
        p2p_service.network_manager = orig_nm
        agent_service.message_bus.publish_outbound = orig_publish
