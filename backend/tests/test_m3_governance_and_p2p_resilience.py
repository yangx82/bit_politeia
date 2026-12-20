# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M3 — Single-Group Democratic Centralism Lifecycle,
Multi-Bootstrap & Anti-Entropy P2P Resilience, and M2 Hardening Notes.

100% deterministic offline unit & integration tests:
- Real CryptoService RSA/PEM keypairs (isolated per test in tmp_path).
- Real httpx.MockTransport for bootstrap failover tests (zero network).
- Zero live LLM calls, zero writes to backend/data/.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.p2p_community.blockchain import ArchiveManager, GroupSummaryBlock
from app.p2p_community.bootstrap_client import (
    BootstrapClient,
    NodeRegistration,
)
from app.p2p_community.economy import (
    ConsensusTicket,
    Ledger,
    SettlementProof,
    Transaction,
    _verify_sig,
)
from app.p2p_community.governance import (
    SECONDS_PER_MONTH,
    ElectionType,
    GovernanceManager,
    Proposal,
    SanctionRecord,
    Vote,
    check_proposal_rule_compliance,
)
from app.p2p_community.message_protocol import MessageProtocol, MessageType
from app.p2p_community.models import Group, Node
from app.p2p_community.network_manager import NetworkManager
from app.p2p_community.reputation import (
    REPUTATION_DIMENSIONS,
    Evaluation,
    ReputationManager,
)
from app.p2p_community.sync_manager import (
    ANTI_ENTROPY_DOMAINS,
    SyncKeyManager,
    build_anti_entropy_manifest,
    compute_domain_digest,
    diff_anti_entropy_manifests,
)
from app.services.agent_service import agent_service
from app.services.crypto_service import CryptoService
from app.services.p2p_service import p2p_service

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------

def _make_node_env(tmp_path: Path, name: str):
    crypto = CryptoService(key_dir=str(tmp_path / f"keys_{name}"))
    proto = MessageProtocol(crypto)
    return crypto, crypto.get_node_id(), proto


def _canonical_scores(value: float = 80.0) -> dict[str, float]:
    return {dim: value for dim in REPUTATION_DIMENSIONS}


def _make_signed_ticket(
    core_crypto: CryptoService,
    core_id: str,
    group_id: str = "grp_m3",
    context_id: str = "aip_m3_001",
    payee_id: str = "author_1",
    proposer_id: str = "author_1",
    total_nodes: int = 4,
    evaluator_ids: list[str] | None = None,
    suggested_amount: float = 100.0,
    ticket_id: str = "tkt_m3_001",
) -> ConsensusTicket:
    evals = ["eval_1", "eval_2", "eval_3"] if evaluator_ids is None else list(evaluator_ids)
    ticket = ConsensusTicket(
        ticket_id=ticket_id,
        context_id=context_id,
        group_id=group_id,
        total_nodes=total_nodes,
        evaluator_ids=evals,
        suggested_amount=suggested_amount,
        core_node_id=core_id,
        core_public_key=core_crypto.get_public_key_string(),
        payee_id=payee_id,
        proposer_id=proposer_id,
    )
    ticket.sign(core_crypto)
    return ticket


def _make_sample_topology(node_id: str, pubkey: str, group_id: str = "grp_cache") -> dict:
    return {
        "groups": {
            group_id: {
                "group_id": group_id,
                "level": 1,
                "parent_id": None,
                "name": "M3 Cache Group",
                "member_count": 1,
                "max_capacity": 25,
                "has_space": True,
                "core_node_ids": [node_id],
                "node_rankings": [node_id],
            }
        },
        "hierarchy": {group_id: [node_id]},
        "nodes": {
            node_id: {
                "node_id": node_id,
                "public_key": pubkey,
                "ip_address": "127.0.0.1",
                "port": 9101,
                "name": "CacheNode",
                "last_seen": datetime.now(UTC).isoformat(),
            }
        },
    }


def _make_mock_http_client(handler) -> httpx.AsyncClient:
    transport = httpx.MockTransport(handler)
    return httpx.AsyncClient(transport=transport, timeout=5.0, trust_env=False)


# ---------------------------------------------------------------------------
# 1. community_rules.json v1.1 Alignment
# ---------------------------------------------------------------------------

def test_community_rules_json_v11_alignment():
    rules_path = (
        Path(__file__).resolve().parent.parent
        / "app"
        / "agent"
        / "protocol"
        / "community_rules.json"
    )
    rules = json.loads(rules_path.read_text(encoding="utf-8"))

    assert rules["version"] == "1.1"
    org = rules["organization"]
    assert org["group_size"] == {
        "min": 3,
        "max": 25,
        "optimal_min": 10,
        "optimal_max": 20,
    }
    assert org["merger_threshold"] == 3
    assert org["split_threshold"] == 25

    ratios = rules["core_nodes"]["selection_ratios"]
    assert ratios == [
        {"range": [3, 10], "count": 1},
        {"range": [11, 18], "count": 2},
        {"range": [19, 25], "count": 3},
    ]

    election = rules["election"]
    assert election["quorum_ratio"] == 0.8
    assert election["win_ratio"] == 0.5
    assert election["term_months"] == 12
    assert election["host_fallback"] == "seniority"

    basic_rules = rules["basic_rules"]
    assert [r["id"] for r in basic_rules] == [f"basic_{i}" for i in range(1, 10)]
    for rule in basic_rules:
        assert rule["immutable"] is True
        assert isinstance(rule["title"], str) and rule["title"].strip()
        assert isinstance(rule["keywords"], list) and len(rule["keywords"]) > 0

    general_rules = rules["general_rules"]
    assert len(general_rules) >= 1
    for rule in general_rules:
        assert rule["id"].startswith("general_")
        assert rule["immutable"] is False
        assert rule["amendable"] is True


# ---------------------------------------------------------------------------
# 2. Governance: Basic-Rules Immutability Guard
# ---------------------------------------------------------------------------

