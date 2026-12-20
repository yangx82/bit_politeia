# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M6 — Tree Blockchain Finality, Rejection Remediation,
Cross-Group Archive Backup & Core Handover.

100% deterministic offline unit & integration tests:
- Real CryptoService RSA/PEM keypairs (isolated per test in tmp_path).
- Isolated p2p_service / agent_service singletons per test.
- Zero live LLM calls, zero network calls, zero writes to backend/data/.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.p2p_community.archive_backup import (
    VALID_REMEDIATION_TYPES,
    ArchiveHandoverBundle,
    BackupReceipt,
    CrossGroupBackupManager,
    RejectionDirective,
    RejectionRegistry,
    RemediationRecord,
    select_backup_groups,
)
from app.p2p_community.blockchain import (
    VALID_SUMMARY_STATUSES,
    ArchiveManager,
    CommunityGlobalBlock,
    GlobalBlockChain,
    GroupSummaryBlock,
    _canonical_json,
)
from app.p2p_community.governance import GovernanceManager
from app.p2p_community.message_protocol import MessageProtocol, MessageType
from app.p2p_community.models import Group, Node
from app.p2p_community.security_guard import ReplayAndRateGuard
from app.services.agent_service import agent_service
from app.services.crypto_service import CryptoService
from app.services.p2p_service import p2p_service


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------

def _make_node_env(tmp_path: Path, name: str):
    crypto = CryptoService(key_dir=str(tmp_path / f"keys_{name}"))
    proto = MessageProtocol(crypto)
    return crypto, crypto.get_node_id(), proto


class _FakeNetworkManager:
    def __init__(self):
        self.groups: dict[str, Group] = {}
        self.nodes: dict[str, Node] = {}
        self.message_protocol = None
        self.route_message = AsyncMock(return_value=True)
        self._gossip_broadcast = AsyncMock(return_value=True)

    def get_group(self, group_id: str) -> Group | None:
        return self.groups.get(group_id)

    def get_node(self, node_id: str) -> Node | None:
        return self.nodes.get(node_id)


def _add_node(
    nm: _FakeNetworkManager,
    node_id: str,
    pubkey: str = "",
    groups: list[str] | None = None,
) -> Node:
    node = Node(node_id=node_id, network_manager=nm, public_key=pubkey, name=node_id)
    nm.nodes[node_id] = node
    for gid in groups or []:
        grp = nm.groups[gid]
        grp.add_member(node_id)
        node.group_ids.add(gid)
    return node


def _sha256_canonical(data) -> str:
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def _make_signed_directive(
    crypto: CryptoService,
    issuer_id: str,
    directive_id: str = "dir-1",
    target_group_id: str = "G_CHILD",
    summary_hash: str = "sumhash-child-0",
    parent_group_id: str = "G_PARENT",
    remediation_type: str = "reevaluate_research",
    reason: str = "evidence missing",
    timestamp: float = 1_700_000_100.0,
) -> RejectionDirective:
    d = RejectionDirective(
        directive_id=directive_id,
        target_group_id=target_group_id,
        summary_hash=summary_hash,
        parent_group_id=parent_group_id,
        remediation_type=remediation_type,
        reason=reason,
        issuer_id=issuer_id,
        issuer_public_key=crypto.get_public_key_string(),
        timestamp=timestamp,
    )
    d.sign(crypto)
    return d


def _make_signed_remediation(
    crypto: CryptoService,
    actor_id: str,
    record_id: str = "rem-1",
    directive_id: str = "dir-1",
    group_id: str = "G_CHILD",
    remediation_type: str = "reevaluate_research",
    action_summary: str = "re-ran peer review",
    new_summary_hash: str = "sumhash-child-1",
    timestamp: float = 1_700_000_200.0,
) -> RemediationRecord:
    r = RemediationRecord(
        record_id=record_id,
        directive_id=directive_id,
        group_id=group_id,
        remediation_type=remediation_type,
        action_summary=action_summary,
        new_summary_hash=new_summary_hash,
        actor_id=actor_id,
        actor_public_key=crypto.get_public_key_string(),
        timestamp=timestamp,
    )
    r.sign(crypto)
    return r


