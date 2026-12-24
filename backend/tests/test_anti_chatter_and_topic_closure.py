# -*- coding: utf-8 -*-
"""
Test Suite: Anti-Chatter Gate, Session Circuit Breaker & Core-Node Topic Closure
===============================================================================
100% deterministic offline tests (all real/live LLM calls deferred as requested).
Verifies:
1. Outbound Gate catches pure acks, mutual thank-yous, and high-overlap polite
   recaps, while allowing substantive new information and questions.
2. Suppressed outbound replies are NOT sent over P2P, emit a Gateway 'thought'
   notification showing reason & content, and log status='suppressed' in history.
3. Session-level circuit breaker mutes a group or direct session after 2
   consecutive low-info messages and reopens immediately on substantive triggers
   (question, @self, new topic, governance event, or resident manual send).
4. Core-Node TOPIC_CLOSURE protocol uses fail-closed cryptographic signature
   verification and Core-Node authorization; valid closure closes the session,
   cancels pending debounce/throttled replies, and silences trailing chatter,
   while forged signatures and non-core senders are rejected.
5. Core Node auto-closure fires on AIP debate arbitration completion and on
   2 consecutive low-info group exchanges.
6. Resident channel & bypass_chatter_gate sends are completely exempt, and
   send_p2p_message tool returns [SUPPRESSED_LOW_INFO] guidance when blocked.
"""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.agent.tools import send_p2p_message as send_p2p_tool
from app.bus.events import InboundMessage, OutboundMessage
from app.models.schemas import Message
from app.p2p_community.governance import GovernanceManager
from app.p2p_community.message_protocol import MessageProtocol, MessageType
from app.p2p_community.models import Group, Node
from app.services.agent_service import agent_service
from app.services.chatter_guard import ChatterGuard, chatter_guard
from app.services.crypto_service import CryptoService
from app.services.p2p_service import p2p_service
from app.services.session_service import SessionManager, session_manager

UTC = timezone.utc


@pytest.fixture
def isolated_chatter_env(tmp_path, monkeypatch):
    """Provides an isolated SessionManager and safe restored singletons with NO real LLM calls."""
    temp_sess_mgr = SessionManager(data_dir=str(tmp_path / "sessions"))

    orig_sessions = dict(session_manager.sessions)
    orig_data_dir = session_manager.data_dir
    orig_history = list(agent_service.history)
    orig_name = getattr(agent_service, "name", "Agent")
    orig_gov = agent_service.governance_manager
    orig_run_loop = agent_service._run_ralph_wiggum_loop
    orig_p2p_mode = agent_service.p2p_processing_mode
    orig_p2p_init = p2p_service._initialized
    orig_local_node = p2p_service.local_node
    orig_nm = p2p_service.network_manager
    orig_proto = p2p_service.message_protocol
    orig_publish = agent_service.message_bus.publish_outbound

    session_manager.sessions = temp_sess_mgr.sessions
    session_manager.data_dir = temp_sess_mgr.data_dir
    agent_service.history.clear()
    agent_service.processed_message_ids.clear()

    # Strictly disable auxiliary LLM and isolate disk writes so zero real LLM/data side effects occur
    monkeypatch.setattr(agent_service, "_get_auxiliary_llm", lambda max_tokens=20: None)
    monkeypatch.setattr(agent_service, "_save_system_state", lambda: None)
    monkeypatch.setattr(agent_service.resident_memory, "log_interaction", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_service.resident_memory, "update_message_status", lambda *args, **kwargs: None)

    published_outbound: list[OutboundMessage] = []

    async def capture_outbound(msg: OutboundMessage):
        published_outbound.append(msg)

    monkeypatch.setattr(agent_service.message_bus, "publish_outbound", capture_outbound)

    yield published_outbound, tmp_path

    # Cleanup
    session_manager.sessions = orig_sessions
    session_manager.data_dir = orig_data_dir
    agent_service.history = orig_history
    agent_service.name = orig_name
    agent_service.governance_manager = orig_gov
    agent_service._run_ralph_wiggum_loop = orig_run_loop
    agent_service.p2p_processing_mode = orig_p2p_mode
    p2p_service._initialized = orig_p2p_init
    p2p_service.local_node = orig_local_node
    p2p_service.network_manager = orig_nm
    p2p_service.message_protocol = orig_proto
    agent_service.message_bus.publish_outbound = orig_publish


def _setup_mock_p2p(local_id: str, group_id: str, core_ids: list[str], tmp_path: Path):
    crypto = CryptoService(key_dir=str(tmp_path / f"keys_{local_id[:8]}"))
    proto = MessageProtocol(crypto)

    nm = MagicMock()
    nm.groups = {}
    nm.nodes = {}
    nm.route_message = AsyncMock(return_value=True)
    nm._gossip_broadcast = AsyncMock(return_value=True)

    grp = Group(group_id=group_id, level=1, name="Test Research Group")
    grp.update_core_nodes(core_ids)
    grp.add_member(local_id)
    nm.groups[group_id] = grp

    local_node = Node(local_id, nm, crypto.get_public_key_string(), "LocalNode")
    local_node.group_ids.add(group_id)
    nm.nodes[local_id] = local_node

    p2p_service._initialized = True
    p2p_service.local_node = local_node
    p2p_service.network_manager = nm
    p2p_service.message_protocol = proto
    return crypto, proto, nm, grp, local_node