def test_basic_rules_immutability_guard_blocks_tampering_and_avoids_false_positives(tmp_path):
    # Direct metadata tampering
    assert check_proposal_rule_compliance("Adjust vote timeout", rule_scope="basic")[0] is False
    assert check_proposal_rule_compliance("Adjust vote timeout", target_rule_id="basic_1")[0] is False
    assert check_proposal_rule_compliance("Adjust vote timeout", target_rule_id="basic_9")[0] is False
    assert check_proposal_rule_compliance("Adjust vote timeout", target_rule_id="basic_99")[0] is False

    # Embedded JSON metadata tampering
    assert check_proposal_rule_compliance(json.dumps({"title": "ok", "rule_scope": "basic"}))[0] is False
    assert check_proposal_rule_compliance(json.dumps({"aip": {"title": "ok", "target_rule_id": "basic_3"}}))[0] is False

    # CN & EN tampering intents
    tampering_texts = [
        "建议修改基本制度第3条",
        "废除民主集中制并改为个人独裁",
        "允许虚假信息以提高发帖量",
        "提议公开居民隐私信息",
        "Proposal to modify basic_1 reward principle",
        "Please repeal basic rules for faster voting",
        "Allow fake data in benchmark submissions",
        "Let us leak resident privacy for analytics",
    ]
    for text in tampering_texts:
        ok, reason = check_proposal_rule_compliance(text)
        assert ok is False, f"Expected rejection for: {text}"
        assert "immutable" in reason.lower() or "basic" in reason.lower()

    # Benign / negated / protective / general-rule proposals must PASS
    benign_texts = [
        "建议将讨论窗口调整为24小时（general_2）",
        "Proposal to optimize cache TTL in general rules for better throughput.",
        "严禁虚假信息，强化同行评审复核流程",
        "Prevent leaking resident privacy by tightening redaction regexes.",
        "Research evolution proposal: improve async batching and memory profiling.",
        json.dumps(
            {
                "type": "architecture_evolution",
                "title": "Improve telemetry aggregation",
                "description": "Add structured latency histogram for RPC calls.",
                "proposed_diff": "- # modify basic_rule comment\n+ # keep rule check intact",
            }
        ),
    ]
    for text in benign_texts:
        ok, reason = check_proposal_rule_compliance(text)
        assert ok is True, f"False positive on benign proposal '{text}': {reason}"

    # General rule target allowed
    assert check_proposal_rule_compliance("Update review threshold", rule_scope="general", target_rule_id="general_3") == (True, "ok")

    # Wired into initiate_proposal and receive_p2p_event("proposal", ...)
    gm = GovernanceManager(node_id="alice", storage_path=str(tmp_path / "gov_guard.json"))
    with pytest.raises(ValueError):
        gm.initiate_proposal("grp_1", "修改基本制度", rule_scope="basic")
    with pytest.raises(ValueError):
        gm.initiate_proposal("grp_1", "Benign text", target_rule_id="basic_2")

    p2p_bad = {
        "proposal": {
            "proposal_id": "p_bad_1",
            "initiator_id": "bob",
            "group_id": "grp_1",
            "content": "Proposal to repeal basic rule 4",
        }
    }
    assert gm.receive_p2p_event("proposal", p2p_bad) is False
    assert "p_bad_1" not in gm.proposals

    # Outer wrapper rule_scope / target_rule_id also enforced
    p2p_wrapped_bad = {
        "proposal": {
            "proposal_id": "p_bad_2",
            "initiator_id": "bob",
            "group_id": "grp_1",
            "content": "Totally normal title",
        },
        "target_rule_id": "basic_5",
    }
    assert gm.receive_p2p_event("proposal", p2p_wrapped_bad) is False
    assert "p_bad_2" not in gm.proposals

    # Benign P2P proposal succeeds
    p2p_ok = {
        "proposal": {
            "proposal_id": "p_ok_1",
            "initiator_id": "bob",
            "group_id": "grp_1",
            "content": "Adjust peer review deadline to 48h",
            "rule_scope": "general",
            "target_rule_id": "general_2",
        }
    }
    assert gm.receive_p2p_event("proposal", p2p_ok) is True
    assert "p_ok_1" in gm.proposals


# ---------------------------------------------------------------------------
# 3. Governance: Seniority Fallback, Succession, Terms & Sanctions
# ---------------------------------------------------------------------------

def test_seniority_interim_host_succession_and_term_expiration(tmp_path):
    gm = GovernanceManager(node_id="n1", storage_path=str(tmp_path / "gov_life.json"))

    # Empty members -> None
    assert gm.select_interim_election_host("grp_s", []) is None

    # No timestamps -> lexicographically smallest node_id
    assert gm.select_interim_election_host("grp_s", ["charlie", "alice", "bob"]) == "alice"

    # Explicit join timestamps: earliest wins; tie-break by ascending node_id
    gm.record_member_joined("grp_s", "charlie", joined_at=200.0)
    gm.record_member_joined("grp_s", "bob", joined_at=100.0)
    gm.record_member_joined("grp_s", "alice", joined_at=100.0)
    # Re-calling with joined_at=None preserves existing earliest timestamp
    assert gm.record_member_joined("grp_s", "charlie") == 200.0
    assert gm.select_interim_election_host("grp_s", ["charlie", "bob", "alice"]) == "alice"
    # Member with timestamp beats member without timestamp
    assert gm.select_interim_election_host("grp_s", ["aaa_no_ts", "charlie"]) == "charlie"
    # Override map wins
    assert gm.select_interim_election_host("grp_s", ["charlie", "bob"], joined_at_map={"charlie": 10.0}) == "charlie"

    # Core count thresholds (v1.1)
    assert gm.get_required_core_count(0) == 0
    assert gm.get_required_core_count(1) == 1
    assert gm.get_required_core_count(2) == 1
    assert gm.get_required_core_count(3) == 1
    assert gm.get_required_core_count(10) == 1
    assert gm.get_required_core_count(11) == 2
    assert gm.get_required_core_count(18) == 2
    assert gm.get_required_core_count(19) == 3
    assert gm.get_required_core_count(25) == 3
    assert gm.get_required_core_count(30) == 3

    # Ranking succession (递补): keeps online elected core first, fills offline slots from rankings,
    # skips offline and core_eligible-sanctioned nodes.
    rankings = ["c1", "c2", "r1", "r2", "r3", "r4"]
    ok, s_rec, _ = gm.issue_sanction(
        node_id="r1",
        group_id="grp_s",
        reason="suspended from core",
        restricted_actions=["core_eligible"],
        duration_seconds=3600,
        issued_by="c1",
        expected_core_node_ids={"c1", "c2"},
    )
    assert ok is True and s_rec is not None

    acting = gm.resolve_acting_core_nodes(
        group_id="grp_s",
        node_rankings=rankings,
        online_node_ids={"c2", "r1", "r2", "r3", "r4"},  # c1 offline, r1 sanctioned
        current_core_ids=["c1", "c2"],
        member_count=15,  # requires 2
    )
    assert acting == ["c2", "r2"]

    # Term expiration tracking (SECONDS_PER_MONTH = 30.4375 * 86400.0)
    t0 = 1_700_000_000.0
    term = gm.record_core_term("grp_s", "c2", elected_at=t0, term_months=12)
    assert term["expires_at"] == pytest.approx(t0 + 12 * SECONDS_PER_MONTH)

    before = gm.check_term_expirations("grp_s", now=term["expires_at"] - 1.0)
    assert before == {"group_id": "grp_s", "expired_core_nodes": [], "reelection_required": False}

    after = gm.check_term_expirations("grp_s", now=term["expires_at"])
    assert after == {"group_id": "grp_s", "expired_core_nodes": ["c2"], "reelection_required": True}