@pytest.fixture
def isolated_p2p_m6(tmp_path, monkeypatch):
    """Isolate p2p_service and agent_service singletons for offline M6 routing tests."""
    local_crypto, local_id, local_proto = _make_node_env(tmp_path, "local_m6")
    nm = _FakeNetworkManager()
    nm.message_protocol = local_proto
    local_node = _add_node(nm, local_id, pubkey=local_crypto.get_public_key_string())

    monkeypatch.setattr(p2p_service, "_initialized", True)
    monkeypatch.setattr(p2p_service, "local_node", local_node)
    monkeypatch.setattr(p2p_service, "network_manager", nm)
    monkeypatch.setattr(p2p_service, "message_protocol", local_proto)
    monkeypatch.setattr(p2p_service, "security_guard", ReplayAndRateGuard())
    monkeypatch.setattr(
        p2p_service,
        "gossip_batcher",
        MagicMock(should_broadcast=MagicMock(return_value=(True, 0.0, None))),
    )

    monkeypatch.setattr(agent_service, "governance_manager", None, raising=False)
    monkeypatch.setattr(agent_service, "archive_manager", None, raising=False)
    monkeypatch.setattr(agent_service, "rejection_registry", None, raising=False)
    monkeypatch.setattr(agent_service, "backup_manager", None, raising=False)

    return SimpleNamespace(
        crypto=local_crypto,
        node_id=local_id,
        proto=local_proto,
        nm=nm,
        local_node=local_node,
        tmp_path=tmp_path,
    )


# ---------------------------------------------------------------------------
# 1. blockchain.py — GroupSummaryBlock backward compatibility & status mutations
# ---------------------------------------------------------------------------

def test_group_summary_m2_backward_compat_and_child_hashes(tmp_path):
    core_crypto, core_id, _ = _make_node_env(tmp_path, "sum_core")
    pubkey = core_crypto.get_public_key_string()
    tips = {"n2": "hash_b", "n1": "hash_a"}

    # Construct an exact legacy M2 payload (no child_summary_hashes, no status)
    sorted_tips = {"n1": "hash_a", "n2": "hash_b"}
    m2_digest = hashlib.sha256(_canonical_json(sorted_tips).encode("utf-8")).hexdigest()
    assert GroupSummaryBlock.compute_summary_digest(tips) == m2_digest
    assert GroupSummaryBlock.compute_summary_digest(tips, None) == m2_digest
    assert GroupSummaryBlock.compute_summary_digest(tips, {}) == m2_digest

    m2_signable = _canonical_json(
        {
            "group_id": "G_LEAF",
            "epoch": 0,
            "prev_summary_hash": "0",
            "member_chain_tips": sorted_tips,
            "summary_digest": m2_digest,
            "core_node_id": core_id,
            "core_public_key": pubkey,
            "timestamp": 1_700_000_000.0,
        }
    )
    m2_sig = core_crypto.sign_message(m2_signable)
    m2_hash = hashlib.sha256(f"{m2_signable}|{m2_sig}".encode("utf-8")).hexdigest()

    legacy_m2_dict = {
        "group_id": "G_LEAF",
        "epoch": 0,
        "prev_summary_hash": "0",
        "member_chain_tips": tips,
        "summary_digest": m2_digest,
        "core_node_id": core_id,
        "core_public_key": pubkey,
        "timestamp": 1_700_000_000.0,
        "signature": m2_sig,
        "hash": m2_hash,
    }
    loaded_m2 = GroupSummaryBlock.from_dict(legacy_m2_dict)
    assert loaded_m2.child_summary_hashes == {}
    assert loaded_m2.status == "pending_parent"
    assert loaded_m2.verify(core_crypto, expected_core_node_ids={core_id}, expected_public_key=pubkey) == (True, "ok")

    # Summary block with child_summary_hashes commits canonically to them
    am = ArchiveManager(node_id=core_id, data_dir=tmp_path / "am", persist=True)
    parent_summary = am.create_group_summary(
        group_id="G_PARENT",
        member_chain_tips=tips,
        core_node_id=core_id,
        core_public_key=pubkey,
        crypto_service=core_crypto,
        timestamp=1_700_000_010.0,
        child_summary_hashes={"G_C2": "ch2", "G_C1": "ch1"},
    )
    assert parent_summary.summary_digest != m2_digest
    assert parent_summary.verify(core_crypto, expected_core_node_ids={core_id}) == (True, "ok")

    tampered = parent_summary.to_dict()
    tampered["child_summary_hashes"]["G_C1"] = "tampered"
    ok, _ = GroupSummaryBlock.from_dict(tampered).verify(core_crypto, expected_core_node_ids={core_id})
    assert ok is False

    # Status mutations never break signature or hash and persist cleanly
    orig_sig = parent_summary.signature
    orig_hash = parent_summary.hash
    assert am.set_summary_status("G_PARENT", parent_summary.hash, "bogus_status") is False
    assert am.set_summary_status("G_MISSING", parent_summary.hash, "confirmed") is False
    for st in VALID_SUMMARY_STATUSES:
        assert am.set_summary_status("G_PARENT", parent_summary.hash, st) is True
        assert parent_summary.status == st
        assert parent_summary.signature == orig_sig
        assert parent_summary.hash == orig_hash
        assert parent_summary.verify(core_crypto, expected_core_node_ids={core_id}) == (True, "ok")

    reloaded_am = ArchiveManager(node_id=core_id, data_dir=tmp_path / "am", persist=True)
    reloaded_chain = reloaded_am._get_or_create_summary_chain("G_PARENT")
    assert reloaded_chain.latest_summary is not None
    assert reloaded_chain.latest_summary.status == VALID_SUMMARY_STATUSES[-1]
    assert reloaded_chain.latest_summary.verify(core_crypto, expected_core_node_ids={core_id}) == (True, "ok")


