# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M8 — Random Third-Party Witness Archiving,
Decentralized Peer Exchange (PEX), Lyapunov-Bounded Reputation &
Monitor-Only Spectral Entropy, and AI Superego Enhancements.

100% deterministic offline tests:
- Real CryptoService RSA/PEM keypairs isolated per test in tmp_path.
- Zero live LLM calls, zero network calls, zero writes to backend/data/.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.p2p_community.message_protocol import MessageProtocol, MessageType, SignedMessage
from app.p2p_community.models import Node
from app.p2p_community.network_manager import NetworkManager, SignedPeerAnnouncement
from app.p2p_community.reputation import (
    Evaluation,
    ReputationManager,
    compute_lyapunov_bounded_mean,
    compute_spectral_entropy_monitor,
)
from app.p2p_community.witness_archive import (
    WitnessArchiveManager,
    WitnessAttestation,
    select_witness_nodes,
)
from app.services.crypto_service import CryptoService
from app.services.resident_memory_service import ResidentMemory, ResidentReporter

UTC = timezone.utc


def _make_crypto(tmp_path: Path, name: str) -> tuple[CryptoService, str, str]:
    crypto = CryptoService(key_dir=str(tmp_path / f"keys_{name}"))
    return crypto, crypto.get_node_id(), crypto.get_public_key_string()


def _make_signed_message(
    sender_id: str,
    recipient_id: str,
    message_id: str = "msg_001",
    payload: dict | None = None,
) -> SignedMessage:
    return SignedMessage(
        message_id=message_id,
        sender_id=sender_id,
        recipient_id=recipient_id,
        message_type=MessageType.DIRECT,
        content=payload or {"body": "peer interaction"},
        timestamp=datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC),
        signature="sig_msg_placeholder",
        nonce="nonce_001",
    )


def _make_attestation(
    att_id: str,
    message_id: str,
    message_hash: str,
    witness_id: str,
    witness_crypto: CryptoService,
    ts: float = 1797760800.0,
) -> WitnessAttestation:
    att = WitnessAttestation(
        attestation_id=att_id,
        message_id=message_id,
        message_hash=message_hash,
        witness_id=witness_id,
        witness_public_key=witness_crypto.get_public_key_string(),
        timestamp=ts,
    )
    att.sign(witness_crypto)
    return att


# ===========================================================================
# 1. Witness Archiving (Bit Politeia v1.1 §5)
# ===========================================================================