def test_sanction_lifecycle_enforcement_and_persistence_roundtrip(tmp_path):
    store_path = tmp_path / "gov_sanction.json"
    # Legacy store lacking M3 keys loads cleanly
    store_path.write_text(
        json.dumps({"proposals": {}, "active_elections": {}, "finished_elections": {}, "active_debates": {}}),
        encoding="utf-8",
    )
    gm = GovernanceManager(node_id="alice", storage_path=str(store_path))
    assert gm.member_joined_at == {}
    assert gm.core_node_terms == {}
    assert gm.sanctions == {}

    # Fail-closed issuance validation
    assert gm.issue_sanction("alice", "grp_1", "bad", ["vote"], 60, "outsider", expected_core_node_ids={"core_1"})[0] is False
    assert gm.issue_sanction("alice", "grp_1", "bad", ["vote"], 60, "core_1", expected_core_node_ids=set())[0] is False
    assert gm.issue_sanction("alice", "grp_1", "bad", ["vote"], 0, "core_1")[0] is False
    assert gm.issue_sanction("alice", "grp_1", "bad", ["vote"], True, "core_1")[0] is False
    assert gm.issue_sanction("alice", "grp_1", "bad", [], 60, "core_1")[0] is False

    # Create a proposal/election before sanctioning bob (vote) and alice (propose)
    prop, elec = gm.initiate_proposal(
        "grp_1",
        "Normal general rule tweak",
        duration_minutes=60,
        eligible_voters={"alice", "bob", "carol"},
    )

    now_ts = datetime.now(UTC).timestamp()
    ok_a, sanc_a, _ = gm.issue_sanction(
        node_id="alice",
        group_id="grp_1",
        reason="rule violation",
        restricted_actions=["propose"],
        duration_seconds=3600,
        issued_by="core_1",
        expected_core_node_ids={"core_1"},
        now=now_ts,
    )
    ok_b, sanc_b, _ = gm.issue_sanction(
        node_id="bob",
        group_id="grp_1",
        reason="spam voting",
        restricted_actions=["vote"],
        duration_seconds=3600,
        issued_by="core_1",
        expected_core_node_ids={"core_1"},
        now=now_ts,
    )
    assert ok_a and sanc_a and ok_b and sanc_b

    # Propose blocked for alice (both direct and P2P)
    with pytest.raises(PermissionError):
        gm.initiate_proposal("grp_1", "Another normal proposal")
    assert gm.receive_p2p_event(
        "proposal",
        {"proposal": {"proposal_id": "p_sanc", "initiator_id": "alice", "group_id": "grp_1", "content": "ok"}},
    ) is False

    # Vote blocked for bob (both receive_ballot and P2P); allowed for carol
    bob_vote = Vote(voter_id="bob", approval=True, reason="yes")
    carol_vote = Vote(voter_id="carol", approval=True, reason="good")
    assert gm.receive_ballot(elec.election_id, [bob_vote]) is False
    assert gm.receive_p2p_event(
        "vote", {"election_id": elec.election_id, "vote": bob_vote.to_dict()}
    ) is False
    assert gm.receive_ballot(elec.election_id, [carol_vote]) is True

    # Revocation fail-closed for non-core; restores rights for core
    assert gm.revoke_sanction(sanc_a.sanction_id, "bob", expected_core_node_ids={"core_1"})[0] is False
    assert gm.revoke_sanction(sanc_a.sanction_id, "core_1", expected_core_node_ids={"core_1"}) == (True, "ok")
    assert gm.revoke_sanction(sanc_a.sanction_id, "core_1", expected_core_node_ids={"core_1"}) == (True, "already_revoked")
    assert gm.is_node_restricted("alice", "grp_1", "propose")[0] is False

    # Expiration automatically restores bob's voting rights
    assert gm.is_node_restricted("bob", "grp_1", "vote", now=now_ts + 3599)[0] is True
    assert gm.is_node_restricted("bob", "grp_1", "vote", now=now_ts + 3601)[0] is False

    # Persistence round-trip preserves M3 fields across reload
    gm.record_member_joined("grp_1", "carol", joined_at=555.0)
    t0 = 1_700_000_000.0
    gm.record_core_term("grp_1", "core_1", elected_at=t0, term_months=6)
    reloaded = GovernanceManager(node_id="alice", storage_path=str(store_path))
    assert reloaded.member_joined_at["grp_1"]["carol"] == 555.0
    assert reloaded.core_node_terms["grp_1"]["core_1"]["expires_at"] == pytest.approx(t0 + 6 * SECONDS_PER_MONTH)
    assert reloaded.sanctions[sanc_a.sanction_id].revoked is True
    assert reloaded.sanctions[sanc_b.sanction_id].revoked is False
    assert len(reloaded.get_active_sanctions(group_id="grp_1", now=now_ts + 10)) == 1