@pytest.mark.asyncio
async def test_outbound_gate_blocks_all_three_chatter_patterns_offline(isolated_chatter_env, monkeypatch):
    """
    Verifies Outbound Gate suppresses:
    1) Pure ack ('收到，维持 Standby 状态')
    2) Mutual gratitude ('感谢各位的分享，辛苦了！')
    3) Polite recap overlapping with recent group conclusions ('总结一下本次讨论结论...')
    While allowing concrete new info/questions, emitting Gateway 'thought', and logging history='suppressed'.
    """
    published_outbound, tmp_path = isolated_chatter_env
    group_id = "grp_research_alpha"
    local_id = "node_local_1111"
    _setup_mock_p2p(local_id, group_id, [local_id], tmp_path)

    # Mock transport sends to confirm suppressed messages NEVER touch network
    broadcast_spy = AsyncMock(return_value=True)
    direct_spy = AsyncMock(return_value=True)
    monkeypatch.setattr(p2p_service, "broadcast_to_group", broadcast_spy)
    monkeypatch.setattr(p2p_service, "send_message", direct_spy)

    # Disable governance manager so threshold doesn't auto-close until we verify all patterns
    agent_service.governance_manager = None

    # Seed recent substantive discussion in group history
    now = datetime.now(UTC)
    agent_service.history.extend([
        Message(
            id="h1",
            content="本次优化方案确定采用两层防刷屏机制：本地出站闸门与群级核心节点议题关闭信号，同时保持居民通道不受限制。",
            sender="peer_a",
            timestamp=now,
            session_id=group_id,
        ),
        Message(
            id="h2",
            content="会话级熔断阈值为连续 2 条低信息消息，触发后进入静默直到新提问或@提醒出现。",
            sender="peer_b",
            timestamp=now,
            session_id=group_id,
        ),
    ])

    # Pattern 1: Pure ack
    res_ack = await agent_service.send_p2p_message(group_id, "收到，已确认，维持 Standby 状态", message_type="GROUP")
    assert res_ack["status"] == "suppressed_low_info"
    assert res_ack["reason"] == "rule_pure_ack_or_signoff"

    # Pattern 2: Mutual gratitude / sign-off (send to fresh direct peer to keep session open)
    res_thanks = await agent_service.send_p2p_message("peer_direct_2222", "感谢各位的分享，辛苦了，期待后续合作")
    assert res_thanks["status"] == "suppressed_low_info"
    assert res_thanks["reason"] == "rule_pure_ack_or_signoff"

    # Pattern 3: Polite recap repeating recent conclusions with high 3-gram overlap (offline fallback)
    recap_text = "感谢各位讨论，总结一下本次结论：优化方案采用两层防刷屏机制，本地出站闸门与群级核心节点议题关闭信号，熔断阈值为连续 2 条低信息消息。"
    res_recap = await agent_service.send_p2p_message(group_id, recap_text, message_type="GROUP")
    assert res_recap["status"] == "suppressed_low_info"
    assert res_recap["reason"] == "rule_recap_high_overlap"

    # Ensure zero P2P network transmissions happened for suppressed chatter
    broadcast_spy.assert_not_called()
    direct_spy.assert_not_called()

    # Check Gateway 'thought' notice and history logging
    thoughts = [m for m in published_outbound if m.channel == "gateway" and m.type == "thought"]
    assert len(thoughts) == 3
    assert any("出站防刷屏拦截" in t.content and "rule_recap_high_overlap" in t.content for t in thoughts)
    suppressed_history = [m for m in agent_service.history if getattr(m, "status", None) == "suppressed"]
    assert len(suppressed_history) == 3

    # Concrete question/new info passes even on the open direct session
    res_ok = await agent_service.send_p2p_message("peer_direct_3333", "请问该模块的超时阈值应该设为 30 秒还是 60 秒？")
    assert res_ok.get("success") is True
    direct_spy.assert_called_once()


def test_bare_standby_compatibility_with_existing_rules():
    """Preserves test_chatter_prevention.py contract: bare '维持standby状态' must NOT be treated as sign-off."""
    assert chatter_guard.is_gratitude_or_signoff_rules("维持standby状态") is False
    assert chatter_guard.is_gratitude_or_signoff_rules("请维持standby状态") is False
    assert chatter_guard.is_gratitude_or_signoff_rules("好的，感谢分享，维持standby状态") is True


@pytest.mark.asyncio
async def test_session_circuit_breaker_and_substantive_reopen(isolated_chatter_env):
    """
    Verifies session circuit breaker:
    - 2 consecutive low-info inbound messages mute the session ('muted')
    - Non-substantive follow-ups while muted do NOT wake LLM
    - Question / @mention / resident bypass send immediately reopen the session ('open')
    """
    _, tmp_path = isolated_chatter_env
    direct_peer = "peer_circuit_4444"
    _setup_mock_p2p("local_node_aaaa", "grp_dummy", ["local_node_aaaa"], tmp_path)
    agent_service.name = "Bit Plato"
    agent_service.governance_manager = None
    agent_service.p2p_processing_mode = "instant"

    pipeline_runs = []

    async def fake_loop(msg):
        pipeline_runs.append(msg.content)
        return "[NO_RESPONSE_NEEDED]", None, None

    agent_service._run_ralph_wiggum_loop = fake_loop

    # Send 2 consecutive gratitude messages -> circuit breaker trips to 'muted'
    for idx, txt in enumerate(["谢谢你的总结，辛苦了！", "不客气，我会继续关注后续进展。"]):
        await agent_service.process_bus_message(
            InboundMessage(
                channel="p2p",
                sender_id=direct_peer,
                session_id=direct_peer,
                content=txt,
                metadata={"message_id": f"cb_low_{idx}", "timestamp": datetime.now(UTC).isoformat()},
            )
        )

    assert len(pipeline_runs) == 0
    sess = session_manager.get_session(direct_peer, "p2p")
    cg_state = chatter_guard.get_state(sess.metadata)
    assert cg_state["state"] == "muted"
    assert cg_state["consecutive_low_info"] == 2

    # Non-substantive chatter while muted stays blocked
    await agent_service.process_bus_message(
        InboundMessage(
            channel="p2p",
            sender_id=direct_peer,
            session_id=direct_peer,
            content="祝好，保持联系。",
            metadata={"message_id": "cb_muted_1", "timestamp": datetime.now(UTC).isoformat()},
        )
    )
    assert len(pipeline_runs) == 0
    assert chatter_guard.get_state(sess.metadata)["state"] == "muted"

    # Substantive reopen trigger 1: Explicit question -> reopens & runs pipeline
    await agent_service.process_bus_message(
        InboundMessage(
            channel="p2p",
            sender_id=direct_peer,
            session_id=direct_peer,
            content="我们下周的基准测试打算何时启动？",
            metadata={"message_id": "cb_reopen_q", "timestamp": datetime.now(UTC).isoformat()},
        )
    )
    assert len(pipeline_runs) == 1
    assert chatter_guard.get_state(sess.metadata)["state"] == "open"
    assert chatter_guard.get_state(sess.metadata)["consecutive_low_info"] == 0

    # Mute again, then test reopen via @Bit Plato mention with concrete message vs empty ack
    chatter_guard.record_low_info(sess.metadata)
    chatter_guard.record_low_info(sess.metadata)
    assert chatter_guard.get_state(sess.metadata)["state"] == "muted"

    await agent_service.process_bus_message(
        InboundMessage(
            channel="p2p",
            sender_id=direct_peer,
            session_id=direct_peer,
            content="@Bit Plato 收到",
            metadata={"message_id": "cb_at_ack", "timestamp": datetime.now(UTC).isoformat()},
        )
    )
    assert len(pipeline_runs) == 1  # '@Bit Plato 收到' must NOT reopen!

    await agent_service.process_bus_message(
        InboundMessage(
            channel="p2p",
            sender_id=direct_peer,
            session_id=direct_peer,
            content="@Bit Plato 请帮忙核对一下最新节点配置",
            metadata={"message_id": "cb_at_real", "timestamp": datetime.now(UTC).isoformat()},
        )
    )
    assert len(pipeline_runs) == 2
    assert chatter_guard.get_state(sess.metadata)["state"] == "open"


