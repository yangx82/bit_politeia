# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M2 — Tree Blockchain, Stater Consensus Economy,
Decoupled Multi-Dimensional Reputation & Fail-Closed P2P Routing.

100% deterministic offline unit & integration tests:
- Real CryptoService RSA/PEM keypairs (isolated per test in tmp_path).
- Zero live LLM calls, zero network calls, zero writes to backend/data/.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import math
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.p2p_community.blockchain import (
    ArchiveChain,
    ArchiveManager,
    Block,
    GroupSummaryBlock,
    GroupSummaryChain,
)
from app.p2p_community.economy import (
    ConsensusTicket,
    Ledger,
    SettlementProof,
    Transaction,
)
from app.p2p_community.governance import GovernanceManager
from app.p2p_community.message_protocol import MessageProtocol, MessageType, SignedMessage
from app.p2p_community.models import Group, Node
from app.p2p_community.reputation import (
    DEFAULT_DIMENSION_WEIGHTS,
    REPUTATION_DIMENSIONS,
    Evaluation,
    ReputationManager,
    is_canonical_dimensions,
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
    group_id: str = "grp_m2",
    context_id: str = "aip_001",
    payee_id: str = "author_1",
    proposer_id: str = "author_1",
    total_nodes: int = 4,
    evaluator_ids: list[str] | None = None,
    suggested_amount: float = 100.0,
    ticket_id: str = "tkt_001",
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


@pytest.fixture
def isolated_m2_p2p(tmp_path, monkeypatch):
    """Isolate P2PService and AgentService singletons with real M2 managers in tmp_path."""
    orig_init = p2p_service._initialized
    orig_local = p2p_service.local_node
    orig_nm = p2p_service.network_manager
    orig_proto = p2p_service.message_protocol
    orig_sig_ids = set(p2p_service.processed_signaling_ids)
    orig_gov = agent_service.governance_manager
    orig_archive = getattr(agent_service, "archive_manager", None)
    orig_ledger = getattr(agent_service, "ledger", None)
    orig_rep = getattr(agent_service, "reputation_manager", None)

    p2p_service.security_guard.reset()
    p2p_service.processed_signaling_ids.clear()
    monkeypatch.setattr(agent_service, "_save_system_state", lambda: None)
    monkeypatch.setattr(agent_service, "_get_auxiliary_llm", lambda max_tokens=20: None)

    local_crypto, local_id, local_proto = _make_node_env(tmp_path, "local")
    core_crypto, core_id, core_proto = _make_node_env(tmp_path, "core")
    peer_crypto, peer_id, peer_proto = _make_node_env(tmp_path, "peer")
    outsider_crypto, outsider_id, outsider_proto = _make_node_env(tmp_path, "outsider")

    group_id = "grp_m2_wire"
    nm = MagicMock()
    nm.groups = {}
    nm.nodes = {}
    nm.route_message = AsyncMock(return_value=True)
    nm._gossip_broadcast = AsyncMock(return_value=True)

    grp = Group(group_id=group_id, level=1, name="M2 Wire Group")
    grp.update_core_nodes([core_id])
    for nid in (local_id, core_id, peer_id):
        grp.add_member(nid)
    nm.groups[group_id] = grp

    for nid, cr, label in (
        (local_id, local_crypto, "Local"),
        (core_id, core_crypto, "Core"),
        (peer_id, peer_crypto, "Peer"),
    ):
        node = Node(nid, nm, cr.get_public_key_string(), label)
        node.group_ids.add(group_id)
        nm.nodes[nid] = node

    p2p_service._initialized = True
    p2p_service.local_node = nm.nodes[local_id]
    p2p_service.network_manager = nm
    p2p_service.message_protocol = local_proto

    gm = GovernanceManager(node_id=local_id, storage_path=str(tmp_path / "gov_m2.json"))
    # Register group core nodes in governance manager via its internal group mapping or mock
    monkeypatch.setattr(gm, "get_core_node_ids", lambda gid: [core_id] if gid == group_id else [])

    archive_mgr = ArchiveManager(local_id, data_dir=tmp_path / "archive_m2", persist=True)
    ledger = Ledger(
        storage_path=str(tmp_path / "ledger_m2.json"),
        crypto_service=local_crypto,
        require_signatures=True,
        require_consensus_mint=True,
        public_key_resolver=lambda nid: nm.nodes[nid].public_key if nid in nm.nodes else None,
        core_node_resolver=lambda gid: [core_id] if gid == group_id else [],
    )
    rep_mgr = ReputationManager(
        node_id=local_id,
        storage_path=str(tmp_path / "rep_m2.json"),
        crypto_service=local_crypto,
        require_signatures=True,
    )

    agent_service.governance_manager = gm
    agent_service.archive_manager = archive_mgr
    agent_service.ledger = ledger
    agent_service.reputation_manager = rep_mgr

    forward_spy = AsyncMock(return_value=None)
    monkeypatch.setattr(p2p_service, "_forward_governance_message", forward_spy)

    yield {
        "tmp_path": tmp_path,
        "group_id": group_id,
        "nm": nm,
        "grp": grp,
        "gm": gm,
        "archive": archive_mgr,
        "ledger": ledger,
        "rep": rep_mgr,
        "forward_spy": forward_spy,
        "local": (local_crypto, local_id, local_proto),
        "core": (core_crypto, core_id, core_proto),
        "peer": (peer_crypto, peer_id, peer_proto),
        "outsider": (outsider_crypto, outsider_id, outsider_proto),
    }

    p2p_service.security_guard.reset()
    p2p_service._initialized = orig_init
    p2p_service.local_node = orig_local
    p2p_service.network_manager = orig_nm
    p2p_service.message_protocol = orig_proto
    p2p_service.processed_signaling_ids = orig_sig_ids
    agent_service.governance_manager = orig_gov
    agent_service.archive_manager = orig_archive
    agent_service.ledger = orig_ledger
    agent_service.reputation_manager = orig_rep


# ---------------------------------------------------------------------------
# 1. Blockchain: Node Signed Chain & GroupSummaryBlock Tests
# ---------------------------------------------------------------------------

def test_block_sign_verify_tamper_and_legacy_compat(tmp_path):
    alice_crypto, _, _ = _make_node_env(tmp_path, "blk_alice")
    bob_crypto, _, _ = _make_node_env(tmp_path, "blk_bob")
    alice_pem = alice_crypto.get_public_key_string()
    bob_pem = bob_crypto.get_public_key_string()

    blk = Block(index=1, prev_hash="abc", timestamp=1700000001.5, data={"tx_count": 3})
    blk.sign(alice_crypto, signer_public_key=alice_pem)
    assert blk.hash == blk.calculate_hash()
    assert blk.verify_signature(alice_crypto, expected_public_key=alice_pem) is True

    # Tampered data invalidates signature
    tampered = Block.from_dict(blk.to_dict())
    tampered.data["tx_count"] = 999
    assert tampered.verify_signature(alice_crypto) is False

    # Wrong expected_public_key invalidates signature
    assert blk.verify_signature(alice_crypto, expected_public_key=bob_pem) is False

    # Forged signature invalidates
    forged = Block.from_dict(blk.to_dict())
    forged.signature = "Zm9yZ2Vk"
    assert forged.verify_signature(alice_crypto) is False

    # Missing signature invalidates
    unsigned = Block.from_dict(blk.to_dict())
    unsigned.signature = ""
    assert unsigned.verify_signature(alice_crypto) is False

    # Non-PEM signer_public_key invalidates
    bad_key = Block.from_dict(blk.to_dict())
    bad_key.signer_public_key = "not-a-pem-key"
    assert bad_key.verify_signature(alice_crypto) is False

    # Fail-closed when crypto_service lacks verify_signature or returns non-bool truthy
    assert blk.verify_signature(SimpleNamespace()) is False
    truthy_mock = SimpleNamespace(verify_signature=lambda m, s, p: "yes")
    assert blk.verify_signature(truthy_mock) is False

    # Legacy dict without signer_public_key deserializes cleanly without mutating input
    legacy_raw = {"index": 1, "prev_hash": "0", "timestamp": 100.0, "data": {"k": "v"}}
    snapshot = copy.deepcopy(legacy_raw)
    legacy_blk = Block.from_dict(legacy_raw)
    assert legacy_raw == snapshot
    assert legacy_blk.signer_public_key == ""
    assert legacy_blk.signature == ""


def test_archive_chain_validation_signatures_and_persistence(tmp_path):
    node_crypto, node_id, _ = _make_node_env(tmp_path, "chain_node")
    other_crypto, _, _ = _make_node_env(tmp_path, "chain_other")
    node_pem = node_crypto.get_public_key_string()
    other_pem = other_crypto.get_public_key_string()

    db_file = tmp_path / "node_chain.json"
    chain = ArchiveChain(node_id, db_path=db_file, persist=True)
    chain.add_block({"event": "day1"}, crypto_service=node_crypto)
    chain.add_block({"event": "day2"}, crypto_service=node_crypto)

    assert chain.validate_chain(crypto_service=node_crypto, require_signatures=True, expected_public_key=node_pem) is True
    assert chain.validate_chain(crypto_service=node_crypto, require_signatures=True, expected_public_key=other_pem) is False
    assert chain.validate_chain(crypto_service=SimpleNamespace(), require_signatures=True) is False

    # Reload from disk preserves validity
    reloaded = ArchiveChain(node_id, db_path=db_file, persist=True)
    assert len(reloaded.chain) == 3
    assert reloaded.validate_chain(crypto_service=node_crypto, require_signatures=True, expected_public_key=node_pem) is True

    # Tampered hash rejected
    bad_hash = ArchiveChain(node_id, persist=False)
    bad_hash.add_block({"a": 1}, crypto_service=node_crypto)
    bad_hash.chain[1].hash = "deadbeef"
    assert bad_hash.validate_chain() is False

    # Tampered signed block rejected even when require_signatures=False (if crypto_service given)
    bad_sig = ArchiveChain(node_id, persist=False)
    bad_sig.add_block({"a": 1}, crypto_service=node_crypto)
    bad_sig.chain[1].data["a"] = 2
    bad_sig.chain[1].hash = bad_sig.chain[1].calculate_hash()
    assert bad_sig.validate_chain(crypto_service=node_crypto, require_signatures=False) is False

    # Missing signature rejected under require_signatures=True
    unsigned_chain = ArchiveChain(node_id, persist=False)
    unsigned_chain.add_block({"unsigned": True})
    assert unsigned_chain.validate_chain(require_signatures=False) is True
    assert unsigned_chain.validate_chain(crypto_service=node_crypto, require_signatures=True) is False

    # Legacy hash spacing accepted for unsigned block only when require_signatures=False
    legacy_chain = ArchiveChain(node_id, persist=False)
    b1 = Block(index=1, prev_hash=legacy_chain.chain[0].hash, timestamp=1700000005.0, data={"legacy": True})
    b1.hash = b1._calculate_legacy_hash()
    legacy_chain.chain.append(b1)
    assert legacy_chain.validate_chain(require_signatures=False) is True
    assert legacy_chain.validate_chain(crypto_service=node_crypto, require_signatures=True) is False


def test_group_summary_block_and_chain_enforcement(tmp_path):
    core_crypto, core_id, _ = _make_node_env(tmp_path, "sum_core")
    peer_crypto, peer_id, _ = _make_node_env(tmp_path, "sum_peer")
    core_pem = core_crypto.get_public_key_string()
    peer_pem = peer_crypto.get_public_key_string()

    tips_a = {"node_b": "hash_b", "node_a": "hash_a"}
    tips_b = {"node_a": "hash_a", "node_b": "hash_b"}
    assert GroupSummaryBlock.compute_summary_digest(tips_a) == GroupSummaryBlock.compute_summary_digest(tips_b)

    mgr_core = ArchiveManager(core_id, data_dir=tmp_path / "mgr_core", persist=True)
    mgr_peer = ArchiveManager(peer_id, data_dir=tmp_path / "mgr_peer", persist=True)

    s0 = mgr_core.create_group_summary("grp_1", tips_a, core_id, core_pem, core_crypto, timestamp=1000.0)
    assert s0.epoch == 0 and s0.prev_summary_hash == "0"
    ok, reason = s0.verify(core_crypto, expected_core_node_ids={core_id}, expected_public_key=core_pem)
    assert ok is True and reason == "ok"

    # Tampered summary_digest
    bad_digest = GroupSummaryBlock.from_dict(s0.to_dict())
    bad_digest.summary_digest = "0" * 64
    assert bad_digest.verify(core_crypto)[0] is False

    # Tampered hash
    bad_hash = GroupSummaryBlock.from_dict(s0.to_dict())
    bad_hash.hash = "f" * 64
    assert bad_hash.verify(core_crypto)[0] is False

    # Forged signature
    bad_sig = GroupSummaryBlock.from_dict(s0.to_dict())
    bad_sig.signature = "ZmFrZQ=="
    assert bad_sig.verify(core_crypto)[0] is False

    # Unauthorized core node (and empty allowlist)
    assert s0.verify(core_crypto, expected_core_node_ids={peer_id}) == (False, "unauthorized_core_node")
    assert s0.verify(core_crypto, expected_core_node_ids=set()) == (False, "unauthorized_core_node")
    assert s0.verify(core_crypto, expected_public_key=peer_pem) == (False, "core_public_key_mismatch")
    assert s0.verify(SimpleNamespace()) == (False, "crypto_service_unavailable")

    # Invalid packet must NOT pollute ArchiveManager.group_summaries
    bad_incoming = GroupSummaryBlock.from_dict({**s0.to_dict(), "group_id": "grp_ghost", "signature": "bad"})
    assert mgr_peer.ingest_group_summary(bad_incoming, core_crypto, expected_core_node_ids={core_id})[0] is False
    assert "grp_ghost" not in mgr_peer.group_summaries

    # Valid epoch 0 ingestion succeeds; duplicate rejected
    assert mgr_peer.ingest_group_summary(s0.to_dict(), core_crypto, expected_core_node_ids={core_id}) == (True, "ok")
    assert mgr_peer.ingest_group_summary(s0.to_dict(), core_crypto, expected_core_node_ids={core_id}) == (False, "duplicate_summary")

    # Epoch conflict (different summary at epoch 0) rejected
    conflict_s0 = GroupSummaryBlock(
        group_id="grp_1",
        epoch=0,
        prev_summary_hash="0",
        member_chain_tips={"node_a": "different_hash"},
        summary_digest=GroupSummaryBlock.compute_summary_digest({"node_a": "different_hash"}),
        core_node_id=core_id,
        core_public_key=core_pem,
        timestamp=1001.0,
    )
    conflict_s0.sign(core_crypto)
    assert mgr_peer.ingest_group_summary(conflict_s0, core_crypto, expected_core_node_ids={core_id}) == (False, "epoch_conflict")

    # Non-monotonic epoch (skipping epoch 1 -> 2) rejected
    skipped = GroupSummaryBlock(
        group_id="grp_1",
        epoch=2,
        prev_summary_hash=s0.hash,
        member_chain_tips=tips_a,
        summary_digest=GroupSummaryBlock.compute_summary_digest(tips_a),
        core_node_id=core_id,
        core_public_key=core_pem,
        timestamp=1002.0,
    )
    skipped.sign(core_crypto)
    assert mgr_peer.ingest_group_summary(skipped, core_crypto, expected_core_node_ids={core_id}) == (False, "non_monotonic_epoch")

    # Wrong prev_summary_hash at epoch 1 rejected
    bad_prev = GroupSummaryBlock(
        group_id="grp_1",
        epoch=1,
        prev_summary_hash="wrong_prev",
        member_chain_tips=tips_a,
        summary_digest=GroupSummaryBlock.compute_summary_digest(tips_a),
        core_node_id=core_id,
        core_public_key=core_pem,
        timestamp=1003.0,
    )
    bad_prev.sign(core_crypto)
    assert mgr_peer.ingest_group_summary(bad_prev, core_crypto, expected_core_node_ids={core_id}) == (False, "prev_summary_hash_mismatch")

    # Valid epoch 1 succeeds & chain validates after disk reload
    s1 = mgr_core.create_group_summary("grp_1", {"node_a": "hash_a2"}, core_id, core_pem, core_crypto, timestamp=1004.0)
    assert s1.epoch == 1 and s1.prev_summary_hash == s0.hash
    assert mgr_peer.ingest_group_summary(s1, core_crypto, expected_core_node_ids={core_id}) == (True, "ok")
    assert mgr_peer.group_summaries["grp_1"].validate_chain(core_crypto, expected_core_node_ids={core_id}) is True

    reloaded_chain = GroupSummaryChain("grp_1", storage_path=mgr_peer.group_summaries["grp_1"].storage_path)
    assert len(reloaded_chain.chain) == 2
    assert reloaded_chain.validate_chain(core_crypto, expected_core_node_ids={core_id}) is True

    # Initial epoch != 0 rejected on fresh chain
    fresh_chain = GroupSummaryChain("grp_1")
    assert fresh_chain.ingest_summary_block(s1, core_crypto, expected_core_node_ids={core_id}) == (False, "invalid_initial_epoch")

    # generate_report carries signature metadata
    mgr_core.create_daily_archive([], [], [], [], crypto_service=core_crypto)
    report = mgr_core.generate_report()
    assert report["signature"] and report["signer_public_key"] == core_pem


# ---------------------------------------------------------------------------
# 2. Economy: Signed Transactions, ConsensusTicket v1.1 §7, SettlementProof
# ---------------------------------------------------------------------------

def test_consensus_ticket_v11_thresholds_and_auth(tmp_path):
    core_crypto, core_id, _ = _make_node_env(tmp_path, "econ_core")
    other_crypto, other_id, _ = _make_node_env(tmp_path, "econ_other")
    core_pem = core_crypto.get_public_key_string()
    other_pem = other_crypto.get_public_key_string()

    # Valid ticket: 4 total nodes, 3 distinct non-proposer evaluators
    t_ok = _make_signed_ticket(core_crypto, core_id)
    assert t_ok.verify(core_crypto, expected_core_node_ids={core_id}, expected_public_key=core_pem) == (True, "ok")

    # total_nodes < 4 rejected
    t_small = _make_signed_ticket(core_crypto, core_id, total_nodes=3)
    ok, reason = t_small.verify(core_crypto, expected_core_node_ids={core_id})
    assert ok is False and "insufficient_total_nodes" in reason

    # Duplicate evaluators reduce unique count below 3
    t_dup = _make_signed_ticket(core_crypto, core_id, evaluator_ids=["e1", "e1", "e2"])
    ok, reason = t_dup.verify(core_crypto, expected_core_node_ids={core_id})
    assert ok is False and "insufficient_evaluators" in reason

    # Self-evaluation by proposer excluded
    t_self = _make_signed_ticket(core_crypto, core_id, proposer_id="author_1", evaluator_ids=["author_1", "e1", "e2"])
    ok, reason = t_self.verify(core_crypto, expected_core_node_ids={core_id})
    assert ok is False and "insufficient_evaluators" in reason

    # When proposer_id empty, payee_id is excluded from evaluator quorum
    t_payee_self = _make_signed_ticket(
        core_crypto, core_id, proposer_id="", payee_id="author_1", evaluator_ids=["author_1", "e1", "e2"]
    )
    ok, reason = t_payee_self.verify(core_crypto, expected_core_node_ids={core_id})
    assert ok is False and "insufficient_evaluators" in reason

    # Unauthorized core node / empty allowlist / wrong key / tampered amount / no verify_signature
    assert t_ok.verify(core_crypto, expected_core_node_ids={other_id}) == (False, "unauthorized_core_node")
    assert t_ok.verify(core_crypto, expected_core_node_ids=set()) == (False, "unauthorized_core_node")
    assert t_ok.verify(core_crypto, expected_public_key=other_pem) == (False, "core_public_key_mismatch")
    assert t_ok.verify(SimpleNamespace()) == (False, "crypto_service_unavailable")

    tampered = ConsensusTicket.from_dict({**t_ok.to_dict(), "suggested_amount": 99999.0})
    assert tampered.verify(core_crypto, expected_core_node_ids={core_id}) == (False, "invalid_signature")


def test_ledger_signatures_double_spend_settlement_and_rlock(tmp_path):
    core_crypto, core_id, _ = _make_node_env(tmp_path, "ld_core")
    alice_crypto, alice_id, _ = _make_node_env(tmp_path, "ld_alice")
    bob_crypto, bob_id, _ = _make_node_env(tmp_path, "ld_bob")
    core_pem = core_crypto.get_public_key_string()
    alice_pem = alice_crypto.get_public_key_string()

    pubkeys = {
        core_id: core_pem,
        alice_id: alice_pem,
        bob_id: bob_crypto.get_public_key_string(),
    }

    core_ledger = Ledger(
        storage_path=str(tmp_path / "core_ledger.json"),
        crypto_service=core_crypto,
        require_signatures=True,
        require_consensus_mint=True,
        public_key_resolver=pubkeys.get,
        core_node_resolver=lambda gid: {core_id} if gid == "grp_m2" else set(),
    )
    peer_ledger = Ledger(
        storage_path=str(tmp_path / "peer_ledger.json"),
        crypto_service=bob_crypto,
        require_signatures=True,
        require_consensus_mint=True,
        public_key_resolver=pubkeys.get,
        core_node_resolver=lambda gid: {core_id} if gid == "grp_m2" else set(),
    )

    # Strict ledger rejects ticketless system mint
    tx_no_ticket = Transaction(
        transaction_id="mint_bare", payer_id="system", payee_id=alice_id, amount=100.0, details="no ticket", category="MINT"
    )
    assert core_ledger.verify_transaction(tx_no_ticket) is False
    assert core_ledger.record_transaction(tx_no_ticket) is False

    # Ticket amount bound enforced (150 > 100)
    ticket = _make_signed_ticket(
        core_crypto, core_id, group_id="grp_m2", context_id="aip_mint_1", payee_id=alice_id, proposer_id=alice_id, suggested_amount=100.0
    )
    tx_over = Transaction(
        transaction_id="mint_over",
        payer_id="system",
        payee_id=alice_id,
        amount=150.0,
        details="over bound",
        category="MINT",
        context_id="aip_mint_1",
        consensus_ticket=ticket.to_dict(),
    )
    ok, proof, reason = core_ledger.issue_settlement(tx_over, "grp_m2", core_id, core_pem, core_crypto)
    assert ok is False and proof is None and reason == "amount_exceeds_ticket"

    # Valid consensus mint settlement & peer sync
    tx_mint = Transaction(
        transaction_id="mint_1",
        payer_id="system",
        payee_id=alice_id,
        amount=100.0,
        details="reward",
        category="MINT",
        context_id="aip_mint_1",
        consensus_ticket=ticket.to_dict(),
    )
    ok, mint_proof, reason = core_ledger.issue_settlement(tx_mint, "grp_m2", core_id, core_pem, core_crypto)
    assert ok is True and mint_proof is not None and reason == "ok"
    assert core_ledger.get_balance(alice_id) == 100.0

    # Peer rejects REJECTED proof, mismatched tx_id, ticket_group_mismatch, unauthorized core, forged proof
    rejected_proof = SettlementProof(
        settlement_id="sp_rej", transaction_id=tx_mint.transaction_id, group_id="grp_m2", core_node_id=core_id, core_public_key=core_pem, status="REJECTED", reason="no"
    )
    rejected_proof.sign(core_crypto)
    assert peer_ledger.apply_settlement(tx_mint.to_dict(), rejected_proof.to_dict(), bob_crypto)[0] is False
    assert peer_ledger.apply_settlement(
        {**tx_mint.to_dict(), "transaction_id": "other_tx"}, mint_proof.to_dict(), bob_crypto
    ) == (False, "settlement_tx_id_mismatch")
    assert peer_ledger.apply_settlement(
        tx_mint.to_dict(),
        {**mint_proof.to_dict(), "signature": "Zm9yZ2Vk"},
        bob_crypto,
        expected_core_node_ids={core_id},
        expected_public_key=core_pem,
    ) == (False, "invalid_signature")
    assert peer_ledger.apply_settlement(
        tx_mint.to_dict(), mint_proof.to_dict(), bob_crypto, expected_core_node_ids={bob_id}
    ) == (False, "unauthorized_core_node")

    # Valid atomic peer apply_settlement succeeds; replay rejected
    assert peer_ledger.apply_settlement(
        tx_mint.to_dict(), mint_proof.to_dict(), bob_crypto, expected_core_node_ids={core_id}, expected_public_key=core_pem
    ) == (True, "ok")
    assert peer_ledger.get_balance(alice_id) == 100.0
    assert peer_ledger.apply_settlement(
        tx_mint.to_dict(), mint_proof.to_dict(), bob_crypto, expected_core_node_ids={core_id}, expected_public_key=core_pem
    ) == (False, "duplicate_transaction_id")

    # Signed peer-to-peer transfer: unsigned, forged, insufficient funds all rejected
    tx_bad_sig = Transaction(transaction_id="tx_bad", payer_id=alice_id, payee_id=bob_id, amount=10.0, details="forged")
    tx_bad_sig.sign(bob_crypto, payer_public_key=alice_pem)
    assert core_ledger.issue_settlement(tx_bad_sig, "grp_m2", core_id, core_pem, core_crypto)[0] is False

    tx_overdraft = Transaction(transaction_id="tx_ov", payer_id=alice_id, payee_id=bob_id, amount=500.0, details="too much")
    tx_overdraft.sign(alice_crypto, payer_public_key=alice_pem)
    assert core_ledger.issue_settlement(tx_overdraft, "grp_m2", core_id, core_pem, core_crypto) == (False, None, "insufficient_funds")

    # Valid signed transfer settles on core & peer; settlement_proof excluded from payer signable content
    tx_xfer = Transaction(transaction_id="tx_ok_1", payer_id=alice_id, payee_id=bob_id, amount=40.0, details="thanks")
    tx_xfer.sign(alice_crypto, payer_public_key=alice_pem)
    orig_signable = tx_xfer.get_signable_content()
    ok, xfer_proof, reason = core_ledger.issue_settlement(tx_xfer, "grp_m2", core_id, core_pem, core_crypto)
    assert ok is True and xfer_proof is not None and reason == "ok"
    assert tx_xfer.get_signable_content() == orig_signable  # settlement_proof excluded
    assert peer_ledger.apply_settlement(tx_xfer.to_dict(), xfer_proof.to_dict(), bob_crypto) == (True, "ok")
    assert peer_ledger.get_balance(alice_id) == 60.0
    assert peer_ledger.get_balance(bob_id) == 40.0

    # ingest_mint_transaction rejects non-mint tx and accepts fresh consensus mint once
    assert peer_ledger.ingest_mint_transaction(tx_xfer.to_dict(), bob_crypto) == (False, "not_a_mint_transaction")
    t2 = _make_signed_ticket(
        core_crypto, core_id, group_id="grp_m2", context_id="aip_mint_2", payee_id=bob_id, proposer_id=bob_id, suggested_amount=25.0, ticket_id="tkt_2"
    )
    tx_mint2 = Transaction(
        transaction_id="mint_2", payer_id="system", payee_id=bob_id, amount=25.0, details="r2", category="MINT", context_id="aip_mint_2", consensus_ticket=t2.to_dict()
    )
    assert peer_ledger.ingest_mint_transaction(tx_mint2.to_dict(), bob_crypto, expected_core_node_ids={core_id}) == (True, "ok")
    assert peer_ledger.ingest_mint_transaction(tx_mint2.to_dict(), bob_crypto, expected_core_node_ids={core_id}) == (False, "duplicate_transaction_id")
    assert peer_ledger.get_balance(bob_id) == 65.0

    # Invalid amounts (bool, NaN, inf, <=0) rejected
    for bad_amt in (True, float("nan"), float("inf"), 0.0, -5.0):
        tx_bad_amt = Transaction(transaction_id=f"bad_{bad_amt}", payer_id=alice_id, payee_id=bob_id, amount=bad_amt, details="x")
        tx_bad_amt.sign(alice_crypto, payer_public_key=alice_pem)
        assert core_ledger.record_transaction(tx_bad_amt) is False

    # RLock safety & concurrent double-spend prevention (no deadlock!)
    def attempt_spend(i: int):
        t = Transaction(transaction_id=f"race_tx_{i}", payer_id=alice_id, payee_id=bob_id, amount=50.0, details="race")
        t.sign(alice_crypto, payer_public_key=alice_pem)
        return core_ledger.record_transaction(t)

    # Alice has 60.0 -> at most 1 of 6 concurrent 50.0 spends may succeed
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(attempt_spend, range(6)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 5
    assert core_ledger.get_balance(alice_id) == 10.0

    # Also confirm reload preserves balances and transactions
    reloaded = Ledger(storage_path=str(tmp_path / "peer_ledger.json"))
    assert reloaded.get_balance(alice_id) == 60.0
    assert reloaded.get_balance(bob_id) == 65.0
    assert reloaded.has_transaction_id("tx_ok_1") is True


# ---------------------------------------------------------------------------
# 3. Reputation: Canonical 4 Dims, Anti-Inflation, Strict Stater Decoupling
# ---------------------------------------------------------------------------

def test_reputation_validation_signatures_and_anti_inflation(tmp_path):
    assert REPUTATION_DIMENSIONS == (
        "expertise",
        "review_reliability",
        "community_contribution",
        "research_impact",
    )
    assert math.isclose(sum(DEFAULT_DIMENSION_WEIGHTS.values()), 1.0)
    assert is_canonical_dimensions(_canonical_scores(75)) is True
    assert is_canonical_dimensions({"expertise": 75}) is False

    a_crypto, a_id, _ = _make_node_env(tmp_path, "rep_a")
    b_crypto, b_id, _ = _make_node_env(tmp_path, "rep_b")
    c_crypto, c_id, _ = _make_node_env(tmp_path, "rep_c")
    a_pem = a_crypto.get_public_key_string()
    b_pem = b_crypto.get_public_key_string()
    c_pem = c_crypto.get_public_key_string()

    rep = ReputationManager(node_id=a_id, storage_path=str(tmp_path / "rep.json"), require_signatures=True)

    # Self-rating rejected
    assert rep.submit_evaluation(a_id, a_id, _canonical_scores(100), rater_public_key=a_pem, crypto_service=a_crypto) is None

    # Invalid scores rejected (empty, bool, NaN, inf, out-of-range, string, empty dim)
    for bad_scores in (
        {},
        {"expertise": True},
        {"expertise": float("nan")},
        {"expertise": float("inf")},
        {"expertise": float("-inf")},
        {"expertise": -0.1},
        {"expertise": 100.1},
        {"expertise": "90"},
        {"": 50},
    ):
        assert rep.submit_evaluation(a_id, b_id, bad_scores, rater_public_key=a_pem, crypto_service=a_crypto) is None

    # Unsigned rejected when require_signatures=True
    assert rep.submit_evaluation(a_id, b_id, _canonical_scores(80)) is None

    # ingest_signed_evaluation fail-closed checks
    ev = Evaluation(
        evaluation_id="ev_1",
        rater_id=a_id,
        target_id=b_id,
        group_id="grp_rep",
        scores=_canonical_scores(80),
        timestamp=datetime.now(UTC),
    )
    ev.sign(a_crypto, rater_public_key=a_pem)

    # Missing timestamp rejected
    no_ts = ev.to_dict()
    del no_ts["timestamp"]
    assert rep.ingest_signed_evaluation(no_ts, a_crypto) == (False, "missing_timestamp")

    # Unauthorized rater rejected (incl. empty set)
    assert rep.ingest_signed_evaluation(ev.to_dict(), a_crypto, allowed_group_members={b_id}) == (False, "unauthorized_rater")
    assert rep.ingest_signed_evaluation(ev.to_dict(), a_crypto, allowed_group_members=set()) == (False, "unauthorized_rater")

    # Public key mismatch & forged sig rejected
    assert rep.ingest_signed_evaluation(ev.to_dict(), a_crypto, expected_public_key=b_pem) == (False, "public_key_mismatch")
    forged = {**ev.to_dict(), "scores": _canonical_scores(100)}
    assert rep.ingest_signed_evaluation(forged, a_crypto, expected_public_key=a_pem) == (False, "invalid_signature")

    # Valid ingest succeeds; duplicate returns duplicate_evaluation_id; forged replay returns invalid_signature
    assert rep.ingest_signed_evaluation(ev.to_dict(), a_crypto, expected_public_key=a_pem, allowed_group_members={a_id, b_id}) == (True, "ok")
    assert rep.ingest_signed_evaluation(ev.to_dict(), a_crypto, expected_public_key=a_pem) == (False, "duplicate_evaluation_id")
    assert rep.ingest_signed_evaluation(forged, a_crypto, expected_public_key=a_pem) == (False, "invalid_signature")

    # Spam-flood anti-inflation: 1 rater (c) floods 50 ratings of 0.0; honest peer (a) gave 100.0
    rep_spam = ReputationManager(node_id="spam_test")
    base_ts = datetime.now(UTC) - timedelta(hours=2)
    e_honest = Evaluation(
        evaluation_id="honest_1", rater_id=a_id, target_id=b_id, group_id="grp_rep", scores=_canonical_scores(100.0), timestamp=base_ts
    )
    e_honest.sign(a_crypto, rater_public_key=a_pem)
    assert rep_spam.ingest_signed_evaluation(e_honest, a_crypto)[0] is True

    for i in range(50):
        e_spam = Evaluation(
            evaluation_id=f"spam_{i}",
            rater_id=c_id,
            target_id=b_id,
            group_id="grp_rep",
            scores=_canonical_scores(0.0),
            timestamp=base_ts + timedelta(seconds=i + 1),
        )
        e_spam.sign(c_crypto, rater_public_key=c_pem)
        assert rep_spam.ingest_signed_evaluation(e_spam, c_crypto)[0] is True

    # With latest_per_rater=True (default): (100 + 0) / 2 == 50.0 (flood neutralized!)
    assert rep_spam.get_overall_score(b_id, group_id="grp_rep", latest_per_rater=True) == pytest.approx(50.0)
    # Without dedup: 100 / 51 < 2.0
    assert rep_spam.get_overall_score(b_id, group_id="grp_rep", latest_per_rater=False) < 2.0

    # merge_evaluations reports accepted / duplicates / rejected accurately
    pubkeys = {a_id: a_pem, b_id: b_pem, c_id: c_pem}
    rep_dst = ReputationManager(node_id="dst")
    batch = rep_spam.get_sync_snapshot(group_id="grp_rep") + [
        ev.to_dict(),  # valid new (different eval_id)
        forged,  # forged sig
        {**ev.to_dict(), "rater_id": "unknown_node", "evaluation_id": "unk_1"},  # unresolvable pubkey
    ]
    counts1 = rep_dst.merge_evaluations(batch, a_crypto, public_key_resolver=pubkeys.get)
    assert counts1 == {"accepted": 52, "rejected": 2, "duplicates": 0}
    counts2 = rep_dst.merge_evaluations([ev.to_dict()], a_crypto, public_key_resolver=pubkeys.get)
    assert counts2 == {"accepted": 0, "rejected": 0, "duplicates": 1}


def test_reputation_strictly_decoupled_from_stater_balance(tmp_path):
    """Identical evaluations produce identical reputation & rankings regardless of 0 vs 1,000,000 Stater."""
    r1_c, r1_id, _ = _make_node_env(tmp_path, "dec_r1")
    r2_c, r2_id, _ = _make_node_env(tmp_path, "dec_r2")
    poor_id = "node_zero_stater"
    whale_id = "node_million_stater"

    # Set up Ledger with extreme wealth disparity: 0 vs 1,000,000 Stater
    ledger = Ledger(storage_path=None)
    ledger.credit(whale_id, 1_000_000.0)
    assert ledger.get_balance(poor_id) == 0.0
    assert ledger.get_balance(whale_id) == 1_000_000.0

    # Case A: Identical evaluations yield identical scores & tie regardless of balance
    rep_eq = ReputationManager(node_id="dec_eq")
    for target in (poor_id, whale_id):
        rep_eq.submit_evaluation(r1_id, target, _canonical_scores(82.0), group_id="g1", rater_public_key=r1_c.get_public_key_string(), crypto_service=r1_c)
        rep_eq.submit_evaluation(r2_id, target, _canonical_scores(74.0), group_id="g1", rater_public_key=r2_c.get_public_key_string(), crypto_service=r2_c)
    # Give r1 a baseline rep so weighted=True differs from unweighted=True
    rep_eq.submit_evaluation(r2_id, r1_id, _canonical_scores(90.0), group_id="g1", rater_public_key=r2_c.get_public_key_string(), crypto_service=r2_c)

    assert rep_eq.get_reputation(poor_id, group_id="g1") == rep_eq.get_reputation(whale_id, group_id="g1")
    assert rep_eq.get_overall_score(poor_id, group_id="g1", weighted=False) == rep_eq.get_overall_score(whale_id, group_id="g1", weighted=False)
    assert rep_eq.get_overall_score(poor_id, group_id="g1", weighted=True) == rep_eq.get_overall_score(whale_id, group_id="g1", weighted=True)

    # Case B: Higher-merit 0-Stater node strictly outranks low-merit 1,000,000-Stater whale
    rep_rank = ReputationManager(node_id="dec_rank")
    rep_rank.submit_evaluation(r1_id, poor_id, _canonical_scores(92.0), group_id="g1")
    rep_rank.submit_evaluation(r1_id, whale_id, _canonical_scores(35.0), group_id="g1")
    rankings = rep_rank.get_group_rankings([whale_id, poor_id], group_id="g1", weighted=True)
    assert rankings[0][0] == poor_id and rankings[0][1] == pytest.approx(92.0)
    assert rankings[1][0] == whale_id and rankings[1][1] == pytest.approx(35.0)

    # Static API invariant: ReputationManager has no balance/ledger/stater attributes
    rep_attrs = {a.lower() for a in dir(rep_rank)}
    assert not any(k in attr for attr in rep_attrs for k in ("ledger", "balance", "stater", "wealth"))


# ---------------------------------------------------------------------------
# 4. P2P Protocol Enums & Fail-Closed Routing Tests
# ---------------------------------------------------------------------------

def test_m2_message_type_enums():
    assert MessageType.BLOCK_SUMMARY.value == "block_summary"
    assert MessageType.TX_SETTLEMENT.value == "tx_settlement"
    assert MessageType.REPUTATION_EVAL.value == "reputation_eval"


@pytest.mark.asyncio
async def test_p2p_m2_block_summary_fail_closed_and_gossip(isolated_m2_p2p, monkeypatch):
    env = isolated_m2_p2p
    group_id = env["group_id"]
    core_crypto, core_id, core_proto = env["core"]
    _, peer_id, peer_proto = env["peer"]
    _, outsider_id, outsider_proto = env["outsider"]
    forward_spy = env["forward_spy"]

    summary = GroupSummaryBlock(
        group_id=group_id,
        epoch=0,
        prev_summary_hash="0",
        member_chain_tips={peer_id: "tip_hash_1"},
        summary_digest=GroupSummaryBlock.compute_summary_digest({peer_id: "tip_hash_1"}),
        core_node_id=core_id,
        core_public_key=core_crypto.get_public_key_string(),
        timestamp=datetime.now(UTC).timestamp(),
    )
    summary.sign(core_crypto)

    # 1. Missing PEM (unknown outsider) -> dropped
    outsider_msg = outsider_proto.create_message(outsider_id, group_id, MessageType.BLOCK_SUMMARY, summary.to_dict()).to_dict()
    await p2p_service.handle_p2p_message(outsider_msg)
    assert group_id not in env["archive"].group_summaries
    forward_spy.assert_not_called()

    # 2. Forged signature -> dropped
    forged_msg = core_proto.create_message(core_id, group_id, MessageType.BLOCK_SUMMARY, summary.to_dict()).to_dict()
    forged_msg["signature"] = "Zm9yZ2Vk"
    await p2p_service.handle_p2p_message(forged_msg)
    assert group_id not in env["archive"].group_summaries
    forward_spy.assert_not_called()

    # 3. Valid non-core peer sender -> dropped
    non_core_msg = peer_proto.create_message(peer_id, group_id, MessageType.BLOCK_SUMMARY, summary.to_dict()).to_dict()
    await p2p_service.handle_p2p_message(non_core_msg)
    assert group_id not in env["archive"].group_summaries
    forward_spy.assert_not_called()

    # 4. group_id mismatch -> dropped
    mismatch_msg = core_proto.create_message(core_id, "other_group", MessageType.BLOCK_SUMMARY, summary.to_dict()).to_dict()
    await p2p_service.handle_p2p_message(mismatch_msg)
    assert group_id not in env["archive"].group_summaries
    forward_spy.assert_not_called()

    # 5. Valid core-node BLOCK_SUMMARY -> ingested & gossip forwarded
    valid_msg = core_proto.create_message(core_id, group_id, MessageType.BLOCK_SUMMARY, summary.to_dict()).to_dict()
    await p2p_service.handle_p2p_message(valid_msg)
    await asyncio.sleep(0.02)
    assert group_id in env["archive"].group_summaries
    assert len(env["archive"].group_summaries[group_id].chain) == 1
    forward_spy.assert_called_once()

    # 6. Replay dropped by ReplayAndRateGuard
    await p2p_service.handle_p2p_message(valid_msg)
    await asyncio.sleep(0.02)
    assert forward_spy.call_count == 1


@pytest.mark.asyncio
async def test_p2p_m2_tx_settlement_fail_closed_and_gossip(isolated_m2_p2p):
    env = isolated_m2_p2p
    group_id = env["group_id"]
    core_crypto, core_id, core_proto = env["core"]
    _, peer_id, peer_proto = env["peer"]
    _, outsider_id, outsider_proto = env["outsider"]
    forward_spy = env["forward_spy"]

    ticket = _make_signed_ticket(
        core_crypto, core_id, group_id=group_id, context_id="aip_wire_1", payee_id=peer_id, proposer_id=peer_id, suggested_amount=80.0
    )
    tx = Transaction(
        transaction_id="wire_mint_1",
        payer_id="system",
        payee_id=peer_id,
        amount=80.0,
        details="wire reward",
        category="MINT",
        context_id="aip_wire_1",
        consensus_ticket=ticket.to_dict(),
    )
    proof = SettlementProof(
        settlement_id="wire_sp_1",
        transaction_id=tx.transaction_id,
        group_id=group_id,
        core_node_id=core_id,
        core_public_key=core_crypto.get_public_key_string(),
        status="SETTLED",
        reason="ok",
    )
    proof.sign(core_crypto)
    payload = {"group_id": group_id, "tx": tx.to_dict(), "settlement_proof": proof.to_dict()}

    # Unknown sender, forged signature, non-core sender -> dropped
    await p2p_service.handle_p2p_message(
        outsider_proto.create_message(outsider_id, group_id, MessageType.TX_SETTLEMENT, payload).to_dict()
    )
    forged = core_proto.create_message(core_id, group_id, MessageType.TX_SETTLEMENT, payload).to_dict()
    forged["signature"] = "Zm9yZ2Vk"
    await p2p_service.handle_p2p_message(forged)
    await p2p_service.handle_p2p_message(
        peer_proto.create_message(peer_id, group_id, MessageType.TX_SETTLEMENT, payload).to_dict()
    )
    assert env["ledger"].get_balance(peer_id) == 0.0
    forward_spy.assert_not_called()

    # Valid core TX_SETTLEMENT -> ingested & gossip forwarded
    valid_msg = core_proto.create_message(core_id, group_id, MessageType.TX_SETTLEMENT, payload).to_dict()
    await p2p_service.handle_p2p_message(valid_msg)
    await asyncio.sleep(0.02)
    assert env["ledger"].get_balance(peer_id) == 80.0
    forward_spy.assert_called_once()

    # Replay dropped
    await p2p_service.handle_p2p_message(valid_msg)
    await asyncio.sleep(0.02)
    assert env["ledger"].get_balance(peer_id) == 80.0
    assert forward_spy.call_count == 1


@pytest.mark.asyncio
async def test_p2p_m2_reputation_eval_fail_closed_relayed_and_gossip(isolated_m2_p2p):
    env = isolated_m2_p2p
    group_id = env["group_id"]
    core_crypto, core_id, core_proto = env["core"]
    peer_crypto, peer_id, peer_proto = env["peer"]
    _, local_id, _ = env["local"]
    outsider_crypto, outsider_id, outsider_proto = env["outsider"]
    forward_spy = env["forward_spy"]

    # Peer signs a valid evaluation targeting local_id
    ev = Evaluation(
        evaluation_id="wire_ev_1",
        rater_id=peer_id,
        target_id=local_id,
        group_id=group_id,
        scores=_canonical_scores(88.0),
        timestamp=datetime.now(UTC),
    )
    ev.sign(peer_crypto, rater_public_key=peer_crypto.get_public_key_string())

    # 1. Unknown envelope sender -> dropped
    await p2p_service.handle_p2p_message(
        outsider_proto.create_message(outsider_id, group_id, MessageType.REPUTATION_EVAL, ev.to_dict()).to_dict()
    )
    # 2. Forged inner eval wrapped in valid core envelope -> dropped
    forged_inner = {**ev.to_dict(), "scores": _canonical_scores(100.0)}
    await p2p_service.handle_p2p_message(
        core_proto.create_message(core_id, group_id, MessageType.REPUTATION_EVAL, forged_inner).to_dict()
    )
    # 3. Non-member rater wrapped in valid core envelope -> dropped
    outsider_ev = Evaluation(
        evaluation_id="wire_ev_out",
        rater_id=outsider_id,
        target_id=local_id,
        group_id=group_id,
        scores=_canonical_scores(99.0),
        timestamp=datetime.now(UTC),
    )
    outsider_ev.sign(outsider_crypto, rater_public_key=outsider_crypto.get_public_key_string())
    await p2p_service.handle_p2p_message(
        core_proto.create_message(core_id, group_id, MessageType.REPUTATION_EVAL, outsider_ev.to_dict()).to_dict()
    )
    assert len(env["rep"].evaluations) == 0
    forward_spy.assert_not_called()

    # 4. Valid direct peer eval -> ingested & gossip forwarded
    valid_msg = peer_proto.create_message(peer_id, group_id, MessageType.REPUTATION_EVAL, ev.to_dict()).to_dict()
    await p2p_service.handle_p2p_message(valid_msg)
    await asyncio.sleep(0.02)
    assert len(env["rep"].evaluations) == 1
    assert env["rep"].get_overall_score(local_id, group_id=group_id) == pytest.approx(88.0)
    forward_spy.assert_called_once()

    # 5. Replay dropped
    await p2p_service.handle_p2p_message(valid_msg)
    await asyncio.sleep(0.02)
    assert forward_spy.call_count == 1

    # 6. Valid core-relayed eval signed by peer -> ingested & gossip forwarded
    ev2 = Evaluation(
        evaluation_id="wire_ev_2",
        rater_id=peer_id,
        target_id=core_id,
        group_id=group_id,
        scores=_canonical_scores(91.0),
        timestamp=datetime.now(UTC),
    )
    ev2.sign(peer_crypto, rater_public_key=peer_crypto.get_public_key_string())
    relayed_msg = core_proto.create_message(core_id, group_id, MessageType.REPUTATION_EVAL, {"evaluation": ev2.to_dict()}).to_dict()
    await p2p_service.handle_p2p_message(relayed_msg)
    await asyncio.sleep(0.02)
    assert env["rep"].get_overall_score(core_id, group_id=group_id) == pytest.approx(91.0)
    assert forward_spy.call_count == 2


@pytest.mark.asyncio
async def test_p2p_broadcast_m2_event_and_missing_managers(isolated_m2_p2p):
    env = isolated_m2_p2p
    group_id = env["group_id"]
    core_crypto, core_id, core_proto = env["core"]
    forward_spy = env["forward_spy"]

    # Rejects non-M2 message types
    with pytest.raises(ValueError):
        await p2p_service.broadcast_m2_event(group_id, MessageType.PROPOSAL, {"x": 1})

    # Sends signed M2 message with gossip_forward=True
    res = await p2p_service.broadcast_m2_event(group_id, MessageType.BLOCK_SUMMARY, {"epoch": 0, "unique": "b1"})
    assert res is True
    env["nm"].route_message.assert_called_once()
    sent_msg = env["nm"].route_message.call_args.args[0]
    assert sent_msg.message_type == MessageType.BLOCK_SUMMARY
    assert env["nm"].route_message.call_args.kwargs.get("gossip_forward") is True

    # Gracefully skips (no gossip forward) when archive_manager is None
    agent_service.archive_manager = None
    summary = GroupSummaryBlock(
        group_id=group_id,
        epoch=0,
        prev_summary_hash="0",
        member_chain_tips={core_id: "h1"},
        summary_digest=GroupSummaryBlock.compute_summary_digest({core_id: "h1"}),
        core_node_id=core_id,
        core_public_key=core_crypto.get_public_key_string(),
        timestamp=datetime.now(UTC).timestamp(),
    )
    summary.sign(core_crypto)
    await p2p_service.handle_p2p_message(
        core_proto.create_message(core_id, group_id, MessageType.BLOCK_SUMMARY, summary.to_dict()).to_dict()
    )
    await asyncio.sleep(0.02)
    forward_spy.assert_not_called()