# ---------------------------------------------------------------------------
# 2. blockchain.py — CommunityGlobalBlock & GlobalBlockChain
# ---------------------------------------------------------------------------

def test_community_global_block_and_chain_invariants(tmp_path):
    top_crypto, top_id, _ = _make_node_env(tmp_path, "top_core")
    other_crypto, other_id, _ = _make_node_env(tmp_path, "other_core")
    top_pub = top_crypto.get_public_key_string()

    # Invalid rewards / deadline fail closed on sign and verify
    for bad_rewards in (
        [{"to": "n1", "amount": 0}],
        [{"to": "n1", "amount": -5}],
        [{"to": "n1", "amount": True}],
        [{"to": "n1", "amount": float("nan")}],
        [{"to": "n1", "amount": float("inf")}],
        [{"to": "n1"}],
        ["not-a-dict"],
    ):
        b_bad = CommunityGlobalBlock(
            block_index=0,
            prev_global_hash="0",
            top_group_id="G_TOP",
            top_group_summary_hash="sum0",
            confirmed_rewards=bad_rewards,
            timestamp=100.0,
            finality_deadline=200.0,
            core_node_id=top_id,
            core_public_key=top_pub,
        )
        with pytest.raises(ValueError):
            b_bad.sign(top_crypto)
        assert b_bad.verify(top_crypto, expected_top_core_ids={top_id})[0] is False

    b_bad_dl = CommunityGlobalBlock(
        block_index=0,
        prev_global_hash="0",
        top_group_id="G_TOP",
        top_group_summary_hash="sum0",
        confirmed_rewards=[{"to": "n1", "amount": 10.0}],
        timestamp=200.0,
        finality_deadline=199.0,
        core_node_id=top_id,
        core_public_key=top_pub,
    )
    with pytest.raises(ValueError):
        b_bad_dl.sign(top_crypto)
    assert b_bad_dl.verify(top_crypto, expected_top_core_ids={top_id}) == (False, "invalid_finality_deadline")

    # Author chain builds blocks 0 and 1
    author_am = ArchiveManager(node_id=top_id, data_dir=tmp_path / "author", persist=True)
    g0 = author_am.create_global_block(
        top_group_id="G_TOP",
        top_group_summary_hash="sum0",
        confirmed_rewards=[{"to": "n1", "amount": 12.5}],
        core_node_id=top_id,
        core_public_key=top_pub,
        crypto_service=top_crypto,
        timestamp=1000.0,
        finality_deadline=2000.0,
    )
    g1 = author_am.create_global_block(
        top_group_id="G_TOP",
        top_group_summary_hash="sum1",
        confirmed_rewards=[{"to": "n2", "amount": 7}],
        core_node_id=top_id,
        core_public_key=top_pub,
        crypto_service=top_crypto,
        timestamp=2100.0,
        finality_deadline=3100.0,
    )

    assert g0.is_finalized(now=1999.9) is False
    assert g0.is_finalized(now=2000.0) is True
    assert g0.verify(top_crypto, expected_top_core_ids=set())[0] is False
    assert g0.verify(top_crypto, expected_top_core_ids={other_id})[0] is False
    assert g0.verify(top_crypto, expected_top_core_ids={top_id}, expected_public_key=other_crypto.get_public_key_string())[0] is False

    # Peer chain ingestion: strict ordering, linkage, dedup, conflict, reject-flag strip
    peer_path = tmp_path / "peer_global.json"
    peer = GlobalBlockChain(storage_path=peer_path)

    # Rejects g1 before g0 (invalid_initial_block_index)
    assert peer.ingest_global_block(g1.to_dict(), top_crypto, expected_top_core_ids={top_id})[0] is False

    # Rejects index-0 block with non-"0" prev_global_hash
    bad_init = CommunityGlobalBlock(
        block_index=0,
        prev_global_hash="deadbeef",
        top_group_id="G_TOP",
        top_group_summary_hash="sum0",
        confirmed_rewards=[{"to": "n1", "amount": 1.0}],
        timestamp=1000.0,
        finality_deadline=2000.0,
        core_node_id=top_id,
        core_public_key=top_pub,
    )
    bad_init.sign(top_crypto)
    assert peer.ingest_global_block(bad_init, top_crypto, expected_top_core_ids={top_id})[0] is False

    # Untrusted peer cannot pre-mark a newly ingested block as rejected
    g0_pre_rejected = g0.to_dict()
    g0_pre_rejected["rejected"] = True
    g0_pre_rejected["rejection_reason"] = "spoofed"
    assert peer.ingest_global_block(g0_pre_rejected, top_crypto, expected_top_core_ids={top_id}) == (True, "ok")
    assert peer.chain[0].rejected is False
    assert peer.chain[0].rejection_reason == ""

    # Duplicate g0 rejected
    assert peer.ingest_global_block(g0.to_dict(), top_crypto, expected_top_core_ids={top_id}) == (
        False,
        "duplicate_global_block",
    )

    # Conflicting g0 rejected
    g0_conflict = CommunityGlobalBlock(
        block_index=0,
        prev_global_hash="0",
        top_group_id="G_TOP",
        top_group_summary_hash="sum0_alt",
        confirmed_rewards=[{"to": "n1", "amount": 12.5}],
        timestamp=1000.0,
        finality_deadline=2000.0,
        core_node_id=top_id,
        core_public_key=top_pub,
    )
    g0_conflict.sign(top_crypto)
    assert peer.ingest_global_block(g0_conflict, top_crypto, expected_top_core_ids={top_id}) == (
        False,
        "block_index_conflict",
    )

    # Wrong prev_global_hash for index 1 rejected
    g1_bad_prev = CommunityGlobalBlock(
        block_index=1,
        prev_global_hash="wrong_prev",
        top_group_id="G_TOP",
        top_group_summary_hash="sum1",
        confirmed_rewards=[{"to": "n2", "amount": 7}],
        timestamp=2100.0,
        finality_deadline=3100.0,
        core_node_id=top_id,
        core_public_key=top_pub,
    )
    g1_bad_prev.sign(top_crypto)
    assert peer.ingest_global_block(g1_bad_prev, top_crypto, expected_top_core_ids={top_id}) == (
        False,
        "prev_global_hash_mismatch",
    )

    # Valid g1 accepted, validate_chain True
    assert peer.ingest_global_block(g1.to_dict(), top_crypto, expected_top_core_ids={top_id}) == (True, "ok")
    assert peer.validate_chain(top_crypto, expected_top_core_ids={top_id}) is True

    # mark_rejected blocks finality without breaking signature/chain verification
    assert peer.mark_rejected(g0.hash, "audit failure") is True
    assert peer.chain[0].is_finalized(now=9999.0) is False
    assert peer.validate_chain(top_crypto, expected_top_core_ids={top_id}) is True

    # Reload from disk preserves rejected state and valid signatures
    reloaded = GlobalBlockChain(storage_path=peer_path)
    assert len(reloaded.chain) == 2
    assert reloaded.chain[0].rejected is True
    assert reloaded.chain[0].rejection_reason == "audit failure"
    assert reloaded.validate_chain(top_crypto, expected_top_core_ids={top_id}) is True