@pytest.mark.asyncio
async def test_core_node_topic_closure_fail_closed_security(isolated_chatter_env):
    """
    Verifies signed TOPIC_CLOSURE security & lifecycle:
    1) Forged/invalid signature TOPIC_CLOSURE is strictly dropped (session stays 'open').
    2) Valid signature from a NON-CORE member is strictly dropped (session stays 'open').
    3) Valid signature from an ELECTED CORE NODE closes the group session, cancels
       pending replies/debounce tasks, blocks follow-up chatter, and reopens on new proposal.
    """
    published_outbound, tmp_path = isolated_chatter_env
    group_id = "grp_gov_sec"

    core_crypto = CryptoService(key_dir=str(tmp_path / "core_keys"))
    core_id = core_crypto.get_node_id()
    core_proto = MessageProtocol(core_crypto)

    regular_crypto = CryptoService(key_dir=str(tmp_path / "reg_keys"))
    regular_id = regular_crypto.get_node_id()
    regular_proto = MessageProtocol(regular_crypto)

    local_crypto, _, nm, grp, _ = _setup_mock_p2p("local_node_bbbb", group_id, [core_id], tmp_path)
    grp.add_member(core_id)
    grp.add_member(regular_id)
    nm.nodes[core_id] = Node(core_id, nm, core_crypto.get_public_key_string(), "CoreArbiter")
    nm.nodes[regular_id] = Node(regular_id, nm, regular_crypto.get_public_key_string(), "RegularPeer")

    gm = GovernanceManager(node_id="local_node_bbbb", storage_path=str(tmp_path / "gov.json"))
    agent_service.governance_manager = gm

    # Seed a pending throttled reply & open session
    sess = session_manager.get_session(group_id, "p2p")
    sess.metadata["pending_reply"] = "收到，稍后同步"
    session_manager.save_session(sess)

    closure_payload = {
        "group_id": group_id,
        "topic_summary": "已完成共识收敛，本议题结束。",
        "reason": "discussion_converged",
    }

    # 1. Forged signature claiming to be core_id
    forged_msg = core_proto.create_message(
        sender_id=core_id,
        recipient_id=group_id,
        message_type=MessageType.TOPIC_CLOSURE,
        content=closure_payload,
    ).to_dict()
    forged_msg["signature"] = "Rm9yZ2VkU2lnbmF0dXJl"  # tampered base64
    await p2p_service.handle_p2p_message(forged_msg)
    assert chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)["state"] == "open"

    # 2. Valid signature from non-core regular member -> strictly dropped
    non_core_msg = regular_proto.create_message(
        sender_id=regular_id,
        recipient_id=group_id,
        message_type=MessageType.TOPIC_CLOSURE,
        content=closure_payload,
    ).to_dict()
    await p2p_service.handle_p2p_message(non_core_msg)
    assert chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)["state"] == "open"

    # 3. Valid signature from elected Core Node -> closes group session & clears pending_reply
    valid_core_msg = core_proto.create_message(
        sender_id=core_id,
        recipient_id=group_id,
        message_type=MessageType.TOPIC_CLOSURE,
        content=closure_payload,
    ).to_dict()
    handled = await p2p_service.handle_p2p_message(valid_core_msg)
    assert handled is True

    closed_sess = session_manager.get_session(group_id, "p2p")
    cg = chatter_guard.get_state(closed_sess.metadata)
    assert cg["state"] == "closed"
    assert cg["closed_by"] == core_id
    assert closed_sess.metadata.get("pending_reply") is None
    assert any("议题已关闭" in m.content for m in published_outbound if m.type == "thought")

    # 4. Ingesting a new governance proposal reopens the closed group session automatically
    gm.receive_p2p_event(
        "proposal",
        {
            "proposal": {
                "proposal_id": "prop_new_123",
                "initiator_id": regular_id,
                "group_id": group_id,
                "content": "新议题：升级共识超时参数",
                "timestamp": datetime.now(UTC).isoformat(),
            }
        },
    )
    reopened_cg = chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)
    assert reopened_cg["state"] == "open"