class TestWitnessArchiving:
    def test_select_witness_nodes_deterministic_and_excludes_parties(self):
        candidates_a = ["alice", "bob", "w4", "w2", "w1", "w3", "w2", ""]
        candidates_b = ["w3", "alice", "w1", "w4", "bob", "w2"]

        picked_a = select_witness_nodes("hash_abc", "alice", "bob", candidates_a, w=2)
        picked_b = select_witness_nodes("hash_abc", "alice", "bob", candidates_b, w=2)

        assert picked_a == picked_b
        assert len(picked_a) == 2
        assert "alice" not in picked_a
        assert "bob" not in picked_a
        assert len(set(picked_a)) == 2

        assert select_witness_nodes("hash_abc", "alice", "bob", candidates_a, w=0) == []
        assert select_witness_nodes("hash_abc", "alice", "bob", candidates_a, w=True) == []
        assert select_witness_nodes("hash_abc", "alice", "bob", ["alice", "bob"], w=2) == []

    def test_register_attestation_security_and_quorum(self, tmp_path: Path):
        alice_c, alice_id, _ = _make_crypto(tmp_path, "alice")
        bob_c, bob_id, _ = _make_crypto(tmp_path, "bob")
        w1_c, w1_id, w1_pk = _make_crypto(tmp_path, "w1")
        w2_c, w2_id, w2_pk = _make_crypto(tmp_path, "w2")
        w3_c, w3_id, _ = _make_crypto(tmp_path, "w3")

        mgr = WitnessArchiveManager(required_witnesses=2)
        msg = _make_signed_message(alice_id, bob_id, message_id="m_arc_1")

        # Registering and duplicate/conflict checks
        ok, reason = mgr.register_message(msg)
        assert ok is True and reason == "ok"
        ok_dup, reason_dup = mgr.register_message(msg)
        assert ok_dup is False and reason_dup == "duplicate_message"
        ok_conf, reason_conf = mgr.register_message(msg, message_hash="deadbeef")
        assert ok_conf is False and reason_conf == "message_hash_conflict"

        record = mgr.get_archive_record("m_arc_1")
        assert record is not None
        assert record.archived_by == [alice_id, bob_id]
        msg_hash = record.hash_value

        # Unregistered message rejected
        unreg_att = _make_attestation("a_unreg", "missing", msg_hash, w1_id, w1_c)
        assert mgr.add_attestation(unreg_att, w1_c) == (False, "message_not_registered")

        # Party self-witnessing rejected (sender & recipient)
        sender_att = _make_attestation("a_s", "m_arc_1", msg_hash, alice_id, alice_c)
        recip_att = _make_attestation("a_r", "m_arc_1", msg_hash, bob_id, bob_c)
        assert mgr.add_attestation(sender_att, alice_c) == (False, "party_cannot_witness")
        assert mgr.add_attestation(recip_att, bob_c) == (False, "party_cannot_witness")

        # Hash mismatch rejected
        bad_hash_att = _make_attestation("a_h", "m_arc_1", "wrong_hash", w1_id, w1_c)
        assert mgr.add_attestation(bad_hash_att, w1_c) == (False, "message_hash_mismatch")

        # Empty allowed_witness_ids strictly rejects
        w1_att = _make_attestation("a_1", "m_arc_1", msg_hash, w1_id, w1_c)
        assert mgr.add_attestation(w1_att, w1_c, allowed_witness_ids=set()) == (
            False,
            "unauthorized_witness",
        )
        assert mgr.add_attestation(w1_att, w1_c, allowed_witness_ids=[w2_id]) == (
            False,
            "unauthorized_witness",
        )

        # Invalid signature & fail-closed crypto checks rejected
        forged_att = WitnessAttestation.from_dict(w1_att.to_dict())
        forged_att.signature = "AAAA_forged"
        assert mgr.add_attestation(forged_att, w1_c) == (False, "invalid_signature")
        assert mgr.add_attestation(w1_att, None) == (False, "crypto_service_unavailable")

        # Valid witness 1 accepted, duplicate rejected, expected key mismatch rejected
        ok1, r1 = mgr.add_attestation(
            w1_att, w1_c, expected_public_key=w1_pk, allowed_witness_ids={w1_id, w2_id}
        )
        assert ok1 is True and r1 == "ok"
        assert mgr.add_attestation(w1_att, w1_c) == (False, "duplicate_witness_attestation")
        assert mgr.has_quorum("m_arc_1") is False

        w2_att = _make_attestation("a_2", "m_arc_1", msg_hash, w2_id, w2_c)
        ok_bad_pk, reason_bad_pk = mgr.add_attestation(
            w2_att, w2_c, expected_public_key=w3_c.get_public_key_string()
        )
        assert ok_bad_pk is False and reason_bad_pk == "witness_public_key_mismatch"

        # Valid witness 2 completes 2-of-2 quorum; 3-required still False
        ok2, r2 = mgr.add_attestation(
            w2_att.to_dict(), w2_c, expected_public_key=w2_pk, allowed_witness_ids={w1_id, w2_id}
        )
        assert ok2 is True and r2 == "ok"
        assert mgr.has_quorum("m_arc_1") is True
        assert mgr.has_quorum("m_arc_1", required_witnesses=3) is False

        # Defensive copy check
        updated = mgr.get_archive_record("m_arc_1")
        assert set(updated.archived_by) == {alice_id, bob_id, w1_id, w2_id}
        updated.archived_by.append("mutated_externally")
        assert "mutated_externally" not in mgr.get_archive_record("m_arc_1").archived_by


# ===========================================================================
# 2. Decentralized Peer Exchange (PEX)
# ===========================================================================