# ---------------------------------------------------------------------------
# 3. archive_backup.py — RejectionDirective, RemediationRecord, RejectionRegistry
# ---------------------------------------------------------------------------

def test_rejection_and_remediation_bidirectional_workflow(tmp_path):
    parent_crypto, parent_id, _ = _make_node_env(tmp_path, "parent_core")
    child_crypto, child_id, _ = _make_node_env(tmp_path, "child_core")

    am = ArchiveManager(node_id=parent_id, data_dir=tmp_path / "am_rej", persist=True)
    child_summary = am.create_group_summary(
        group_id="G_CHILD",
        member_chain_tips={"c1": "h1"},
        core_node_id=child_id,
        core_public_key=child_crypto.get_public_key_string(),
        crypto_service=child_crypto,
    )
    registry = RejectionRegistry(archive_manager=am)

    # Invalid remediation type rejected on sign & verify
    with pytest.raises(ValueError):
        _make_signed_directive(parent_crypto, parent_id, remediation_type="invalid_action")
    bad_type_dir = RejectionDirective(
        directive_id="d_bad",
        target_group_id="G_CHILD",
        summary_hash=child_summary.hash,
        parent_group_id="G_PARENT",
        remediation_type="bogus",
        reason="r",
        issuer_id=parent_id,
        issuer_public_key=parent_crypto.get_public_key_string(),
        timestamp=1_700_000_000.0,
    )
    assert bad_type_dir.verify(parent_crypto)[0] is False

    # Self-parent rejection rejected
    with pytest.raises(ValueError):
        _make_signed_directive(parent_crypto, parent_id, target_group_id="G_X", parent_group_id="G_X")

    # Valid directive
    directive = _make_signed_directive(
        parent_crypto,
        parent_id,
        directive_id="dir-100",
        target_group_id="G_CHILD",
        summary_hash=child_summary.hash,
        parent_group_id="G_PARENT",
        remediation_type=VALID_REMEDIATION_TYPES[1],
    )

    # Non-parent issuer rejected (child core or empty allowlist)
    assert registry.record_rejection(directive, parent_crypto, expected_parent_core_ids={child_id})[0] is False
    assert registry.record_rejection(directive, parent_crypto, expected_parent_core_ids=set())[0] is False

    # Forged signature rejected
    forged = directive.to_dict()
    forged["reason"] = "tampered reason"
    assert registry.record_rejection(forged, parent_crypto, expected_parent_core_ids={parent_id})[0] is False

    # Valid parent rejection accepted -> marks summary "rejected"
    assert registry.record_rejection(
        directive.to_dict(),
        parent_crypto,
        expected_parent_core_ids={parent_id},
        expected_public_key=parent_crypto.get_public_key_string(),
    ) == (True, "ok")
    assert child_summary.status == "rejected"

    # Duplicate directive_id rejected
    assert registry.record_rejection(directive.to_dict(), parent_crypto, expected_parent_core_ids={parent_id}) == (
        False,
        "duplicate_directive",
    )

    # Remediation against unknown directive rejected
    rem_unknown = _make_signed_remediation(child_crypto, child_id, record_id="r_unk", directive_id="no_such_dir")
    assert registry.record_remediation(rem_unknown, child_crypto, expected_group_core_ids={child_id}) == (
        False,
        "unknown_directive",
    )

    # Mismatched group_id rejected
    rem_wrong_grp = _make_signed_remediation(
        child_crypto, child_id, record_id="r_wg", directive_id="dir-100", group_id="G_OTHER"
    )
    assert registry.record_remediation(rem_wrong_grp, child_crypto, expected_group_core_ids={child_id}) == (
        False,
        "group_id_mismatch",
    )

    # Mismatched remediation_type rejected
    rem_wrong_type = _make_signed_remediation(
        child_crypto,
        child_id,
        record_id="r_wt",
        directive_id="dir-100",
        group_id="G_CHILD",
        remediation_type="revert_transaction",
    )
    assert registry.record_remediation(rem_wrong_type, child_crypto, expected_group_core_ids={child_id}) == (
        False,
        "remediation_type_mismatch",
    )

    # Unauthorized actor rejected
    rem_valid = _make_signed_remediation(
        child_crypto,
        child_id,
        record_id="r_ok",
        directive_id="dir-100",
        group_id="G_CHILD",
        remediation_type=VALID_REMEDIATION_TYPES[1],
    )
    assert registry.record_remediation(rem_valid, child_crypto, expected_group_core_ids={parent_id})[0] is False

    # Valid remediation accepted -> marks summary "remediated"
    assert registry.record_remediation(
        rem_valid.to_dict(),
        child_crypto,
        expected_group_core_ids={child_id},
        expected_public_key=child_crypto.get_public_key_string(),
    ) == (True, "ok")
    assert child_summary.status == "remediated"

    # Duplicate record_id rejected
    assert registry.record_remediation(rem_valid.to_dict(), child_crypto, expected_group_core_ids={child_id}) == (
        False,
        "duplicate_remediation",
    )