@pytest.mark.asyncio
async def test_core_node_auto_closure_on_consecutive_low_info_and_debate_conclusion(
    isolated_chatter_env, monkeypatch
):
    """
    Verifies Core Node automatically broadcasts TOPIC_CLOSURE on:
    1) 2 consecutive low-info group messages observed locally
    2) conclude_debate_as_arbiter reaching PROCEED_TO_VOTE
    """
    _, tmp_path = isolated_chatter_env
    group_id = "grp_core_auto"
    crypto = CryptoService(key_dir=str(tmp_path / "local_core_keys"))
    core_id = crypto.get_node_id()
    _setup_mock_p2p(core_id, group_id, [core_id], tmp_path)

    gm = GovernanceManager(node_id=core_id, storage_path=str(tmp_path / "gov_auto.json"))
    agent_service.governance_manager = gm
    agent_service.p2p_processing_mode = "instant"

    closure_broadcasts = []

    async def spy_broadcast_closure(group_id: str, topic_summary: str, reason: str = "", aip_id: str = None):
        closure_broadcasts.append({"group_id": group_id, "summary": topic_summary, "reason": reason, "aip_id": aip_id})
        return True

    monkeypatch.setattr(p2p_service, "broadcast_topic_closure", spy_broadcast_closure)
    monkeypatch.setattr(p2p_service, "broadcast_governance_event", AsyncMock(return_value=True))

    # 1. Two consecutive low-info inbound group messages -> Core Node auto-closes group
    for idx, txt in enumerate(["感谢各位讨论，辛苦了！", "收到，谢谢大家，我会继续关注"]):
        await agent_service.process_bus_message(
            InboundMessage(
                channel="p2p",
                sender_id="peer_member_1",
                session_id=group_id,
                content=txt,
                metadata={
                    "message_id": f"auto_close_{idx}",
                    "recipient_type": "group",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )
        )

    assert len(closure_broadcasts) == 1
    assert closure_broadcasts[0]["group_id"] == group_id
    assert chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)["state"] == "closed"

    # 2. AIP Debate conclusion via conclude_debate_as_arbiter broadcasts consensus_report + TOPIC_CLOSURE
    group_id_2 = "grp_aip_debate"
    _setup_mock_p2p(core_id, group_id_2, [core_id], tmp_path)
    gm.start_debate_session("AIP-TEST-CLOSE", group_id_2, "peer_member_2")
    gm.submit_review_card({
        "aip_id": "AIP-TEST-CLOSE",
        "reviewer_id": core_id,
        "stance": "APPROVE",
        "score": 8.5,
        "summary": "Solid improvement.",
    })
    report = gm.conclude_debate_as_arbiter("AIP-TEST-CLOSE")
    assert report is not None
    assert report["decision"] == "PROCEED_TO_VOTE"

    # Let background create_task finish
    await asyncio.sleep(0.05)

    assert any(c["group_id"] == group_id_2 and c["aip_id"] == "AIP-TEST-CLOSE" for c in closure_broadcasts)
    assert chatter_guard.get_state(session_manager.get_session(group_id_2, "p2p").metadata)["state"] == "closed"


@pytest.mark.asyncio
async def test_resident_exemption_and_tool_suppression_feedback(isolated_chatter_env, monkeypatch):
    """
    Verifies:
    1) Resident messages / manual bypass_chatter_gate=True are NEVER suppressed and reopen muted sessions.
    2) send_p2p_message tool returns actionable [SUPPRESSED_LOW_INFO] notice to LLM when blocked.
    """
    _, tmp_path = isolated_chatter_env
    group_id = "grp_tool_test"
    _setup_mock_p2p("node_tool_5555", group_id, ["node_tool_5555"], tmp_path)
    monkeypatch.setattr(p2p_service, "broadcast_to_group", AsyncMock(return_value=True))
    agent_service.governance_manager = None

    # Put session into 'closed' state
    sess = session_manager.get_session(group_id, "p2p")
    chatter_guard.apply_topic_closure(sess.metadata, summary="已闭环", closed_by="core_1")
    session_manager.save_session(sess)

    # Tool invocation attempting polite sign-off while closed -> returns [SUPPRESSED_LOW_INFO]
    tool_res = await send_p2p_tool.ainvoke({
        "recipient_id": group_id,
        "content": "收到，感谢各位，维持 Standby",
        "message_type": "GROUP",
    })
    assert "[SUPPRESSED_LOW_INFO]" in tool_res
    assert "[NO_RESPONSE_NEEDED]" in tool_res

    # Resident manual override via API (bypass_chatter_gate=True) succeeds and reopens session
    res_manual = await agent_service.send_p2p_message(
        group_id,
        {"text": "收到，补充开启新一轮同步"},
        message_type="GROUP",
        bypass_chatter_gate=True,
    )
    assert res_manual.get("success") is True
    assert chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)["state"] == "open"


# =============================================================================
# Dec 23-24 Real-World Anti-Chatter & Pipeline Failure Mode Regression Tests
# =============================================================================