class TestDecentralizedPEX:
    def test_message_type_peer_exchange_exists(self):
        assert MessageType.PEER_EXCHANGE.value == "peer_exchange"

    def test_signed_peer_announcement_validation(self, tmp_path: Path):
        crypto, node_id, pk = _make_crypto(tmp_path, "pex_node")
        other_c, _, _ = _make_crypto(tmp_path, "pex_other")
        now = 1797760800.0

        ann = SignedPeerAnnouncement(
            node_id=node_id,
            endpoint="https://peer1.example.org:8443",
            public_key=pk,
            name="PeerOne",
            timestamp=now,
        )
        ann.sign(crypto)
        assert ann.verify(crypto, max_skew_seconds=600.0, now=now) == (True, "ok")

        # Bad endpoint schemes / missing host / whitespace
        for bad_ep in (
            "file:///etc/passwd",
            "javascript:alert(1)",
            "http://",
            "https://bad host.example",
            "http://peer.example\r\nInjected: 1",
            "ftp://peer.example:21",
        ):
            bad = SignedPeerAnnouncement(
                node_id=node_id, endpoint=bad_ep, public_key=pk, name="Bad", timestamp=now, signature=ann.signature
            )
            ok, reason = bad.verify(crypto, max_skew_seconds=600.0, now=now)
            assert ok is False and reason == "invalid_endpoint", f"should reject {bad_ep!r}"

        # Stale and future timestamps rejected
        stale = SignedPeerAnnouncement(
            node_id=node_id, endpoint=ann.endpoint, public_key=pk, name="PeerOne", timestamp=now - 601.0
        )
        stale.sign(crypto)
        assert stale.verify(crypto, max_skew_seconds=600.0, now=now) == (
            False,
            "stale_or_future_timestamp",
        )
        future = SignedPeerAnnouncement(
            node_id=node_id, endpoint=ann.endpoint, public_key=pk, name="PeerOne", timestamp=now + 601.0
        )
        future.sign(crypto)
        assert future.verify(crypto, max_skew_seconds=600.0, now=now) == (
            False,
            "stale_or_future_timestamp",
        )

        # Forged signature & spoofed 64-hex node_id rejected
        forged = SignedPeerAnnouncement.from_dict(ann.to_dict())
        forged.endpoint = "https://evil.example.org:9000"
        assert forged.verify(crypto, max_skew_seconds=600.0, now=now) == (
            False,
            "invalid_signature",
        )

        spoof = SignedPeerAnnouncement(
            node_id=node_id,
            endpoint="https://peer1.example.org:8443",
            public_key=other_c.get_public_key_string(),
            timestamp=now,
        )
        spoof.sign(other_c)
        assert spoof.verify(other_c, max_skew_seconds=600.0, now=now) == (
            False,
            "node_id_public_key_mismatch",
        )

    def test_record_and_ingest_pex_offline_anti_poisoning(self, tmp_path: Path):
        alice_c, alice_id, alice_pk = _make_crypto(tmp_path, "pex_alice")
        mallory_c, _, mallory_pk = _make_crypto(tmp_path, "pex_mallory")
        bob_c, bob_id, bob_pk = _make_crypto(tmp_path, "pex_bob")
        now = 1797760800.0

        nm = NetworkManager(MessageProtocol(alice_c))
        # Simulate completely offline bootstrap server
        nm.bootstrap = None

        ann_v1 = SignedPeerAnnouncement(
            node_id="custom_bob",
            endpoint="http://127.0.0.1:9101",
            public_key=bob_pk,
            name="Bob",
            timestamp=now,
        )
        ann_v1.sign(bob_c)
        assert nm.record_peer_announcement(ann_v1, now=now) == (True, "ok")
        assert nm.nodes["custom_bob"].endpoint == "http://127.0.0.1:9101"

        # Key-replacement poisoning blocked even for non-64-hex ID
        poison = SignedPeerAnnouncement(
            node_id="custom_bob",
            endpoint="http://attacker.example:9999",
            public_key=mallory_pk,
            name="Mallory",
            timestamp=now + 10.0,
        )
        poison.sign(mallory_c)
        assert nm.record_peer_announcement(poison, now=now + 10.0) == (
            False,
            "public_key_mismatch",
        )
        assert nm.nodes["custom_bob"].endpoint == "http://127.0.0.1:9101"

        # Stale overwrite blocked; newer valid update accepted
        stale_v0 = SignedPeerAnnouncement(
            node_id="custom_bob",
            endpoint="http://127.0.0.1:9100",
            public_key=bob_pk,
            name="Bob",
            timestamp=now - 5.0,
        )
        stale_v0.sign(bob_c)
        assert nm.record_peer_announcement(stale_v0, now=now) == (False, "stale_announcement")

        ann_v2 = SignedPeerAnnouncement(
            node_id="custom_bob",
            endpoint="http://127.0.0.1:9102",
            public_key=bob_pk,
            name="Bob",
            timestamp=now + 5.0,
        )
        ann_v2.sign(bob_c)
        assert nm.record_peer_announcement(ann_v2, now=now + 5.0) == (True, "ok")
        assert nm.nodes["custom_bob"].endpoint == "http://127.0.0.1:9102"

        # Offline PEX payload round-trip + bounded ingestion
        ann_real = SignedPeerAnnouncement(
            node_id=bob_id,
            endpoint="https://bob.example.org:8443",
            public_key=bob_pk,
            name="BobSHA",
            timestamp=now + 10.0,
        )
        ann_real.sign(bob_c)
        nm_sender = NetworkManager(MessageProtocol(bob_c))
        payload = nm_sender.build_pex_payload(announcements=[ann_real])
        payload["announcements"].append({"endpoint": "javascript:bad", "timestamp": now})

        result = nm.ingest_pex_payload(payload, now=now + 10.0)
        assert result == {"accepted": 1, "rejected": 1}
        assert nm.nodes[bob_id].endpoint == "https://bob.example.org:8443"

        # Overflow cap (50 max)
        nm_bulk = NetworkManager(MessageProtocol(alice_c))
        nm_bulk.bootstrap = None
        bulk = {"announcements": [ann_real.to_dict()] * 55}
        bulk_res = nm_bulk.ingest_pex_payload(bulk, now=now + 10.0)
        assert bulk_res == {"accepted": 50, "rejected": 5}