# ---------------------------------------------------------------------------
# 4. archive_backup.py — select_backup_groups, BackupManager, HandoverBundle
# ---------------------------------------------------------------------------

def test_backup_selection_receipts_and_handover_bundle(tmp_path):
    src_crypto, src_id, _ = _make_node_env(tmp_path, "src_core")
    bkp_crypto, bkp_id, _ = _make_node_env(tmp_path, "bkp_core")
    other_crypto, other_id, _ = _make_node_env(tmp_path, "other_core")

    # Deterministic backup selection excluding self & lineage
    candidates = ["G_SRC", "G_PARENT", "G_CHILD1", "G_PEER_A", "G_PEER_B", "G_PEER_C", "G_PEER_A"]
    pick_1 = select_backup_groups("seed-abc", "G_SRC", candidates, exclude_group_ids={"G_PARENT", "G_CHILD1"}, k=2)
    pick_2 = select_backup_groups(
        "seed-abc", "G_SRC", list(reversed(candidates)), exclude_group_ids={"G_PARENT", "G_CHILD1"}, k=2
    )
    assert pick_1 == pick_2
    assert len(pick_1) == 2
    assert set(pick_1).isdisjoint({"G_SRC", "G_PARENT", "G_CHILD1"})
    assert select_backup_groups("", "G_SRC", candidates, k=2) == []
    assert select_backup_groups("seed-abc", "G_SRC", candidates, k=0) == []

    # Prepare signed source summary + archive data
    am = ArchiveManager(node_id=src_id, data_dir=tmp_path / "am_src", persist=True)
    summary = am.create_group_summary(
        group_id="G_SRC",
        member_chain_tips={"m1": "tip1"},
        core_node_id=src_id,
        core_public_key=src_crypto.get_public_key_string(),
        crypto_service=src_crypto,
    )
    archive_data = {"records": [{"id": 1, "kind": "vote"}, {"id": 2, "kind": "tx"}]}
    archive_digest = _sha256_canonical(archive_data)
    valid_payload = {
        "source_group_id": "G_SRC",
        "summary_hash": summary.hash,
        "archive_digest": archive_digest,
        "archive_data": archive_data,
        "summary": summary.to_dict(),
    }

    bm = CrossGroupBackupManager()

    # Rejects self-backup
    ok, rcpt, reason = bm.ingest_backup_request(
        valid_payload, src_crypto, expected_source_core_ids={src_id}, local_backup_group_id="G_SRC"
    )
    assert (ok, rcpt, reason) == (False, None, "self_backup_not_allowed")

    # Rejects tampered archive_digest
    bad_digest_payload = copy.deepcopy(valid_payload)
    bad_digest_payload["archive_data"]["records"][0]["id"] = 999
    ok, rcpt, reason = bm.ingest_backup_request(
        bad_digest_payload, src_crypto, expected_source_core_ids={src_id}, local_backup_group_id="G_BKP"
    )
    assert ok is False and rcpt is None and reason == "archive_digest_mismatch"

    # Rejects invalid source summary signature
    bad_sig_payload = copy.deepcopy(valid_payload)
    bad_sig_payload["summary"]["signature"] = "forged_sig"
    ok, rcpt, reason = bm.ingest_backup_request(
        bad_sig_payload, src_crypto, expected_source_core_ids={src_id}, local_backup_group_id="G_BKP"
    )
    assert ok is False and rcpt is None

    # Rejects unauthorized source core ID
    ok, rcpt, reason = bm.ingest_backup_request(
        valid_payload, src_crypto, expected_source_core_ids={other_id}, local_backup_group_id="G_BKP"
    )
    assert ok is False and rcpt is None and reason == "unauthorized_core_node"

    # Valid ingest emits verifiable signed BackupReceipt
    ok, receipt, reason = bm.ingest_backup_request(
        valid_payload,
        src_crypto,
        expected_source_core_ids={src_id},
        expected_public_key=src_crypto.get_public_key_string(),
        local_backup_group_id="G_BKP",
        verifier_id=bkp_id,
        verifier_public_key=bkp_crypto.get_public_key_string(),
        verifier_crypto=bkp_crypto,
    )
    assert ok is True and reason == "ok" and isinstance(receipt, BackupReceipt)
    assert ("G_SRC", summary.hash) in bm.backups
    assert receipt.verify(
        bkp_crypto,
        expected_verifier_ids={bkp_id},
        expected_public_key=bkp_crypto.get_public_key_string(),
    ) == (True, "ok")
    assert receipt.verify(bkp_crypto, expected_verifier_ids={other_id})[0] is False

    # ArchiveHandoverBundle: manifest digest + core auth + same-core check
    hashes = ["h_b", "h_a", "h_c"]
    expected_manifest = ArchiveHandoverBundle.compute_manifest_digest(hashes)
    assert expected_manifest == ArchiveHandoverBundle.compute_manifest_digest(sorted(hashes))

    bundle = ArchiveHandoverBundle(
        bundle_id="hb-1",
        group_id="G_SRC",
        from_core_id=src_id,
        to_core_id=other_id,
        from_public_key=src_crypto.get_public_key_string(),
        summary_hashes=list(hashes),
        manifest_digest="",
        timestamp=1_700_000_500.0,
    )
    bundle.sign(src_crypto)
    assert bundle.manifest_digest == expected_manifest
    assert bm.verify_handover_bundle(
        bundle.to_dict(),
        src_crypto,
        expected_from_core_ids={src_id},
        expected_public_key=src_crypto.get_public_key_string(),
    ) == (True, "ok")
    assert bm.verify_handover_bundle(bundle.to_dict(), src_crypto, expected_from_core_ids=set())[0] is False
    assert bm.verify_handover_bundle(bundle.to_dict(), src_crypto, expected_from_core_ids={other_id})[0] is False

    bad_manifest = bundle.to_dict()
    bad_manifest["manifest_digest"] = "0" * 64
    assert bm.verify_handover_bundle(bad_manifest, src_crypto, expected_from_core_ids={src_id}) == (
        False,
        "manifest_digest_mismatch",
    )

    bad_hashes = bundle.to_dict()
    bad_hashes["summary_hashes"] = ["h_a", "h_tampered"]
    assert bm.verify_handover_bundle(bad_hashes, src_crypto, expected_from_core_ids={src_id}) == (
        False,
        "manifest_digest_mismatch",
    )

    with pytest.raises(ValueError):
        ArchiveHandoverBundle(
            bundle_id="hb-same",
            group_id="G_SRC",
            from_core_id=src_id,
            to_core_id=src_id,
            from_public_key=src_crypto.get_public_key_string(),
            summary_hashes=["h_a"],
            manifest_digest="",
            timestamp=1_700_000_500.0,
        ).sign(src_crypto)