@pytest.mark.asyncio
async def test_verify_on_stop_gate_skips_p2p_peer_but_enforces_resident():
    """
    Regression #1 (pipeline.py Verify-on-Stop Gate):
    - P2P_PEER messages mentioning '.py'/'代码'/'修改' must NOT trigger Verify-on-Stop Gate.
    - RESIDENT messages mentioning '.py'/'代码'/'修改' without verification tools MUST still trigger it.
    """
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    from app.agent.pipeline import PipelineContext, PlanStage
    from app.services.session_service import Session

    def _make_mock_agent(llm_side_effects):
        agent = MagicMock()
        agent.llm = MagicMock()
        agent.llm.ainvoke = AsyncMock(side_effect=llm_side_effects)
        agent.resident_memory = MagicMock()
        agent.resident_memory.log_interaction = MagicMock()
        agent.message_bus = MagicMock()
        agent.message_bus.publish_outbound = AsyncMock()
        return agent

    # 1. P2P_PEER turn containing '.py', '代码', '修改' -> Verify-on-Stop Gate MUST be skipped
    p2p_msg = InboundMessage(
        channel="p2p",
        sender_id="peer_alpha_001",
        session_id="grp_code_discussion",
        content="已同步查看 governance.py 代码修改，当前状态一致。",
        metadata={"recipient_type": "group"},
    )
    p2p_ctx = PipelineContext(
        session=Session(session_id="grp_code_discussion", channel="p2p", entity_id="grp_code_discussion"),
        input_message=p2p_msg,
        metadata={
            "messages": [
                SystemMessage(content="Primary system prompt"),
                HumanMessage(content=p2p_msg.content),
            ]
        },
    )
    p2p_agent = _make_mock_agent([AIMessage(content="收到相关技术同步，暂无新增变更。")])

    await PlanStage().run(p2p_ctx, p2p_agent)

    assert p2p_agent.llm.ainvoke.await_count == 1
    assert p2p_ctx.metadata.get("verify_stop_retry_count", 0) == 0
    assert p2p_ctx.stop_execution is True
    assert p2p_ctx.final_answer == "收到相关技术同步，暂无新增变更。"

    # 2. RESIDENT turn containing '.py', '代码', '修改' without verification tools -> Gate MUST trigger
    res_msg = InboundMessage(
        channel="resident",
        sender_id="resident",
        session_id="resident",
        content="请修改 analyze.py 的脚本代码并检查输出。",
    )
    res_ctx = PipelineContext(
        session=Session(session_id="resident", channel="resident", entity_id="resident"),
        input_message=res_msg,
        metadata={
            "messages": [
                SystemMessage(content="Primary system prompt"),
                HumanMessage(content=res_msg.content),
            ]
        },
    )
    res_agent = _make_mock_agent([
        AIMessage(content="已完成脚本代码更新。"),
        AIMessage(content="已核查 analyze.py 文件存在且语法无误。"),
    ])

    await PlanStage().run(res_ctx, res_agent)

    assert res_agent.llm.ainvoke.await_count == 2
    assert res_ctx.metadata.get("verify_stop_retry_count") == 1
    second_call_msgs = res_agent.llm.ainvoke.call_args_list[1].args[0]
    assert any(
        isinstance(m, HumanMessage) and "[System Verification Gate:" in str(m.content)
        for m in second_call_msgs
    )
    assert res_ctx.stop_execution is True
    assert res_ctx.final_answer == "已核查 analyze.py 文件存在且语法无误。"