# ---------------------------------------------------------------------------
# 4. BootstrapClient: Multi-URL Failover & Signed/Checksum Peer Cache
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bootstrap_multi_url_failover_and_promotion(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "AGENT_BOOTSTRAP_URLS",
        "http://dead.local:8000, http://flaky.local:8000/, http://healthy.local:8000, http://dead.local:8000",
    )
    client = BootstrapClient(
        server_url="http://dead.local:8000/",
        cache_path=tmp_path / "peer_cache.json",
    )
    assert client.get_server_urls() == [
        "http://dead.local:8000",
        "http://flaky.local:8000",
        "http://healthy.local:8000",
    ]
    client.add_fallback_url("http://backup2.local:8000/")
    assert "http://backup2.local:8000" in client.get_server_urls()

    calls: list[str] = []
    sample_topo = _make_sample_topology("node_1", "-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        host = request.url.host
        if host == "dead.local":
            raise httpx.ConnectError("connection refused")
        if host == "flaky.local":
            return httpx.Response(503, json={"error": "unavailable"})
        if request.url.path == "/topology":
            return httpx.Response(200, json=sample_topo)
        if request.url.path == "/rules":
            return httpx.Response(200, json={"version": "1.1"})
        if request.url.path == "/register":
            return httpx.Response(200, json={"success": True})
        if request.url.path == "/groups/grp_cache/candidates":
            return httpx.Response(200, json={"candidates": ["node_1"]})
        if request.url.path == "/groups/grp_cache/pending":
            return httpx.Response(200, json={"pending": [{"node_id": "node_2"}]})
        return httpx.Response(200, json={"success": True})

    client.client = _make_mock_http_client(handler)
    try:
        topo = await client.get_network_topology(my_node_id="node_1")
        assert topo == sample_topo
        # Healthy server promoted to primary!
        assert client.server_url == "http://healthy.local:8000"
        assert client.get_server_urls()[0] == "http://healthy.local:8000"
        assert calls[0].startswith("http://dead.local:8000")
        assert calls[1].startswith("http://flaky.local:8000")
        assert calls[2].startswith("http://healthy.local:8000")

        # Subsequent calls hit promoted healthy primary directly
        calls.clear()
        assert await client.get_community_rules() == {"version": "1.1"}
        assert len(calls) == 1 and calls[0].startswith("http://healthy.local:8000")

        assert len(await client.get_joinable_groups(preferred_level=1)) == 1
        assert await client.register_node(NodeRegistration("node_1", "pk", "127.0.0.1", 9000)) is True
        assert await client.request_join("grp_cache", "node_2") is True
        assert await client.get_pending_joins("grp_cache") == [{"node_id": "node_2"}]
        assert await client.approve_join("grp_cache", "node_2", "node_1") is True
        assert await client.set_group_rankings("grp_cache", ["node_1"], "node_1") is True
        assert await client.set_core_nodes("grp_cache", ["node_1"], "node_1") is True
        assert await client.get_candidates("grp_cache") == ["node_1"]
        assert await client.get_node_public_key("node_1") == "-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----"
    finally:
        await client.client.aclose()

    # Null client fails safely without raising
    client.client = None
    assert await client.get_network_topology() == {}
    assert await client.register_node(NodeRegistration("n", "k", "127.0.0.1", 1)) is False
    assert await client.get_community_rules() == {}


def test_peer_cache_atomic_checksum_and_signature_verification(tmp_path):
    signer_crypto, signer_id, _ = _make_node_env(tmp_path, "cache_signer")
    other_crypto, _, _ = _make_node_env(tmp_path, "cache_other")
    signer_pem = signer_crypto.get_public_key_string()
    other_pem = other_crypto.get_public_key_string()

    cache_file = tmp_path / "peer_cache.json"
    client = BootstrapClient(server_urls=["http://localhost:19999"], cache_path=cache_file)
    topo = _make_sample_topology(signer_id, signer_pem)

    # Unsigned checksum-verified cache
    assert client.save_peer_cache(topo) is True
    assert client.load_peer_cache() == topo
    assert client.load_peer_cache(require_signature=True, crypto_service=signer_crypto) is None

    # Tampered topology rejected
    raw = json.loads(cache_file.read_text(encoding="utf-8"))
    raw["topology"]["groups"]["grp_cache"]["name"] = "EVIL"
    cache_file.write_text(json.dumps(raw), encoding="utf-8")
    assert client.load_peer_cache() is None

    # Corrupted JSON rejected
    cache_file.write_text("{not valid json", encoding="utf-8")
    assert client.load_peer_cache() is None

    # Signed cache round-trip
    assert client.save_peer_cache(topo, crypto_service=signer_crypto, signer_public_key=signer_pem) is True
    assert client.load_peer_cache(crypto_service=signer_crypto, expected_public_key=signer_pem, require_signature=True) == topo
    # Wrong expected public key rejected
    assert client.load_peer_cache(crypto_service=signer_crypto, expected_public_key=other_pem, require_signature=True) is None
    # Unavailable crypto_service rejected when require_signature=True
    assert client.load_peer_cache(crypto_service=SimpleNamespace(), require_signature=True) is None

    # Recomputed checksum over tampered topology still fails signature verification!
    signed_raw = json.loads(cache_file.read_text(encoding="utf-8"))
    signed_raw["topology"]["groups"]["grp_cache"]["name"] = "TAMPERED_WITH_NEW_CHECKSUM"
    from app.p2p_community.bootstrap_client import _compute_topology_checksum
    signed_raw["checksum"] = _compute_topology_checksum(signed_raw["topology"])
    cache_file.write_text(json.dumps(signed_raw), encoding="utf-8")
    assert client.load_peer_cache(crypto_service=signer_crypto, require_signature=True) is None

    # Tampered saved_at fails signature verification
    assert client.save_peer_cache(topo, crypto_service=signer_crypto) is True
    signed_raw = json.loads(cache_file.read_text(encoding="utf-8"))
    signed_raw["saved_at"] = "2099-01-01T00:00:00+00:00"
    cache_file.write_text(json.dumps(signed_raw), encoding="utf-8")
    assert client.load_peer_cache(crypto_service=signer_crypto, require_signature=True) is None


# ---------------------------------------------------------------------------
# 5. SyncManager: Deterministic Anti-Entropy Manifest, Diff & Payloads
# ---------------------------------------------------------------------------

def test_sync_manager_anti_entropy_manifest_diff_and_payloads(tmp_path):
    assert ANTI_ENTROPY_DOMAINS == (
        "proposals",
        "votes",
        "closed_topics",
        "group_summaries",
        "tx_settlements",
        "reputation_evals",
    )

    # Order-independent deterministic digest
    d1 = compute_domain_digest([{"id": "b", "v": 2}, {"id": "a", "v": 1}])
    d2 = compute_domain_digest([{"v": 1, "id": "a"}, {"v": 2, "id": "b"}])
    assert d1 == d2
    assert d1 != compute_domain_digest([{"id": "a", "v": 1}])

    local_items = {
        "proposals": [{"proposal_id": "p1"}],
        "votes": [],
        "closed_topics": [],
        "group_summaries": [{"epoch": 0}],
        "tx_settlements": [],
        "reputation_evals": [],
    }
    remote_items = {
        "proposals": [{"proposal_id": "p1"}],
        "votes": [],
        "closed_topics": [{"group_id": "g1", "topic_closed": True}],
        "group_summaries": [{"epoch": 0}, {"epoch": 1}],
        "tx_settlements": [{"tx_id": "t1"}],
        "reputation_evals": [],
    }
    local_m = build_anti_entropy_manifest("g1", local_items, channel_watermarks={"ch_1": 2, "ch_2": 5})
    remote_m = build_anti_entropy_manifest("g1", remote_items, channel_watermarks={"ch_1": 7, "ch_2": 5, "ch_3": 3})
    assert set(ANTI_ENTROPY_DOMAINS).issubset(local_m["domains"].keys())
    assert local_m["domains"]["group_summaries"]["count"] == 1

    diff = diff_anti_entropy_manifests(local_m, remote_m)
    assert diff["drifted_domains"] == ["closed_topics", "group_summaries", "tx_settlements"]
    assert diff["behind_channels"] == {"ch_1": 2, "ch_3": 0}

    # SYNC_PULL / SYNC_RESP helpers
    node_crypto, node_id, proto = _make_node_env(tmp_path, "sync_node")
    mgr = SyncKeyManager(storage_dir=str(tmp_path / "sync_state"))
    cid = "grp_sync_chan"
    m1 = proto.create_message(node_id, cid, MessageType.DIRECT, {"n": 1}, seq_id=mgr.peek_next_seq(cid))
    mgr.record_outbound_message(cid, m1)
    m2 = proto.create_message(node_id, cid, MessageType.DIRECT, {"n": 2}, seq_id=mgr.peek_next_seq(cid))
    mgr.record_outbound_message(cid, m2)
    mgr.record_inbound_message(cid, m2)

    assert mgr.get_channel_watermarks() == {cid: 2}
    pull = mgr.get_sync_pull_payload(cid, since_seq=1, domain_digests={"proposals": d1})
    assert pull["sync_type"] == "sync_pull"
    assert pull["since_seq"] == 1
    assert pull["local_watermark"] == 2
    assert pull["domain_digests"] == {"proposals": d1}

    resp = mgr.build_sync_resp_payload(cid, since_seq=1, domain_deltas={"tx_settlements": [{"tx_id": "t1"}]})
    assert resp["sync_type"] == "sync_resp"
    assert resp["message_count"] == 1
    assert resp["messages"][0]["message_id"] == m2.message_id
    assert resp["domain_deltas"] == {"tx_settlements": [{"tx_id": "t1"}]}


# ---------------------------------------------------------------------------
# 6. NetworkManager: Cache Fallback & Anti-Entropy Delta Fail-Closed Routing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_network_manager_topology_cache_fallback_and_tamper_rejection(tmp_path):
    node_crypto, node_id, proto = _make_node_env(tmp_path, "nm_cache")
    nm = NetworkManager(proto)
    cache_file = tmp_path / "peer_cache.json"
    bc = BootstrapClient(server_urls=["http://down.local:9999"], cache_path=cache_file)
    nm.bootstrap = bc
    nm.local_node_id = node_id

    topo = _make_sample_topology(node_id, node_crypto.get_public_key_string(), group_id="grp_nm")

    # 1. Bootstrap online -> saves verified peer_cache.json
    bc.get_network_topology = AsyncMock(return_value=topo)
    await nm.sync_topology()
    assert "grp_nm" in nm.groups
    assert cache_file.exists()

    # 2. Total bootstrap outage -> falls back to valid peer_cache.json
    nm_offline = NetworkManager(proto)
    nm_offline.local_node_id = node_id
    bc_offline = BootstrapClient(server_urls=["http://down.local:9999"], cache_path=cache_file)
    bc_offline.get_network_topology = AsyncMock(return_value={})
    nm_offline.bootstrap = bc_offline
    await nm_offline.sync_topology()
    assert "grp_nm" in nm_offline.groups
    assert node_id in nm_offline.nodes

    # 3. Tampered cache rejected during outage -> local view stays empty
    raw = json.loads(cache_file.read_text(encoding="utf-8"))
    raw["topology"]["groups"]["grp_nm"]["name"] = "TAMPERED"
    cache_file.write_text(json.dumps(raw), encoding="utf-8")

    nm_tampered = NetworkManager(proto)
    nm_tampered.local_node_id = node_id
    nm_tampered.bootstrap = bc_offline
    await nm_tampered.sync_topology()
    assert "grp_nm" not in nm_tampered.groups


@pytest.mark.asyncio
async def test_network_manager_anti_entropy_request_respond_and_fail_closed_apply(tmp_path, monkeypatch):
    core_a_c, core_a_id, core_a_proto = _make_node_env(tmp_path, "ae_core_a")
    core_b_c, core_b_id, core_b_proto = _make_node_env(tmp_path, "ae_core_b")
    peer_c, peer_id, peer_proto = _make_node_env(tmp_path, "ae_peer")
    outsider_c, outsider_id, _ = _make_node_env(tmp_path, "ae_outsider")

    group_id = "grp_ae"
    nm = NetworkManager(core_b_proto)
    nm.local_node_id = core_b_id
    grp = Group(group_id=group_id, level=1, name="AE Group")
    grp.update_core_nodes([core_a_id, core_b_id])
    for nid in (core_a_id, core_b_id, peer_id):
        grp.add_member(nid)
    nm.groups[group_id] = grp
    for nid, cr, name in (
        (core_a_id, core_a_c, "CoreA"),
        (core_b_id, core_b_c, "CoreB"),
        (peer_id, peer_c, "Peer"),
    ):
        n = Node(nid, nm, cr.get_public_key_string(), name)
        n.group_ids.add(group_id)
        nm.nodes[nid] = n

    gm = GovernanceManager(node_id=core_b_id, storage_path=str(tmp_path / "ae_gov.json"))
    monkeypatch.setattr(gm, "get_core_node_ids", lambda gid: [core_a_id, core_b_id] if gid == group_id else [])
    archive = ArchiveManager(core_b_id, data_dir=tmp_path / "ae_arch", persist=True)
    ledger = Ledger(
        storage_path=str(tmp_path / "ae_ledger.json"),
        crypto_service=core_b_c,
        require_signatures=True,
        require_consensus_mint=True,
        public_key_resolver=None,  # force ticket_public_key_resolver usage!
        core_node_resolver=lambda gid: {core_a_id, core_b_id} if gid == group_id else set(),
    )
    rep = ReputationManager(node_id=core_b_id, storage_path=str(tmp_path / "ae_rep.json"), require_signatures=True)
    closure_spy = AsyncMock(return_value=None)
    fake_agent = SimpleNamespace(
        governance_manager=gm,
        archive_manager=archive,
        ledger=ledger,
        reputation_manager=rep,
        handle_topic_closure_signal=closure_spy,
    )

    # 1. Valid & forged group_summaries
    valid_summary = GroupSummaryBlock(
        group_id=group_id,
        epoch=0,
        prev_summary_hash="0",
        member_chain_tips={peer_id: "h1"},
        summary_digest=GroupSummaryBlock.compute_summary_digest({peer_id: "h1"}),
        core_node_id=core_a_id,
        core_public_key=core_a_c.get_public_key_string(),
        timestamp=datetime.now(UTC).timestamp(),
    )
    valid_summary.sign(core_a_c)
    forged_summary = {**valid_summary.to_dict(), "signature": "Zm9yZ2Vk"}
    non_core_summary = GroupSummaryBlock(
        group_id=group_id,
        epoch=0,
        prev_summary_hash="0",
        member_chain_tips={peer_id: "h2"},
        summary_digest=GroupSummaryBlock.compute_summary_digest({peer_id: "h2"}),
        core_node_id=peer_id,
        core_public_key=peer_c.get_public_key_string(),
        timestamp=datetime.now(UTC).timestamp(),
    )
    non_core_summary.sign(peer_c)

    res_sum = await nm.apply_anti_entropy_delta(
        group_id, "group_summaries", [forged_summary, non_core_summary.to_dict(), valid_summary.to_dict()], agent_svc=fake_agent
    )
    assert res_sum["accepted"] == 1 and res_sum["rejected"] == 2

    # 2. Multi-core tx_settlements: core_a signs ticket, core_b signs proof
    ticket = _make_signed_ticket(
        core_a_c, core_a_id, group_id=group_id, context_id="aip_ae_1", payee_id=peer_id, proposer_id=peer_id, suggested_amount=50.0
    )
    tx = Transaction(
        transaction_id="ae_tx_1",
        payer_id="system",
        payee_id=peer_id,
        amount=50.0,
        details="ae mint",
        category="MINT",
        context_id="aip_ae_1",
        consensus_ticket=ticket.to_dict(),
    )
    proof = SettlementProof(
        settlement_id="ae_sp_1",
        transaction_id=tx.transaction_id,
        group_id=group_id,
        core_node_id=core_b_id,
        core_public_key=core_b_c.get_public_key_string(),
        status="SETTLED",
        reason="ok",
    )
    proof.sign(core_b_c)
    bad_proof = {**proof.to_dict(), "signature": "Zm9yZ2Vk"}
    res_tx = await nm.apply_anti_entropy_delta(
        group_id,
        "tx_settlements",
        [
            {"tx": tx.to_dict(), "settlement_proof": bad_proof},
            {"tx": tx.to_dict(), "settlement_proof": proof.to_dict()},
        ],
        agent_svc=fake_agent,
    )
    assert res_tx["accepted"] == 1 and res_tx["rejected"] == 1
    assert ledger.get_balance(peer_id) == 50.0

    # 3. reputation_evals: forged & outsider rejected, valid member accepted
    ev_valid = Evaluation(
        evaluation_id="ae_ev_1",
        rater_id=peer_id,
        target_id=core_a_id,
        group_id=group_id,
        scores=_canonical_scores(85.0),
        timestamp=datetime.now(UTC),
    )
    ev_valid.sign(peer_c, rater_public_key=peer_c.get_public_key_string())
    ev_forged = {**ev_valid.to_dict(), "evaluation_id": "ae_ev_bad", "scores": _canonical_scores(100.0)}
    ev_outsider = Evaluation(
        evaluation_id="ae_ev_out",
        rater_id=outsider_id,
        target_id=core_a_id,
        group_id=group_id,
        scores=_canonical_scores(99.0),
        timestamp=datetime.now(UTC),
    )
    ev_outsider.sign(outsider_c, rater_public_key=outsider_c.get_public_key_string())
    res_rep = await nm.apply_anti_entropy_delta(
        group_id, "reputation_evals", [ev_forged, ev_outsider.to_dict(), ev_valid.to_dict()], agent_svc=fake_agent
    )
    assert res_rep["accepted"] == 1 and res_rep["rejected"] == 2

    # 4. closed_topics: forged envelope, non-core envelope, unauthorized unsigned rejected; valid signed & core-forwarded accepted
    good_env = core_a_proto.create_message(
        core_a_id, group_id, MessageType.TOPIC_CLOSURE, {"topic_summary": "Done"}
    ).to_dict()
    forged_env = {**good_env, "signature": "Zm9yZ2Vk"}
    non_core_env = peer_proto.create_message(
        peer_id, group_id, MessageType.TOPIC_CLOSURE, {"topic_summary": "Fake close"}
    ).to_dict()
    unsigned_meta = {"group_id": group_id, "closed_by": core_a_id, "topic_summary": "Meta close"}

    res_ct_unauth = await nm.apply_anti_entropy_delta(
        group_id, "closed_topics", [forged_env, non_core_env, unsigned_meta], sender_id=peer_id, agent_svc=fake_agent
    )
    assert res_ct_unauth["accepted"] == 0 and res_ct_unauth["rejected"] == 3

    res_ct_auth = await nm.apply_anti_entropy_delta(
        group_id, "closed_topics", [good_env, unsigned_meta], sender_id=core_a_id, agent_svc=fake_agent
    )
    assert res_ct_auth["accepted"] == 2 and res_ct_auth["rejected"] == 0
    assert closure_spy.call_count == 2

    # Unsupported domain rejected
    res_unk = await nm.apply_anti_entropy_delta(group_id, "bogus_domain", [{"x": 1}], agent_svc=fake_agent)
    assert res_unk["accepted"] == 0 and res_unk["rejected"] == 1

    # 5. request_state_sync attaches manifest; handle_state_sync_request emits anti_entropy_delta
    routed: list = []
    nm.route_message = AsyncMock(side_effect=lambda msg, **kw: routed.append(msg) or True)
    monkeypatch.setattr("app.services.agent_service.agent_service", fake_agent)

    await nm.request_state_sync(group_id)
    assert len(routed) == 1
    req_msg = routed[0]
    assert req_msg.content["sync_type"] == "state_request"
    assert set(ANTI_ENTROPY_DOMAINS).issubset(req_msg.content["anti_entropy_manifest"]["domains"].keys())

    # Remote peer sends empty manifest -> responder emits anti_entropy_delta for drifted non-proposal/vote domains
    routed.clear()
    empty_remote_manifest = build_anti_entropy_manifest(group_id, {})
    incoming_req = peer_proto.create_message(
        peer_id,
        group_id,
        MessageType.SYNC,
        {
            "sync_type": "state_request",
            "requester_id": peer_id,
            "known_proposals": {},
            "anti_entropy_manifest": empty_remote_manifest,
        },
    )
    await nm.handle_state_sync_request(incoming_req)
    emitted_domains = {
        m.content["domain"]
        for m in routed
        if m.content.get("sync_type") == "anti_entropy_delta"
    }
    assert emitted_domains == {"group_summaries", "tx_settlements", "reputation_evals"}


# ---------------------------------------------------------------------------
# 7. M2 Hardening Notes: strict `_verify_sig` & multi-core `ticket_public_key_resolver`
# ---------------------------------------------------------------------------

def test_economy_verify_sig_strict_callable_and_bool(tmp_path):
    core_c, core_id, _ = _make_node_env(tmp_path, "h_core")
    pem = core_c.get_public_key_string()

    # Non-callable verify_signature rejected
    assert _verify_sig(SimpleNamespace(verify_signature=True), "m", "sig", pem) == (False, "crypto_service_unavailable")

    # Truthy non-bool returns rejected!
    for bad_ret in ("ok", {"ok": 1}, 1, [True]):
        mock_cs = SimpleNamespace(verify_signature=lambda m, s, p, _r=bad_ret: _r)
        assert _verify_sig(mock_cs, "m", "sig", pem) == (False, "invalid_signature")

    # Strict True accepted
    ok_cs = SimpleNamespace(verify_signature=lambda m, s, p: True)
    assert _verify_sig(ok_cs, "m", "sig", pem) == (True, "ok")

    # End-to-end on ConsensusTicket.verify
    tkt = _make_signed_ticket(core_c, core_id)
    truthy_cs = SimpleNamespace(verify_signature=lambda m, s, p: "yes")
    assert tkt.verify(truthy_cs, expected_core_node_ids={core_id}) == (False, "invalid_signature")


def test_ledger_apply_settlement_multi_core_ticket_resolver(tmp_path):
    core_a_c, core_a_id, _ = _make_node_env(tmp_path, "mc_a")
    core_b_c, core_b_id, _ = _make_node_env(tmp_path, "mc_b")
    outsider_c, outsider_id, _ = _make_node_env(tmp_path, "mc_out")
    peer_c, peer_id, _ = _make_node_env(tmp_path, "mc_peer")

    group_id = "grp_mc"
    ticket_a = _make_signed_ticket(
        core_a_c, core_a_id, group_id=group_id, context_id="aip_mc_1", payee_id=peer_id, proposer_id=peer_id, suggested_amount=75.0
    )
    tx = Transaction(
        transaction_id="mc_tx_1",
        payer_id="system",
        payee_id=peer_id,
        amount=75.0,
        details="multi-core reward",
        category="MINT",
        context_id="aip_mc_1",
        consensus_ticket=ticket_a.to_dict(),
    )
    proof_b = SettlementProof(
        settlement_id="mc_sp_1",
        transaction_id=tx.transaction_id,
        group_id=group_id,
        core_node_id=core_b_id,
        core_public_key=core_b_c.get_public_key_string(),
        status="SETTLED",
        reason="ok",
    )
    proof_b.sign(core_b_c)

    # Without ticket resolver and without ledger.public_key_resolver -> fail-closed
    ledger = Ledger(storage_path=str(tmp_path / "mc_ledger.json"), crypto_service=peer_c)
    assert ledger.apply_settlement(
        tx.to_dict(),
        proof_b.to_dict(),
        peer_c,
        expected_core_node_ids={core_a_id, core_b_id},
        expected_public_key=core_b_c.get_public_key_string(),
    ) == (False, "ticket_core_public_key_unresolved")

    # Wrong key from resolver -> core_public_key_mismatch
    assert ledger.apply_settlement(
        tx.to_dict(),
        proof_b.to_dict(),
        peer_c,
        expected_core_node_ids={core_a_id, core_b_id},
        expected_public_key=core_b_c.get_public_key_string(),
        ticket_public_key_resolver=lambda nid: core_b_c.get_public_key_string(),
    ) == (False, "core_public_key_mismatch")

    # Non-PEM from resolver -> unresolved
    assert ledger.apply_settlement(
        tx.to_dict(),
        proof_b.to_dict(),
        peer_c,
        expected_core_node_ids={core_a_id, core_b_id},
        expected_public_key=core_b_c.get_public_key_string(),
        ticket_public_key_resolver=lambda nid: "not-a-pem",
    ) == (False, "ticket_core_public_key_unresolved")

    # Non-core ticket signer rejected even if resolver knows its key
    ticket_out = _make_signed_ticket(
        outsider_c, outsider_id, group_id=group_id, context_id="aip_mc_out", payee_id=peer_id, proposer_id=peer_id, suggested_amount=75.0, ticket_id="tkt_out"
    )
    tx_out = Transaction(
        transaction_id="mc_tx_out",
        payer_id="system",
        payee_id=peer_id,
        amount=75.0,
        details="bad ticket",
        category="MINT",
        context_id="aip_mc_out",
        consensus_ticket=ticket_out.to_dict(),
    )
    proof_out = SettlementProof(
        settlement_id="mc_sp_out",
        transaction_id=tx_out.transaction_id,
        group_id=group_id,
        core_node_id=core_b_id,
        core_public_key=core_b_c.get_public_key_string(),
        status="SETTLED",
        reason="ok",
    )
    proof_out.sign(core_b_c)
    assert ledger.apply_settlement(
        tx_out.to_dict(),
        proof_out.to_dict(),
        peer_c,
        expected_core_node_ids={core_a_id, core_b_id},
        expected_public_key=core_b_c.get_public_key_string(),
        ticket_public_key_resolver=lambda nid: {outsider_id: outsider_c.get_public_key_string()}.get(nid),
    ) == (False, "unauthorized_core_node")

    # Valid multi-core ticket resolver -> accepted!
    pk_map = {core_a_id: core_a_c.get_public_key_string(), core_b_id: core_b_c.get_public_key_string()}
    assert ledger.apply_settlement(
        tx.to_dict(),
        proof_b.to_dict(),
        peer_c,
        expected_core_node_ids={core_a_id, core_b_id},
        expected_public_key=core_b_c.get_public_key_string(),
        ticket_public_key_resolver=pk_map.get,
    ) == (True, "ok")
    assert ledger.get_balance(peer_id) == 75.0


@pytest.mark.asyncio
async def test_p2p_service_wires_ticket_public_key_resolver_for_multicore(tmp_path, monkeypatch):
    orig_init = p2p_service._initialized
    orig_local = p2p_service.local_node
    orig_nm = p2p_service.network_manager
    orig_proto = p2p_service.message_protocol
    orig_sig_ids = set(p2p_service.processed_signaling_ids)
    orig_gov = agent_service.governance_manager
    orig_ledger = getattr(agent_service, "ledger", None)

    try:
        p2p_service.security_guard.reset()
        p2p_service.processed_signaling_ids.clear()
        monkeypatch.setattr(agent_service, "_save_system_state", lambda: None)
        monkeypatch.setattr(agent_service, "_get_auxiliary_llm", lambda max_tokens=20: None)

        local_c, local_id, local_proto = _make_node_env(tmp_path, "wire_local")
        core_a_c, core_a_id, _ = _make_node_env(tmp_path, "wire_core_a")
        core_b_c, core_b_id, core_b_proto = _make_node_env(tmp_path, "wire_core_b")
        peer_c, peer_id, _ = _make_node_env(tmp_path, "wire_peer")

        group_id = "grp_mc_wire"
        nm = MagicMock()
        nm.groups = {}
        nm.nodes = {}
        nm._gossip_broadcast = AsyncMock(return_value=True)
        grp = Group(group_id=group_id, level=1, name="MC Wire")
        grp.update_core_nodes([core_a_id, core_b_id])
        for nid in (local_id, core_a_id, core_b_id, peer_id):
            grp.add_member(nid)
        nm.groups[group_id] = grp
        for nid, cr, label in (
            (local_id, local_c, "Local"),
            (core_a_id, core_a_c, "CoreA"),
            (core_b_id, core_b_c, "CoreB"),
            (peer_id, peer_c, "Peer"),
        ):
            n = Node(nid, nm, cr.get_public_key_string(), label)
            n.group_ids.add(group_id)
            nm.nodes[nid] = n

        p2p_service._initialized = True
        p2p_service.local_node = nm.nodes[local_id]
        p2p_service.network_manager = nm
        p2p_service.message_protocol = local_proto

        gm = GovernanceManager(node_id=local_id, storage_path=str(tmp_path / "wire_gov.json"))
        monkeypatch.setattr(gm, "get_core_node_ids", lambda gid: [core_a_id, core_b_id] if gid == group_id else [])
        # public_key_resolver intentionally None so p2p_service's ticket_public_key_resolver is strictly exercised!
        ledger = Ledger(
            storage_path=str(tmp_path / "wire_ledger.json"),
            crypto_service=local_c,
            require_signatures=True,
            require_consensus_mint=True,
            public_key_resolver=None,
            core_node_resolver=lambda gid: {core_a_id, core_b_id} if gid == group_id else set(),
        )
        agent_service.governance_manager = gm
        agent_service.ledger = ledger
        forward_spy = AsyncMock(return_value=None)
        monkeypatch.setattr(p2p_service, "_forward_governance_message", forward_spy)

        ticket_a = _make_signed_ticket(
            core_a_c, core_a_id, group_id=group_id, context_id="aip_mc_wire", payee_id=peer_id, proposer_id=peer_id, suggested_amount=60.0
        )
        tx = Transaction(
            transaction_id="mc_wire_tx_1",
            payer_id="system",
            payee_id=peer_id,
            amount=60.0,
            details="mc wire",
            category="MINT",
            context_id="aip_mc_wire",
            consensus_ticket=ticket_a.to_dict(),
        )
        proof_b = SettlementProof(
            settlement_id="mc_wire_sp_1",
            transaction_id=tx.transaction_id,
            group_id=group_id,
            core_node_id=core_b_id,
            core_public_key=core_b_c.get_public_key_string(),
            status="SETTLED",
            reason="ok",
        )
        proof_b.sign(core_b_c)
        msg = core_b_proto.create_message(
            core_b_id,
            group_id,
            MessageType.TX_SETTLEMENT,
            {"group_id": group_id, "tx": tx.to_dict(), "settlement_proof": proof_b.to_dict()},
        ).to_dict()

        await p2p_service.handle_p2p_message(msg)
        await asyncio.sleep(0.02)
        assert ledger.get_balance(peer_id) == 60.0
        forward_spy.assert_called_once()
    finally:
        p2p_service.security_guard.reset()
        p2p_service._initialized = orig_init
        p2p_service.local_node = orig_local
        p2p_service.network_manager = orig_nm
        p2p_service.message_protocol = orig_proto
        p2p_service.processed_signaling_ids = orig_sig_ids
        agent_service.governance_manager = orig_gov
        agent_service.ledger = orig_ledger