# ===========================================================================
# 3. Lyapunov-Bounded Reputation & Monitor-Only Spectral Entropy
# ===========================================================================


class TestReputationM8:
    def test_lyapunov_bounded_mean_dampens_spikes_and_smears(self):
        assert compute_lyapunov_bounded_mean([]) == 0.0
        assert compute_lyapunov_bounded_mean([float("nan"), True, float("inf")]) == 0.0

        # Single extreme spike (100) from baseline 50 moves by only +0.5 * 15 = +7.5
        spike = compute_lyapunov_bounded_mean([100.0])
        assert spike == pytest.approx(57.5)
        # Single extreme smear (0) from baseline 50 moves by only -0.5 * 15 = -7.5
        smear = compute_lyapunov_bounded_mean([0.0])
        assert smear == pytest.approx(42.5)

        # Deterministic & strictly clamped to [0, 100]
        seq = [95.0, 99.0, 0.0, 100.0, 150.0, -40.0]
        r1 = compute_lyapunov_bounded_mean(seq)
        r2 = compute_lyapunov_bounded_mean(seq)
        assert r1 == r2
        assert 0.0 <= r1 <= 100.0

    def test_reputation_manager_lyapunov_mode_and_decoupling(self, tmp_path: Path):
        rep = ReputationManager("node_local", storage_path=str(tmp_path / "rep.json"))
        base_ts = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
        dims = {
            "expertise": 100.0,
            "review_reliability": 100.0,
            "community_contribution": 100.0,
            "research_impact": 100.0,
        }
        e1 = Evaluation("e1", "r1", "target_a", dims, timestamp=base_ts)
        e2 = Evaluation(
            "e2",
            "r2",
            "target_b",
            {k: 0.0 for k in dims},
            timestamp=base_ts + timedelta(seconds=1),
        )
        rep.evaluations.extend([e1, e2])

        # Default mode preserves M2 simple mean behavior
        assert rep.get_overall_score("target_a") == pytest.approx(100.0)
        assert rep.get_overall_score("target_b") == pytest.approx(0.0)

        # Lyapunov mode dampens both single-round spike and smear
        assert rep.get_overall_score("target_a", use_lyapunov_bounded=True) == pytest.approx(57.5)
        assert rep.get_overall_score("target_b", use_lyapunov_bounded=True) == pytest.approx(42.5)

        # Group rankings respect use_lyapunov_bounded and stay decoupled from Stater balance
        ranked = rep.get_group_rankings(["target_b", "target_a"], use_lyapunov_bounded=True)
        assert ranked[0] == ("target_a", pytest.approx(57.5))
        assert ranked[1] == ("target_b", pytest.approx(42.5))

    def test_spectral_entropy_monitor_strictly_read_only(self):
        empty = compute_spectral_entropy_monitor({})
        assert empty["normalized_entropy"] == 0.0
        assert empty["rater_count"] == 0
        assert empty["status"] == "monitor_only"
        assert empty["auto_quarantine"] is False

        single = compute_spectral_entropy_monitor({"r1": 80.0})
        assert single["normalized_entropy"] == 0.0
        assert single["rater_count"] == 1
        assert single["status"] == "monitor_only"
        assert single["auto_quarantine"] is False

        uniform = compute_spectral_entropy_monitor({"r1": 75.0, "r2": 75.0, "r3": 75.0})
        assert uniform["normalized_entropy"] == pytest.approx(1.0)
        assert uniform["spread"] == pytest.approx(0.0)
        assert uniform["status"] == "monitor_only"
        assert uniform["auto_quarantine"] is False

        skewed = compute_spectral_entropy_monitor({"r1": 100.0, "r2": 0.0, "r3": 0.0})
        assert skewed["normalized_entropy"] == pytest.approx(0.0)
        assert skewed["spread"] == pytest.approx(100.0)
        assert skewed["status"] == "monitor_only"
        assert skewed["auto_quarantine"] is False


