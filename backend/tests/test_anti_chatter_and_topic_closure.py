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

    # Strictly disable auxiliary LLM so zero real LLM calls occur in this suite
    monkeypatch.setattr(agent_service, "_get_auxiliary_llm", lambda max_tokens=20: None)
    monkeypatch.setattr(agent_service, "_save_system_state", lambda: None)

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