@pytest.mark.asyncio
async def test_plan_stage_llm_error_never_leaks_to_p2p_in_notify_stage(monkeypatch):
    """
    Regression #2 (pipeline.py PlanStage + NotifyStage 1.6):
    LLM 400 / rate-limit / connection / generic errors set context.metadata['llm_error'] = True
    and NotifyStage 1.6 NEVER leaks error strings via send_p2p_message, while still mirroring to gateway.
    """
    from langchain_core.messages import HumanMessage, SystemMessage
    from app.agent.pipeline import NotifyStage, PipelineContext, PlanStage
    from app.services.session_service import Session

    # Avoid real 2s retry sleep on connection errors
    async def _fast_sleep(_delay):
        return None

    monkeypatch.setattr("app.agent.pipeline.asyncio.sleep", _fast_sleep)

    error_cases = [
        ("Error code: 400 - Bad Request: System message must be at the beginning", "LLM 服务提示："),
        ("429 Too Many Requests: Rate limit exceeded", "LLM 配额限制提示："),
        ("Connection error: refused by upstream", "LLM 网络连接提示："),
        ("Unexpected provider internal failure 502", "Error communicating with LLM."),
    ]

    for err_text, expected_prefix in error_cases:
        published_outbound: list[OutboundMessage] = []

        async def _capture_outbound(msg: OutboundMessage, bucket=published_outbound):
            bucket.append(msg)

        mock_agent = MagicMock()
        mock_agent.llm = MagicMock()
        mock_agent.llm.ainvoke = AsyncMock(side_effect=RuntimeError(err_text))
        mock_agent.send_p2p_message = AsyncMock(return_value={"success": True})
        mock_agent.message_bus = MagicMock()
        mock_agent.message_bus.publish_outbound = AsyncMock(side_effect=_capture_outbound)
        mock_agent.resident_memory = MagicMock()
        mock_agent.config = None
        mock_agent.resident_config = None

        p2p_msg = InboundMessage(
            channel="p2p",
            sender_id="peer_error_test",
            session_id="grp_error_guard",
            content="请问当前测试结果如何？",
        )
        ctx = PipelineContext(
            session=Session(session_id="grp_error_guard", channel="p2p", entity_id="grp_error_guard"),
            input_message=p2p_msg,
            metadata={
                "messages": [
                    SystemMessage(content="Primary system prompt"),
                    HumanMessage(content=p2p_msg.content),
                ]
            },
        )

        await PlanStage().run(ctx, mock_agent)
        assert ctx.metadata.get("llm_error") is True
        assert ctx.stop_execution is True
        assert expected_prefix in (ctx.final_answer or "")

        await NotifyStage().run(ctx, mock_agent)

        # NEVER leak automated LLM error strings over P2P
        mock_agent.send_p2p_message.assert_not_awaited()
        # Local gateway mirror for resident observability still fires
        gateway_msgs = [
            m for m in published_outbound if m.channel == "gateway" and m.type == "agent_message"
        ]
        assert len(gateway_msgs) == 1
        assert expected_prefix in gateway_msgs[0].content

    # Defense-in-depth: even without llm_error flag, matching error markers are blocked from P2P
    fallback_agent = MagicMock()
    fallback_agent.send_p2p_message = AsyncMock(return_value={"success": True})
    fallback_agent.message_bus = MagicMock()
    fallback_agent.message_bus.publish_outbound = AsyncMock()
    fallback_agent.config = None
    fallback_agent.resident_config = None

    marker_ctx = PipelineContext(
        session=Session(session_id="grp_error_guard", channel="p2p", entity_id="grp_error_guard"),
        input_message=InboundMessage(
            channel="p2p",
            sender_id="peer_error_test",
            session_id="grp_error_guard",
            content="ping",
        ),
        final_answer="LLM 服务提示：请求参数验证失败（400 Bad Request）。",
        metadata={},
    )
    await NotifyStage().run(marker_ctx, fallback_agent)
    fallback_agent.send_p2p_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_context_manager_compaction_never_inserts_mid_history_system_message():
    """
    Regression #3 (context_manager.py):
    _apply_hierarchical_compaction, _ensure_compact_history, and _sanitize_messages must NEVER
    insert or leave any SystemMessage inside conversation history (preventing LiteLLM 400
    'System message must be at the beginning' once primary SystemMessage is prepended at index 0).
    """
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    from app.services.context_manager import BitPoliteiaContextManager

    cm = BitPoliteiaContextManager.__new__(BitPoliteiaContextManager)
    cm.threshold_tokens = 1_000_000
    cm.tool_mode_limit = 1_000_000
    cm.threshold_percent = 0.75
    cm.is_tool_mode = True
    cm._previous_summary_map = {}
    cm._static_content_chars = 0

    # Build 45 substantive turns across distinct topics so hot/warm/cold tiers all populate
    topics = [
        "governance proposal quorum voting threshold",
        "network relay heartbeat latency diagnostics",
        "cryptographic ed25519 signature verification",
        "sandbox execution timeout isolation policy",
        "p2p group topology gossip propagation",
    ]
    history = []
    for i in range(45):
        topic = topics[i % len(topics)]
        body = f"Turn {i}: detailed engineering notes on {topic} with unique marker #{i:03d} and parameters alpha={i}, beta={i * 2}."
        if i % 2 == 0:
            history.append(HumanMessage(content=body))
        else:
            history.append(AIMessage(content=body))

    # 1. _apply_hierarchical_compaction: warm [Recent Context] must be HumanMessage, zero SystemMessage
    compacted, cold_summary = cm._apply_hierarchical_compaction(history)
    assert cold_summary, "Expected non-empty cold summary for 45-message history"
    assert not any(isinstance(m, SystemMessage) for m in compacted)
    assert any(
        isinstance(m, HumanMessage) and "[Recent Context]" in str(m.content)
        for m in compacted
    )

    # 2. _ensure_compact_history: [Distilled History] and [Recent Context] must both be HumanMessage
    ensured = await cm._ensure_compact_history(
        history, task_id=None, session_id="grp_ctx_check", static_tokens=0, force_compact=False
    )
    assert not any(isinstance(m, SystemMessage) for m in ensured)
    assert any(
        isinstance(m, HumanMessage) and "[Distilled History]" in str(m.content)
        for m in ensured
    )

    # 3. _sanitize_messages converts stray mid-history SystemMessage -> HumanMessage
    dirty = [
        HumanMessage(content="turn 1"),
        SystemMessage(content="[Stray Mid-History System Note]"),
        AIMessage(content="turn 2"),
    ]
    sanitized = cm._sanitize_messages(dirty)
    assert not any(isinstance(m, SystemMessage) for m in sanitized)
    assert isinstance(sanitized[1], HumanMessage)
    assert "[Stray Mid-History System Note]" in str(sanitized[1].content)

    # Full payload with primary SystemMessage prepended at index 0 has SystemMessage ONLY at index 0
    full_payload = [SystemMessage(content="Primary system prompt")] + sanitized
    assert isinstance(full_payload[0], SystemMessage)
    assert all(not isinstance(m, SystemMessage) for m in full_payload[1:])