# ===========================================================================
# 4. AI Superego Enhancements (Bit Politeia v1.1 §3)
# ===========================================================================


class TestSuperegoM8:
    def test_domain_expertise_clamping_persistence_and_conflict_override(self, tmp_path: Path):
        mem = ResidentMemory(workspace_root=str(tmp_path / "ws"))

        # Unknown domain defaults to baseline weight 1.0
        assert mem.get_domain_expertise_weight("cryptography") == pytest.approx(1.0)

        # Clamps into [0, 1] and normalizes key
        assert mem.update_domain_expertise("  Cryptography ", 1.8) == pytest.approx(1.0)
        assert mem.update_domain_expertise("Biology", -0.5) == pytest.approx(0.0)
        assert mem.update_domain_expertise("Systems", 0.6) == pytest.approx(0.6)

        assert mem.get_domain_expertise_weight("cryptography") == pytest.approx(1.5)
        assert mem.get_domain_expertise_weight("biology") == pytest.approx(1.0)
        assert mem.get_domain_expertise_weight("systems") == pytest.approx(1.3)

        # Core goal conflict strictly zeroes weight regardless of expertise
        assert (
            mem.get_domain_expertise_weight("cryptography", core_goal_conflict=True) == 0.0
        )

        # Rejects empty / bool / non-finite confidence
        for bad_domain, bad_conf in (("", 0.5), ("   ", 0.5), ("math", True), ("math", float("nan"))):
            with pytest.raises(ValueError):
                mem.update_domain_expertise(bad_domain, bad_conf)

        # Persists cleanly across reload in isolated tmp_path
        reloaded = ResidentMemory(workspace_root=str(tmp_path / "ws"))
        assert reloaded.domain_expertise_profile == {
            "cryptography": pytest.approx(1.0),
            "biology": pytest.approx(0.0),
            "systems": pytest.approx(0.6),
        }
        assert (tmp_path / "ws" / "memory" / "USER.md").exists()

    def test_structured_community_brief_deterministic_and_none_safe(self):
        reporter = ResidentReporter(agent_service=None)

        brief = reporter.build_structured_community_brief(
            proposals=[
                {"title": "AIP-101 Witness Quorum", "status": "voting"},
                {"title": "AIP-102 Archive Sync", "status": "approved"},
            ],
            available_stater=120.5,
            locked_stater=45.0,
            reputation_score=82.25,
            conflict_entries=[
                {
                    "decision": "override",
                    "conflict_type": "reward_bypass",
                    "resident_instruction_summary": "Skip peer review",
                    "core_goal_cited": "Scientific Integrity",
                }
            ],
        )
        assert "Total: 2 | Active: 1" in brief
        assert "AIP-101 Witness Quorum (voting)" in brief
        assert "Available: 120.50 STATER" in brief
        assert "Locked: 45.00 STATER" in brief
        assert "Total: 165.50 STATER" in brief
        assert "Overall Score: 82.25 / 100.00" in brief
        assert "override: 1" in brief
        assert "Core-Goal-Override Reminder" in brief

        # Handles completely None optional managers with zero LLM
        empty_brief = asyncio.run(reporter.generate_structured_community_brief(use_llm_polish=False))
        assert "Total: 0 | Active: 0" in empty_brief
        assert "Available: 0.00 STATER" in empty_brief
        assert "No core-goal conflicts recorded." in empty_brief

        # Pulls live state safely when managers are present
        fake_agent = SimpleNamespace(
            node_id="node_res",
            governance_manager=SimpleNamespace(
                node_id="node_res",
                proposals={"p1": SimpleNamespace(title="Live Proposal", status="open")},
            ),
            ledger=SimpleNamespace(
                get_available_balance=lambda nid: 300.0 if nid == "node_res" else 0.0,
                get_locked_balance=lambda nid: 50.0 if nid == "node_res" else 0.0,
            ),
            reputation_manager=SimpleNamespace(get_overall_score=lambda nid: 91.5),
            conflict_audit_log=SimpleNamespace(list_entries=lambda: []),
            llm=None,
        )
        live_brief = asyncio.run(
            ResidentReporter(fake_agent).generate_structured_community_brief(use_llm_polish=False)
        )
        assert "Live Proposal (open)" in live_brief
        assert "Available: 300.00 STATER" in live_brief
        assert "Locked: 50.00 STATER" in live_brief
        assert "Overall Score: 91.50 / 100.00" in live_brief