# ---------------------------------------------------------------------------
# 5. message_protocol.py + p2p_service.py — fail-closed M6 routing
# ---------------------------------------------------------------------------

def test_p2p_service_m6_fail_closed_routing_and_gossip(isolated_p2p_m6, monkeypatch):
    env = isolated_p2p_m6

    assert MessageType.GLOBAL_BLOCK.value == "global_block"
    assert MessageType.SUMMARY_REJECTION.value == "summary_rejection"
    assert MessageType.ARCHIVE_BACKUP.value == "archive_backup"

    top_crypto, top_id, top_proto = _make_node_env(env.tmp_path, "p2p_top")
    par_crypto, par_id, par_proto = _make_node_env(env.tmp_path, "p2p_par")
    src_crypto, src_id, src_proto = _make_node_env(env.tmp_path, "p2p_src")
    rogue_crypto, rogue_id, rogue_proto = _make_node_env(env.tmp_path, "p2p_rogue")

    for gid, core_id, pub in (
        ("G_TOP", top_id, top_crypto.get_public_key_string()),
        ("G_PARENT", par_id, par_crypto.get_public_key_string()),
        ("G_SRC", src_id, src_crypto.get_public_key_string()),
    ):
        g = Group(group_id=gid, level=1)
        env.nm.groups[gid] = g
        _add_node(env.nm, core_id, pubkey=pub, groups=[gid])
        g.update_core_nodes([core_id])

    _add_node(env.nm, rogue_id, pubkey=rogue_crypto.get_public_key_string(), groups=["G_TOP", "G_PARENT", "G_SRC"])
    child_grp = Group(group_id="G_CHILD", level=1, parent_id="G_PARENT")
    env.nm.groups["G_CHILD"] = child_grp

    gov = GovernanceManager(node_id=env.node_id, storage_path=str(env.tmp_path / "gov_m6.json"))
    gov.get_core_node_ids = lambda gid: list(env.nm.groups[gid].core_node_ids) if gid in env.nm.groups else []
    am = ArchiveManager(node_id=env.node_id, data_dir=env.tmp_path / "am_p2p", persist=True)
    reg = RejectionRegistry(archive_manager=am)
    bm = CrossGroupBackupManager()

    # Create valid payloads
    g_block = CommunityGlobalBlock(
        block_index=0,
        prev_global_hash="0",
        top_group_id="G_TOP",
        top_group_summary_hash="sum_top_0",
        confirmed_rewards=[{"to": "n1", "amount": 5.0}],
        timestamp=1_700_000_000.0,
        finality_deadline=1_700_086_400.0,
        core_node_id=top_id,
        core_public_key=top_crypto.get_public_key_string(),
    )
    g_block.sign(top_crypto)

    directive = _make_signed_directive(
        par_crypto,
        par_id,
        directive_id="dir-p2p-1",
        target_group_id="G_CHILD",
        summary_hash="sum_child_0",
        parent_group_id="G_PARENT",
    )

    src_am = ArchiveManager(node_id=src_id, data_dir=env.tmp_path / "src_p2p", persist=True)
    src_summary = src_am.create_group_summary(
        group_id="G_SRC",
        member_chain_tips={"m1": "tip_p2p"},
        core_node_id=src_id,
        core_public_key=src_crypto.get_public_key_string(),
        crypto_service=src_crypto,
    )
    arch_data = {"items": ["a", "b"]}
    backup_payload = {
        "source_group_id": "G_SRC",
        "summary_hash": src_summary.hash,
        "archive_digest": _sha256_canonical(arch_data),
        "archive_data": arch_data,
        "summary": src_summary.to_dict(),
    }

    gossip_spy = AsyncMock()
    monkeypatch.setattr(p2p_service, "_forward_governance_message", gossip_spy)
    monkeypatch.setattr(agent_service, "governance_manager", gov, raising=False)

    async def _run():
        # A. Optional managers None -> clean True return, no gossip
        for proto, sender, recip, mtype, content in (
            (top_proto, top_id, "G_TOP", MessageType.GLOBAL_BLOCK, {"block": g_block.to_dict()}),
            (par_proto, par_id, "G_CHILD", MessageType.SUMMARY_REJECTION, {"directive": directive.to_dict()}),
            (src_proto, src_id, "G_SRC", MessageType.ARCHIVE_BACKUP, {"backup": backup_payload}),
        ):
            msg = proto.create_message(sender, recip, mtype, content)
            assert await p2p_service.handle_p2p_message(msg.to_dict()) is True
            await asyncio.sleep(0.02)
        assert gossip_spy.await_count == 0

        # Attach managers with fresh replay guard
        monkeypatch.setattr(p2p_service, "security_guard", ReplayAndRateGuard())
        monkeypatch.setattr(agent_service, "archive_manager", am, raising=False)
        monkeypatch.setattr(agent_service, "rejection_registry", reg, raising=False)
        monkeypatch.setattr(agent_service, "backup_manager", bm, raising=False)

        # B. Non-core sender -> no ingest & no gossip
        for mtype, recip, content in (
            (MessageType.GLOBAL_BLOCK, "G_TOP", {"block": g_block.to_dict()}),
            (MessageType.SUMMARY_REJECTION, "G_CHILD", {"directive": directive.to_dict()}),
            (MessageType.ARCHIVE_BACKUP, "G_SRC", {"backup": backup_payload}),
        ):
            msg = rogue_proto.create_message(rogue_id, recip, mtype, content)
            assert await p2p_service.handle_p2p_message(msg.to_dict()) is True
            await asyncio.sleep(0.02)
        assert len(am.global_chain.chain) == 0
        assert len(reg.directives) == 0
        assert len(bm.backups) == 0
        assert gossip_spy.await_count == 0

        # C. Forged signature -> no ingest & no gossip
        for proto, sender, recip, mtype, content in (
            (top_proto, top_id, "G_TOP", MessageType.GLOBAL_BLOCK, {"block": g_block.to_dict()}),
            (par_proto, par_id, "G_CHILD", MessageType.SUMMARY_REJECTION, {"directive": directive.to_dict()}),
            (src_proto, src_id, "G_SRC", MessageType.ARCHIVE_BACKUP, {"backup": backup_payload}),
        ):
            bad = proto.create_message(sender, recip, mtype, content).to_dict()
            bad["signature"] = "bad_signature"
            assert await p2p_service.handle_p2p_message(bad) is True
            await asyncio.sleep(0.02)
        assert len(am.global_chain.chain) == 0
        assert len(reg.directives) == 0
        assert len(bm.backups) == 0
        assert gossip_spy.await_count == 0

        # D. Wrapper authority mismatch -> no ingest & no gossip
        for proto, sender, recip, mtype, content in (
            (top_proto, top_id, "G_TOP", MessageType.GLOBAL_BLOCK, {"top_group_id": "G_SPOOF", "block": g_block.to_dict()}),
            (par_proto, par_id, "G_CHILD", MessageType.SUMMARY_REJECTION, {"parent_group_id": "G_SPOOF", "directive": directive.to_dict()}),
            (src_proto, src_id, "G_SRC", MessageType.ARCHIVE_BACKUP, {"source_group_id": "G_SPOOF", "backup": backup_payload}),
        ):
            msg = proto.create_message(sender, recip, mtype, content)
            assert await p2p_service.handle_p2p_message(msg.to_dict()) is True
            await asyncio.sleep(0.02)
        assert len(am.global_chain.chain) == 0
        assert len(reg.directives) == 0
        assert len(bm.backups) == 0
        assert gossip_spy.await_count == 0

        # E. Valid packets -> ingest & gossip once each
        valid_msgs = [
            top_proto.create_message(top_id, "G_TOP", MessageType.GLOBAL_BLOCK, {"block": g_block.to_dict()}).to_dict(),
            par_proto.create_message(par_id, "G_CHILD", MessageType.SUMMARY_REJECTION, {"directive": directive.to_dict()}).to_dict(),
            src_proto.create_message(src_id, "G_SRC", MessageType.ARCHIVE_BACKUP, {"backup": backup_payload}).to_dict(),
        ]
        for pkt in valid_msgs:
            assert await p2p_service.handle_p2p_message(pkt) is True
            await asyncio.sleep(0.02)
        assert len(am.global_chain.chain) == 1
        assert "dir-p2p-1" in reg.directives
        assert ("G_SRC", src_summary.hash) in bm.backups
        assert gossip_spy.await_count == 3

        # F. Replay drop -> no second ingest & no extra gossip
        for pkt in valid_msgs:
            await p2p_service.handle_p2p_message(pkt)
            await asyncio.sleep(0.02)
        assert len(am.global_chain.chain) == 1
        assert len(reg.directives) == 1
        assert len(bm.backups) == 1
        assert gossip_spy.await_count == 3

    asyncio.run(_run())