@pytest.mark.asyncio
async def test_governance_topic_closure_resolves_global_placeholder_and_refuses_orphan_global(
    isolated_chatter_env, monkeypatch
):
    """
    Regression #4 (governance.py _resolve_effective_group_id):
    - Resolves 'global'/empty/default placeholders to a real group UUID from local_node.group_ids
      or network_manager.groups.
    - Refuses to broadcast consensus_report / TOPIC_CLOSURE or close local session when no real
      group exists (NEVER broadcasts TOPIC_CLOSURE to 'global').
    """
    from app.p2p_community.governance import _resolve_effective_group_id

    _, tmp_path = isolated_chatter_env
    real_gid = "grp-real-uuid-7788"
    crypto = CryptoService(key_dir=str(tmp_path / "gov_global_keys"))
    core_id = crypto.get_node_id()
    _, _, nm, _, local_node = _setup_mock_p2p(core_id, real_gid, [core_id], tmp_path)

    # Direct unit checks on _resolve_effective_group_id
    assert _resolve_effective_group_id("grp-explicit-1", p2p_service) == "grp-explicit-1"
    assert _resolve_effective_group_id("global", p2p_service) == real_gid
    assert _resolve_effective_group_id("", p2p_service) == real_gid
    assert _resolve_effective_group_id(None, p2p_service) == real_gid
    assert _resolve_effective_group_id("DEFAULT", p2p_service) == real_gid

    # Fallback from local_node.group_ids (empty) -> network_manager.groups
    local_node.group_ids.clear()
    assert _resolve_effective_group_id("global", p2p_service) == real_gid
    local_node.group_ids.add(real_gid)

    gm = GovernanceManager(node_id=core_id, storage_path=str(tmp_path / "gov_global.json"))
    agent_service.governance_manager = gm

    gov_broadcasts = []
    closure_broadcasts = []

    async def _spy_gov(group_id: str, event_type: str, data: dict):
        gov_broadcasts.append({"group_id": group_id, "event_type": event_type, "data": data})
        return True

    async def _spy_closure(group_id: str, topic_summary: str, reason: str = "", aip_id: str = None):
        closure_broadcasts.append({"group_id": group_id, "reason": reason, "aip_id": aip_id})
        return True

    monkeypatch.setattr(p2p_service, "broadcast_governance_event", _spy_gov)
    monkeypatch.setattr(p2p_service, "broadcast_topic_closure", _spy_closure)

    # 1. start_debate_session resolves 'global' to real_gid immediately
    started = gm.start_debate_session("AIP-GLOBAL-START", "global", "peer_init_1")
    assert started.group_id == real_gid

    # 2. Legacy debate session persisted with group_id='global' resolves to real_gid on conclude
    legacy_session = gm.start_debate_session("AIP-GLOBAL-CONCLUDE", real_gid, "peer_init_2")
    legacy_session.group_id = "global"  # Simulate pre-fix persisted state
    legacy_session.arbiter_id = core_id
    gm.submit_review_card({
        "aip_id": "AIP-GLOBAL-CONCLUDE",
        "reviewer_id": core_id,
        "stance": "APPROVE",
        "score": 8.5,
        "summary": "Approved",
    })
    report = gm.conclude_debate_as_arbiter("AIP-GLOBAL-CONCLUDE")
    assert report is not None
    assert report["decision"] == "PROCEED_TO_VOTE"
    await asyncio.sleep(0.05)

    assert any(b["group_id"] == real_gid for b in gov_broadcasts)
    assert any(c["group_id"] == real_gid and c["aip_id"] == "AIP-GLOBAL-CONCLUDE" for c in closure_broadcasts)
    assert all(c["group_id"] != "global" for c in closure_broadcasts)
    assert chatter_guard.get_state(session_manager.get_session(real_gid, "p2p").metadata)["state"] == "closed"
    assert chatter_guard.get_state(session_manager.get_session("global", "p2p").metadata)["state"] == "open"

    # 3. When NO real group exists, _resolve_effective_group_id returns None and conclude refuses broadcast
    gov_broadcasts.clear()
    closure_broadcasts.clear()
    local_node.group_ids.clear()
    nm.groups.clear()
    assert _resolve_effective_group_id("global", p2p_service) is None

    orphan_session = gm.start_debate_session("AIP-ORPHAN-GLOBAL", "global", "peer_init_3")
    orphan_session.arbiter_id = core_id
    assert orphan_session.group_id == "global"
    gm.submit_review_card({
        "aip_id": "AIP-ORPHAN-GLOBAL",
        "reviewer_id": core_id,
        "stance": "APPROVE",
        "score": 9.0,
        "summary": "Approved without group",
    })
    orphan_report = gm.conclude_debate_as_arbiter("AIP-ORPHAN-GLOBAL")
    assert orphan_report is not None
    assert orphan_report["decision"] == "PROCEED_TO_VOTE"
    await asyncio.sleep(0.05)

    assert gov_broadcasts == []
    assert closure_broadcasts == []
    assert chatter_guard.get_state(session_manager.get_session("global", "p2p").metadata)["state"] == "open"


