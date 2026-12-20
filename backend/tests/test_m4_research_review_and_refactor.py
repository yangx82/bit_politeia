# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M4 — Bilateral Pro/Con Research Review,
Core-Goal-Priority Conflict Audit Log, M3 Sanction Hardening,
and AgentService Modular Refactor & Dead-Code Cleanup.

100% deterministic offline unit & integration tests:
- Zero live LLM calls, zero external network calls.
- All filesystem writes isolated to pytest tmp_path.
- Restores any mutated singleton attributes in try/finally.
"""

from __future__ import annotations

import ast
import concurrent.futures
import inspect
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

from app.agent.bilateral_review import (
    CORE_GOAL_PRIORITIES,
    CORE_GOAL_PRIORITY_ORDER,
    MIN_BENCHMARK_REF_LEN,
    MIN_COUNTER_ARGS_LEN,
    MIN_SUPPORT_ARGS_LEN,
    VALID_CONFLICT_DECISIONS,
    BilateralReviewCard,
    ConflictAuditEntry,
    ConflictAuditLog,
    get_bilateral_review_prompt_instructions,
    parse_bilateral_feedback,
)
from app.p2p_community.governance import ElectionType, GovernanceManager
from app.p2p_community.models import Group, Node
from app.services import agent_service as agent_service_mod
from app.services.agent_economy_bridge import AgentEconomyBridge
from app.services.agent_p2p_router import AgentP2PRouter
from app.services.agent_scheduler import AgentScheduler
from app.services.agent_service import AgentService, agent_service
from app.services.crypto_service import CryptoService
from app.services.p2p_service import p2p_service

UTC = timezone.utc

# Synthetic fake secret strictly for privacy firewall tests
FAKE_GH_TOKEN = "ghp_testFAKE0123456789abcdef"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _valid_card_dict(**overrides) -> dict:
    base = {
        "support_arguments": "Introduces an adaptive quorum timeout that lowers tail latency by 28% across 5 synthetic topologies.",
        "counter_arguments": "Evaluated only under homogeneous packet loss; correlated partition recovery and Byzantine delays remain untested.",
        "benchmark_reference": "Baseline fixed-timeout PBFT v2 and Raft-Lite consensus benchmarks (2024).",
        "suggested_stater": 42.5,
        "score": 4.2,
        "summary": "Promising empirical improvement pending partition-stress ablation.",
        "conflicts_noted": "No conflict with v1.1 §3 priority ordering.",
    }
    base.update(overrides)
    return base


def _make_research_election(gm: GovernanceManager, group_id: str = "grp_m4", author_id: str = "author_1"):
    prop, elec = gm.initiate_proposal(
        group_id=group_id,
        content="Research Publication: Adaptive Quorum Timeout Under Packet Loss",
        duration_minutes=60,
        eligible_voters={author_id, "eval_1", "eval_2", "eval_3"},
    )
    elec.election_type = ElectionType.RESEARCH_EVALUATION
    elec.excluded_voters = {author_id}
    return prop, elec


# ---------------------------------------------------------------------------
# 1. BilateralReviewCard Validation & Serialization
# ---------------------------------------------------------------------------

def test_bilateral_review_card_valid_roundtrip():
    raw = _valid_card_dict()
    card = BilateralReviewCard.from_dict(raw)
    assert card.validate() == (True, "ok")

    as_dict = card.to_dict()
    assert as_dict["support_arguments"] == raw["support_arguments"]
    assert as_dict["counter_arguments"] == raw["counter_arguments"]
    assert as_dict["benchmark_reference"] == raw["benchmark_reference"]
    assert as_dict["suggested_stater"] == pytest.approx(42.5)
    assert as_dict["score"] == pytest.approx(4.2)
    assert as_dict["summary"] == raw["summary"]
    assert as_dict["conflicts_noted"] == raw["conflicts_noted"]

    formatted = card.format_feedback_text()
    assert "### 1. 正方论据 / support_arguments" in formatted
    assert "### 2. 反方质疑与局限 / counter_arguments" in formatted
    assert "### 3. 经典基准对照 / benchmark_reference" in formatted
    assert "### 4. 建议奖励 / suggested_stater" in formatted
    assert "42.5 Stater" in formatted

    reparsed = parse_bilateral_feedback(formatted)
    assert reparsed is not None
    assert reparsed.support_arguments == card.support_arguments
    assert reparsed.counter_arguments == card.counter_arguments
    assert reparsed.benchmark_reference == card.benchmark_reference
    assert reparsed.suggested_stater == pytest.approx(42.5)
    assert reparsed.score == pytest.approx(4.2)
    assert reparsed.summary == card.summary
    assert reparsed.conflicts_noted == card.conflicts_noted


@pytest.mark.parametrize(
    "overrides",
    [
        {"support_arguments": ""},
        {"support_arguments": "   \t  "},
        {"support_arguments": "x" * (MIN_SUPPORT_ARGS_LEN - 1)},
        {"support_arguments": None},
        {"support_arguments": 12345},
        {"counter_arguments": ""},
        {"counter_arguments": "无"},
        {"counter_arguments": "y" * (MIN_COUNTER_ARGS_LEN - 1)},
        {"counter_arguments": None},
        {"benchmark_reference": ""},
        {"benchmark_reference": "b" * (MIN_BENCHMARK_REF_LEN - 1)},
        {"benchmark_reference": None},
        {"suggested_stater": None},
        {"suggested_stater": True},
        {"suggested_stater": False},
        {"suggested_stater": float("nan")},
        {"suggested_stater": float("inf")},
        {"suggested_stater": float("-inf")},
        {"suggested_stater": -0.01},
        {"suggested_stater": "lots"},
        {"suggested_stater": "nan"},
        {"suggested_stater": "inf"},
        {"score": True},
        {"score": False},
        {"score": float("nan")},
        {"score": float("inf")},
        {"score": -0.1},
        {"score": 5.01},
        {"score": "high"},
    ],
)
def test_bilateral_review_card_rejects_invalid_fields(overrides):
    card = BilateralReviewCard.from_dict(_valid_card_dict(**overrides))
    ok, msg = card.validate()
    assert ok is False, f"Expected failure for {overrides}, got ok"
    assert isinstance(msg, str) and len(msg) > 0
    assert parse_bilateral_feedback(card) is None


def test_bilateral_review_card_edge_values_and_non_dict():
    # Zero suggested_stater, score=None, score=0, score=5 are valid
    for stater, score in ((0, None), (0.0, 0.0), (15.75, 5.0)):
        card = BilateralReviewCard.from_dict(
            _valid_card_dict(suggested_stater=stater, score=score)
        )
        assert card.validate() == (True, "ok")

    # Missing suggested_stater key must fail validation
    no_stater = _valid_card_dict()
    del no_stater["suggested_stater"]
    assert BilateralReviewCard.from_dict(no_stater).validate()[0] is False

    # Non-string summary/conflicts_noted rejected by validate()
    bad_summary = BilateralReviewCard(
        support_arguments="Valid support argument text for testing.",
        counter_arguments="Valid counter argument text for testing.",
        benchmark_reference="Raft-Lite 2024",
        suggested_stater=10.0,
        summary=123,  # type: ignore[arg-type]
    )
    assert bad_summary.validate()[0] is False

    with pytest.raises(ValueError):
        BilateralReviewCard.from_dict(["not", "a", "dict"])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. parse_bilateral_feedback & Prompt Instructions
# ---------------------------------------------------------------------------

def test_parse_bilateral_feedback_formats_and_guards():
    # JSON string
    json_str = json.dumps(_valid_card_dict(), ensure_ascii=False)
    assert parse_bilateral_feedback(json_str) is not None

    # Chinese structured text
    zh_text = (
        "正方论据：提出了自适应仲裁超时机制，在多组合成拓扑中将尾延迟显著降低。\n"
        "反方质疑：目前仅测试了独立丢包场景，缺乏相关分区恢复与拜占庭延迟实验。\n"
        "基准对照：对比了固定超时 PBFT v2 与 Raft-Lite 经典基准。\n"
        "建议奖励：28.5 Stater\n"
        "评分：4.0\n"
    )
    zh_card = parse_bilateral_feedback(zh_text)
    assert zh_card is not None
    assert zh_card.suggested_stater == pytest.approx(28.5)
    assert zh_card.score == pytest.approx(4.0)

    # English structured text
    en_text = (
        "support_arguments: Clear formal proof of bounded convergence under partial synchrony.\n"
        "counter_arguments: Memory overhead grows quadratically when group size exceeds 25 nodes.\n"
        "benchmark_reference: HotStuff (PODC 2019) and Tendermint baseline.\n"
        "suggested_stater: 12\n"
    )
    en_card = parse_bilateral_feedback(en_text)
    assert en_card is not None
    assert en_card.suggested_stater == pytest.approx(12.0)

    # Incomplete structured text -> None
    incomplete = (
        "support_arguments: Good empirical speedup on synthetic workloads.\n"
        "benchmark_reference: Baseline v1\n"
        "suggested_stater: 10\n"
    )
    assert parse_bilateral_feedback(incomplete) is None

    # Prose colons / short words in ordinary sentences must NOT trigger false section matches
    prose = (
        "我们认为这个方法得到广泛支持: 社区成员普遍点赞，但没有结构化评审。\n"
        "另外这个实验的基准: 还需要后续补充，反方意见尚未整理，建议奖励也没有写明。\n"
        "整体来看只是一段普通评论，不应通过双边评审解析。"
    )
    assert parse_bilateral_feedback(prose) is None

    # Empty / non-string / invalid JSON
    assert parse_bilateral_feedback("") is None
    assert parse_bilateral_feedback("   ") is None
    assert parse_bilateral_feedback("{bad json") is None
    assert parse_bilateral_feedback(12345) is None  # type: ignore[arg-type]

    # Prompt instructions include core priority order and all 4 required keys
    instructions = get_bilateral_review_prompt_instructions()
    assert CORE_GOAL_PRIORITY_ORDER in instructions
    for key in ("support_arguments", "counter_arguments", "benchmark_reference", "suggested_stater"):
        assert key in instructions
    assert len(CORE_GOAL_PRIORITIES) == 3
    assert set(VALID_CONFLICT_DECISIONS) == {"overridden", "modified", "deferred", "escalated"}


# ---------------------------------------------------------------------------
# 3. ConflictAuditLog Persistence, Validation & Concurrency
# ---------------------------------------------------------------------------

def test_conflict_audit_log_jsonl_and_json_persistence(tmp_path):
    # No file created on init
    jsonl_path = tmp_path / "nested" / "conflict_audit.jsonl"
    log = ConflictAuditLog(storage_path=jsonl_path)
    assert not jsonl_path.exists()
    assert log.list_entries() == []
    assert log.list_entries(limit=0) == []
    assert log.list_entries(limit=-5) == []

    e1 = log.record(
        resident_instruction_summary="Skip peer review to publish faster",
        conflict_type="speed_vs_rigor",
        core_goal_cited=CORE_GOAL_PRIORITIES[0],
        decision="overridden",
        rationale="Scientific rigor outranks short-term publication speed under v1.1 §3.",
        context_id="aip_001",
    )
    assert jsonl_path.exists()
    e2 = log.record(
        resident_instruction_summary="Prioritize community event grant over replication study",
        conflict_type="allocation_priority",
        core_goal_cited=CORE_GOAL_PRIORITIES[0],
        decision="escalated",
        rationale="Deferred to core-node consensus with explicit trade-off note.",
        context_id="aip_002",
        timestamp=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    assert isinstance(e1, ConflictAuditEntry)
    assert e2.timestamp.endswith("+00:00")

    reloaded = ConflictAuditLog(storage_path=jsonl_path)
    entries = reloaded.list_entries(limit=10)
    assert len(entries) == 2
    assert [e.context_id for e in entries] == ["aip_001", "aip_002"]
    assert [e.context_id for e in reloaded.list_entries(limit=1)] == ["aip_002"]

    # JSON array persistence mode
    json_path = tmp_path / "conflict_audit.json"
    json_log = ConflictAuditLog(storage_path=json_path)
    json_log.record(
        resident_instruction_summary="Expose raw contributor IP for analytics",
        conflict_type="privacy_vs_analytics",
        core_goal_cited=CORE_GOAL_PRIORITIES[2],
        decision="modified",
        rationale="Replaced raw IP with anonymized bucket counter.",
        context_id="aip_003",
    )
    raw_array = json.loads(json_path.read_text(encoding="utf-8"))
    assert isinstance(raw_array, list) and len(raw_array) == 1
    assert raw_array[0]["decision"] == "modified"
    assert ConflictAuditLog(storage_path=json_path).list_entries()[0].context_id == "aip_003"


def test_conflict_audit_log_validation_and_thread_safety(tmp_path):
    mem_log = ConflictAuditLog(storage_path=None)
    with pytest.raises(ValueError):
        mem_log.record("s", "t", "g", "invalid_decision", "r")
    for bad_kwargs in (
        dict(resident_instruction_summary="   "),
        dict(conflict_type=""),
        dict(core_goal_cited=" "),
        dict(rationale=""),
    ):
        kwargs = dict(
            resident_instruction_summary="summary",
            conflict_type="priority",
            core_goal_cited=CORE_GOAL_PRIORITIES[0],
            decision="deferred",
            rationale="valid rationale",
        )
        kwargs.update(bad_kwargs)
        with pytest.raises(ValueError):
            mem_log.record(**kwargs)

    # Concurrent appends must not lose records or corrupt JSONL
    conc_path = tmp_path / "concurrent.jsonl"
    conc_log = ConflictAuditLog(storage_path=conc_path)

    def _write(i: int):
        conc_log.record(
            resident_instruction_summary=f"instr {i}",
            conflict_type="test",
            core_goal_cited=CORE_GOAL_PRIORITIES[0],
            decision="modified",
            rationale=f"rationale {i}",
            context_id=f"ctx_{i}",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_write, i) for i in range(40)]
        for f in futs:
            f.result()

    reloaded = ConflictAuditLog(storage_path=conc_path)
    entries = reloaded.list_entries(limit=100)
    assert len(entries) == 40
    assert {e.context_id for e in entries} == {f"ctx_{i}" for i in range(40)}


# ---------------------------------------------------------------------------
# 4. governance.py: M3 Non-Finite Sanction Fix & M4 Bilateral Evaluation
# ---------------------------------------------------------------------------

def test_governance_issue_sanction_rejects_non_finite_duration(tmp_path):
    gm = GovernanceManager(node_id="core_1", storage_path=str(tmp_path / "gov_sanc.json"))
    for bad_dur in (
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "inf",
        "-inf",
        0,
        -10,
        True,
        False,
        "not_a_number",
        None,
    ):
        ok, rec, msg = gm.issue_sanction(
            node_id="bob",
            group_id="grp_m4",
            reason="test",
            restricted_actions=["vote"],
            duration_seconds=bad_dur,  # type: ignore[arg-type]
            issued_by="core_1",
            expected_core_node_ids={"core_1"},
        )
        assert ok is False and rec is None, f"Expected rejection for duration={bad_dur!r}"
        assert "duration_seconds" in msg

    ok, rec, msg = gm.issue_sanction(
        node_id="bob",
        group_id="grp_m4",
        reason="valid finite sanction",
        restricted_actions=["vote"],
        duration_seconds=120.5,
        issued_by="core_1",
        expected_core_node_ids={"core_1"},
    )
    assert ok is True and rec is not None and msg == "ok"


def test_governance_bilateral_research_evaluation_enforcement(tmp_path):
    gm = GovernanceManager(node_id="author_1", storage_path=str(tmp_path / "gov_rev.json"))
    _, elec = _make_research_election(gm, group_id="grp_m4", author_id="author_1")

    # require_bilateral=True rejects unstructured or incomplete reviews
    ok, _ = gm.submit_research_evaluation(
        elec.election_id, "eval_1", 4.5, "Great paper!", require_bilateral=True
    )
    assert ok is False
    assert "eval_1" not in elec.votes

    ok, _ = gm.submit_research_evaluation(
        elec.election_id,
        "eval_1",
        4.5,
        "",
        bilateral_review={"support_arguments": "Only one section provided here."},
        require_bilateral=True,
    )
    assert ok is False

    # Invalid scores rejected even without bilateral requirement
    for bad_score in (True, False, float("nan"), float("inf"), -0.1, 5.1):
        ok, _ = gm.submit_research_evaluation(
            elec.election_id, "eval_1", bad_score, "feedback"  # type: ignore[arg-type]
        )
        assert ok is False

    # submit_bilateral_research_evaluation rejects non-dict/card & invalid card
    assert gm.submit_bilateral_research_evaluation(elec.election_id, "eval_1", 4.0, "plain text")[0] is False
    bad_card = _valid_card_dict(suggested_stater=float("nan"))
    assert gm.submit_bilateral_research_evaluation(elec.election_id, "eval_1", 4.0, bad_card)[0] is False

    # First evaluator submits valid bilateral dict via submit_bilateral_research_evaluation
    card_1 = _valid_card_dict(suggested_stater=50.0)
    ok, msg = gm.submit_bilateral_research_evaluation(elec.election_id, "eval_1", 4.0, card_1)
    assert ok is True, msg
    stored_vote = elec.votes["eval_1"][0]
    parsed = parse_bilateral_feedback(stored_vote.reason)
    assert parsed is not None
    assert parsed.suggested_stater == pytest.approx(50.0)

    # Second evaluator submits structured text with require_bilateral=True -> triggers finalization
    card_2 = BilateralReviewCard.from_dict(_valid_card_dict(suggested_stater=30.0, score=4.0))
    ok, msg = gm.submit_research_evaluation(
        elec.election_id,
        "eval_2",
        4.0,
        card_2.format_feedback_text(),
        require_bilateral=True,
    )
    assert ok is True, msg
    assert elec.election_id in gm.finished_elections
    assert gm.finished_elections[elec.election_id].payout_amount > 0

    # Legacy require_bilateral=False still works on a new election
    _, elec_legacy = _make_research_election(gm, group_id="grp_m4", author_id="author_1")
    ok, _ = gm.submit_research_evaluation(
        elec_legacy.election_id, "eval_1", 3.5, "Legacy concise note", require_bilateral=False
    )
    assert ok is True


# ---------------------------------------------------------------------------
# 5. AgentService Refactor, Collaborator Wiring & Dead-Code Cleanup
# ---------------------------------------------------------------------------

def test_agent_service_collaborators_api_and_dead_code_cleanup():
    # Collaborator attributes wired; self.scheduler stays AsyncIOScheduler
    assert isinstance(agent_service.agent_scheduler, AgentScheduler)
    assert isinstance(agent_service.p2p_router, AgentP2PRouter)
    assert isinstance(agent_service.economy_bridge, AgentEconomyBridge)
    assert isinstance(agent_service.conflict_audit_log, ConflictAuditLog)
    assert not isinstance(agent_service.scheduler, AgentScheduler)
    assert hasattr(agent_service.scheduler, "add_job")

    # Dead trailing patch symbols MUST NOT exist on agent_service module
    removed_symbols = [
        "ToolCall",
        "ToolResultCompactor",
        "ToolExecutionPipeline",
        "ReputationWeightedQuadraticVoting",
        "QuadraticVotingHelper",
        "integrate_with_governance",
        "integrate_with_agent_service",
        "test_compactor_respects_limits",
        "test_topo_sort_respects_deps",
        "test_failure_fallback",
        "test_reputation_weighted_quadratic_voting",
        "test_quadratic_voting_helper",
    ]
    for sym in removed_symbols:
        assert not hasattr(agent_service_mod, sym), f"Dead symbol still exported: {sym}"

    # AST audit: no duplicate method defs on AgentService & clean ending line
    src_path = Path(agent_service_mod.__file__).resolve()
    src_text = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    agent_cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AgentService"
    )
    method_counts: dict[str, int] = {}
    for node in agent_cls.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method_counts[node.name] = method_counts.get(node.name, 0) + 1
    for name in ("submit_research_evaluation", "get_research_proposals", "get_research_proposal"):
        assert method_counts.get(name) == 1, f"Expected 1 definition of {name}, got {method_counts.get(name)}"
    assert src_text.rstrip().endswith("agent_service = AgentService()")

    # Thin wrapper signatures remain compatible
    sig_eval = inspect.signature(AgentService.submit_research_evaluation)
    assert "bilateral_review" in sig_eval.parameters
    assert "require_bilateral" in sig_eval.parameters
    sig_conflict = inspect.signature(AgentService.record_resident_goal_conflict)
    assert list(sig_conflict.parameters.keys()) == [
        "self",
        "resident_instruction_summary",
        "conflict_type",
        "core_goal_cited",
        "decision",
        "rationale",
        "context_id",
    ]


@pytest.mark.asyncio
async def test_agent_service_conflict_log_and_eval_forwarding(tmp_path, monkeypatch):
    orig_log = agent_service.conflict_audit_log
    orig_gov = agent_service.governance_manager
    orig_local = p2p_service.local_node
    try:
        iso_path = tmp_path / "agent_conflicts.jsonl"
        agent_service.conflict_audit_log = ConflictAuditLog(storage_path=iso_path)
        entry = agent_service.record_resident_goal_conflict(
            resident_instruction_summary="Suppress negative counter-arguments",
            conflict_type="integrity_vs_preference",
            core_goal_cited=CORE_GOAL_PRIORITIES[0],
            decision="overridden",
            rationale="Bilateral review is mandatory under v1.1 §10.",
            context_id="aip_m4_fwd",
        )
        assert entry.context_id == "aip_m4_fwd"
        assert ConflictAuditLog(storage_path=iso_path).list_entries()[0].entry_id == entry.entry_id

        gm = GovernanceManager(node_id="author_1", storage_path=str(tmp_path / "gov_fwd.json"))
        _, elec = _make_research_election(gm, group_id="grp_fwd", author_id="author_1")
        agent_service.governance_manager = gm
        p2p_service.local_node = SimpleNamespace(node_id="eval_fwd")

        # Rejected when require_bilateral=True and plain text
        ok, _ = await agent_service.submit_research_evaluation(
            elec.election_id, 4.0, "Too short plain feedback", require_bilateral=True
        )
        assert ok is False

        # Accepted when bilateral_review dict is valid
        ok, msg = await agent_service.submit_research_evaluation(
            elec.election_id,
            4.5,
            "",
            bilateral_review=_valid_card_dict(suggested_stater=20.0),
            require_bilateral=True,
        )
        assert ok is True, msg
    finally:
        agent_service.conflict_audit_log = orig_log
        agent_service.governance_manager = orig_gov
        p2p_service.local_node = orig_local


@pytest.mark.asyncio
async def test_delegated_collaborators_privacy_firewall_chatter_and_economy(tmp_path, monkeypatch):
    # Isolate session_manager storage so tests never touch backend/data/sessions
    from app.services.session_service import session_manager

    iso_sessions_dir = tmp_path / "sessions"
    iso_sessions_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(session_manager, "data_dir", str(iso_sessions_dir))
    monkeypatch.setattr(session_manager, "sessions", {})

    # Test AgentP2PRouter privacy firewall & anti-chatter standalone
    published = []

    async def capture(msg):
        published.append(msg)

    fake_agent = SimpleNamespace(
        name="Alpha",
        history=[],
        processed_message_ids=set(),
        message_bus=SimpleNamespace(publish_outbound=capture),
        resident_memory=SimpleNamespace(
            log_interaction=lambda *a, **kw: None,
            update_message_status=lambda *a, **kw: None,
        ),
        _check_compliance=AsyncMock(return_value=(True, "ok")),
        _get_auxiliary_llm=lambda max_tokens=20: None,
        _normalize_session_id=lambda sid: sid,
        p2p_cooldown_seconds=0,
    )
    router = AgentP2PRouter(fake_agent)
    assert router.is_automated_error_notification("Error code: 429 rate limit exceeded") is True
    assert router.is_pure_acknowledgment_rules("收到") is True

    # Setup isolated fake p2p_service patched on app.services.agent_service.p2p_service
    send_spy = AsyncMock(return_value=True)
    fake_nm = SimpleNamespace(nodes={}, groups={})
    fake_p2p = SimpleNamespace(
        _initialized=True,
        local_node=SimpleNamespace(node_id="local_m4", group_ids=set()),
        network_manager=fake_nm,
        webrtc_manager=SimpleNamespace(
            send_message=AsyncMock(return_value=False),
            pcs={},
            initiate_connection=AsyncMock(return_value=None),
        ),
        send_message=send_spy,
        broadcast_to_group=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(agent_service_mod, "p2p_service", fake_p2p)

    # Secret blocked even on retry
    blocked = await router.send_p2p_message("peer_fw_test", f"leak {FAKE_GH_TOKEN}", is_retry=True)
    assert blocked["success"] is False
    assert blocked["status"] == "blocked_privacy_firewall"
    send_spy.assert_not_called()
    assert any(getattr(m, "metadata", {}).get("security_alert") for m in published)

    # Local path redacted without mutating caller dict
    caller_payload = {"text": "Artifact saved at /home/alice/secret_run/out.log"}
    res = await router.send_p2p_message("peer_fw_redact", caller_payload, bypass_throttle=True, bypass_chatter_gate=True)
    assert res["success"] is True
    send_spy.assert_called_once()
    assert "[REDACTED_PATH]" in send_spy.call_args.args[1]["text"]
    assert "/home/alice" in caller_payload["text"]

    # AgentEconomyBridge basic validation & balance fallback
    fake_ledger = SimpleNamespace(
        create_transaction=lambda *a, **kw: SimpleNamespace(transaction_id="tx_m4_1"),
        get_balance=lambda nid: 123.45 if nid == "local_m4" else 0.0,
    )
    eco_agent = SimpleNamespace(
        ledger=fake_ledger,
        governance_manager=SimpleNamespace(node_id="gov_m4", finished_elections={}),
        message_bus=SimpleNamespace(publish_outbound=capture),
    )
    bridge = AgentEconomyBridge(eco_agent)
    assert await bridge.get_balance() == pytest.approx(123.45)
    assert "cannot transfer to 'system'" in await bridge.transfer_funds("system", 10, "bad")
    assert "must be positive" in await bridge.transfer_funds("peer_1", -5, "bad", payer_id="system")
    assert "exceeds maximum" in await bridge.transfer_funds("peer_1", 99999, "bad", payer_id="system")
    assert "TX ID: tx_m4_1" in await bridge.transfer_funds("peer_1", 10, "ok", payer_id="system")

    # AgentScheduler retry skips resident/short IDs and retries valid P2P message
    retry_spy = AsyncMock(return_value={"success": True})
    old_ts = datetime.now(UTC) - timedelta(minutes=3)
    sched_agent = SimpleNamespace(
        history=[
            SimpleNamespace(id="m_res", sender="agent", status="failed", timestamp=old_ts, session_id="resident", content="hi", metadata={}),
            SimpleNamespace(id="m_short", sender="agent", status="failed", timestamp=old_ts, session_id="abc", content="hi", metadata={}),
            SimpleNamespace(id="m_p2p", sender="agent", status="failed", timestamp=old_ts, session_id="peer_valid_node_id_123456", content="payload", metadata={"is_p2p": True}),
        ],
        send_p2p_message=retry_spy,
    )
    sched = AgentScheduler(sched_agent)
    await sched.retry_failed_messages()
    retry_spy.assert_called_once()
    assert retry_spy.call_args.kwargs["original_msg_id"] == "m_p2p"