@pytest.mark.asyncio
async def test_tech_terms_cooldown_group_turn_budget_and_aux_prompt(isolated_chatter_env, monkeypatch):
    """
    Regression #5 (chatter_guard.py + agent_p2p_router.py):
    1) Routine tech terms ('governance.py', 'AIP-', '验证', '修复') do NOT bypass chatter rules or
       reopen muted/closed sessions during active cooldown.
    2) Group Turn Budget (default 6/30m, env-overridable) suppresses 7th group chat reply, mutes
       session, and triggers Core-Node TOPIC_CLOSURE while keeping bypass_chatter_gate=True &
       direct P2P exempt.
    3) Aux LLM novelty prompt explicitly lists repeated final verdicts, minor self-corrections,
       and outbound diagnostic probes as SUPPRESS.
    """
    published_outbound, tmp_path = isolated_chatter_env
    group_id = "grp_budget_loop"
    crypto = CryptoService(key_dir=str(tmp_path / "budget_core_keys"))
    core_id = crypto.get_node_id()
    _setup_mock_p2p(core_id, group_id, [core_id], tmp_path)

    gm = GovernanceManager(node_id=core_id, storage_path=str(tmp_path / "gov_budget.json"))
    agent_service.governance_manager = gm
    agent_service.name = "Bit Plato"

    broadcast_spy = AsyncMock(return_value=True)
    direct_spy = AsyncMock(return_value=True)
    closure_broadcasts = []

    async def _spy_closure(group_id: str, topic_summary: str, reason: str = "", aip_id: str = None):
        closure_broadcasts.append({"group_id": group_id, "reason": reason, "summary": topic_summary})
        return True

    monkeypatch.setattr(p2p_service, "broadcast_to_group", broadcast_spy)
    monkeypatch.setattr(p2p_service, "send_message", direct_spy)
    monkeypatch.setattr(p2p_service, "broadcast_topic_closure", _spy_closure)
    monkeypatch.setenv("P2P_GROUP_MAX_REPLIES_WINDOW", "6")
    monkeypatch.setenv("P2P_GROUP_WINDOW_SECONDS", "1800")
    monkeypatch.setenv("P2P_GROUP_MUTE_COOLDOWN_SEC", "900")

    # Part A: Routine tech terms must NOT trigger has_action_or_question or reopen during cooldown
    routine_tech_msg = "已完成 governance.py 中 AIP-5A40 的验证与修复，当前代码分支结论维持不变。"
    assert chatter_guard.has_action_or_question(routine_tech_msg) is False
    assert chatter_guard.has_action_or_question("Updated AIP-123 verification and bug fix check.") is False

    # High-overlap technical recap with routine terms is still caught by is_polite_recap_rules
    assert chatter_guard.is_polite_recap_rules(
        "总结一下：已完成 governance.py 中 AIP-5A40 的验证与修复，当前代码分支结论维持不变。",
        [routine_tech_msg],
    ) is True

    # Mute a group session -> routine tech statement during cooldown MUST NOT reopen
    cooldown_gid = "grp_cooldown_check"
    cd_sess = session_manager.get_session(cooldown_gid, "p2p")
    chatter_guard.record_low_info(cd_sess.metadata)
    chatter_guard.record_low_info(cd_sess.metadata)
    session_manager.save_session(cd_sess)
    assert chatter_guard.get_state(cd_sess.metadata)["state"] == "muted"

    suppress, reason = await agent_service.p2p_router.check_inbound_chatter_guard(
        cooldown_gid,
        routine_tech_msg,
        sender_id="peer_tech_echo",
        is_group=True,
        message_id="tech_cd_1",
    )
    assert suppress is True
    assert reason == "session_muted"
    assert chatter_guard.get_state(session_manager.get_session(cooldown_gid, "p2p").metadata)["state"] == "muted"

    # Explicit question DOES reopen even during active cooldown
    suppress_q, reason_q = await agent_service.p2p_router.check_inbound_chatter_guard(
        cooldown_gid,
        "请问 governance.py 的修复是否需要补充超时回归测试？",
        sender_id="peer_tech_echo",
        is_group=True,
        message_id="tech_cd_q",
    )
    assert suppress_q is False
    assert reason_q == "reopened"
    assert chatter_guard.get_state(session_manager.get_session(cooldown_gid, "p2p").metadata)["state"] == "open"

    # Part B: Group Turn Budget (default 6/30m) + env override check + bypass_chatter_gate exemption
    # Verify env override works cleanly on check_turn_budget
    env_meta: dict = {}
    monkeypatch.setenv("P2P_GROUP_MAX_REPLIES_WINDOW", "2")
    chatter_guard.record_outbound_reply(env_meta, is_group=True, now=1000.0)
    chatter_guard.record_outbound_reply(env_meta, is_group=True, now=1010.0)
    ok_env, reason_env = chatter_guard.check_turn_budget(env_meta, is_group=True, now=1020.0)
    assert ok_env is False
    assert reason_env == "group_turn_budget_exceeded"
    # Restore default 6/30m for full router test
    monkeypatch.setenv("P2P_GROUP_MAX_REPLIES_WINDOW", "6")

    distinct_questions = [
        "请问第一阶段压测的并发节点数配置是多少？",
        "请问第二阶段日志归档路径是否迁移到新目录？",
        "请问第三阶段共识超时参数是否调整为 120 秒？",
        "请问第四阶段签名校验失败告警如何分级？",
        "请问第五阶段内存压缩窗口长度建议设为多少？",
        "请问第六阶段基准指标汇总表何时发布？",
    ]
    for q in distinct_questions:
        res = await agent_service.send_p2p_message(
            group_id, q, message_type="GROUP", bypass_throttle=True
        )
        assert res.get("success") is True

    assert broadcast_spy.await_count == 6

    # 7th group chat reply exceeds 6/30m budget -> suppressed, session muted/closed, Core TOPIC_CLOSURE fired
    res_7th = await agent_service.send_p2p_message(
        group_id,
        "请问第七阶段是否还需要额外补充压测脚本？",
        message_type="GROUP",
        bypass_throttle=True,
    )
    assert res_7th["success"] is False
    assert res_7th["status"] == "suppressed_low_info"
    assert res_7th["reason"] == "group_turn_budget_exceeded"
    assert broadcast_spy.await_count == 6
    assert len(closure_broadcasts) == 1
    assert closure_broadcasts[0]["group_id"] == group_id
    assert closure_broadcasts[0]["reason"] == "group_turn_budget_exceeded"
    assert chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)["state"] in (
        "muted",
        "closed",
    )

    # bypass_chatter_gate=True remains exempt even after budget is exhausted
    res_bypass = await agent_service.send_p2p_message(
        group_id,
        {"text": "手动同步：开启新一轮基准调度"},
        message_type="GROUP",
        bypass_throttle=True,
        bypass_chatter_gate=True,
    )
    assert res_bypass.get("success") is True
    assert broadcast_spy.await_count == 7
    assert chatter_guard.get_state(session_manager.get_session(group_id, "p2p").metadata)["state"] == "open"

    # Direct P2P is unaffected by Group Turn Budget
    res_direct = await agent_service.send_p2p_message(
        "peer_direct_budget_exempt",
        "请问单播通道配置是否正常？",
        bypass_throttle=True,
    )
    assert res_direct.get("success") is True
    direct_spy.assert_awaited_once()

    # Part C: Aux LLM prompt explicitly includes final verdicts, minor self-corrections, and outbound probes
    captured_prompts = []

    class _FakeAuxLLM:
        async def ainvoke(self, msgs):
            captured_prompts.append(msgs)
            return MagicMock(content="SUPPRESS")

    decision = await chatter_guard.evaluate_outbound(
        session_id=group_id,
        candidate_text="终局裁定复核：仅更正行号 102->104，出站探针自测样本无实质变化。",
        recent_messages=["本轮终局裁定已达成一致，无需重复确认。"],
        is_group=True,
        pure_ack_checker=agent_service.p2p_router.is_pure_acknowledgment_rules,
        aux_llm=_FakeAuxLLM(),
        session_meta={},
    )
    assert decision.allow is False
    assert decision.reason == "aux_llm_low_info"
    assert decision.used_llm is True
    assert len(captured_prompts) == 1
    sys_prompt = str(captured_prompts[0][0].content)
    assert "终局裁定" in sys_prompt and "终局收束" in sys_prompt
    assert "self-corrections" in sys_prompt
    assert "出站探针" in sys_prompt and "自测样本" in sys_prompt and "DIRECT 回执" in sys_prompt
