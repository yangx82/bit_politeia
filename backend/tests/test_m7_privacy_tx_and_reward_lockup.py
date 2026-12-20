# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M7 — Research-Reward Vesting Lockup & Privacy-Preserving
Cross-Group Reconciliation with Directional Disclosure.

100% deterministic offline unit & integration tests:
- Real CryptoService RSA/PEM keypairs (isolated per test in tmp_path).
- Real HierarchyManager and GovernanceManager instances.
- Zero live LLM calls, zero network calls, zero writes to backend/data/.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.p2p_community.economy import (
    ClawbackDirective,
    ConsensusTicket,
    Ledger,
    RewardVestingLock,
    Transaction,
)
from app.p2p_community.governance import GovernanceManager
from app.p2p_community.hierarchy_manager import HierarchyManager
from app.p2p_community.models import Group
from app.p2p_community.privacy_settlement import (
    CrossGroupReconciler,
    DisclosureOrder,
    PrivateTxDetail,
    PrivateTxReport,
    attestation_signable,
)
from app.services.crypto_service import CryptoService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_crypto(tmp_path: Path, name: str) -> tuple[CryptoService, str, str]:
    crypto = CryptoService(key_dir=str(tmp_path / f"keys_{name}"))
    return crypto, crypto.get_node_id(), crypto.get_public_key_string()


def _make_mint_tx(
    core_crypto: CryptoService,
    core_id: str,
    payee_id: str,
    amount: float = 100.0,
    group_id: str = "grp_research",
    tx_id: str = "tx_mint_001",
    context_id: str = "aip_001",
    ticket_id: str = "tkt_001",
    sign_ticket: bool = True,
) -> Transaction:
    ticket = ConsensusTicket(
        ticket_id=ticket_id,
        context_id=context_id,
        group_id=group_id,
        total_nodes=4,
        evaluator_ids=["eval_1", "eval_2", "eval_3"],
        suggested_amount=amount,
        core_node_id=core_id,
        core_public_key=core_crypto.get_public_key_string(),
        payee_id=payee_id,
        proposer_id=payee_id,
    )
    if sign_ticket:
        ticket.sign(core_crypto)
    return Transaction(
        transaction_id=tx_id,
        payer_id="system",
        payee_id=payee_id,
        amount=amount,
        details=f"locked reward {context_id}",
        category="MINT",
        context_id=context_id,
        consensus_ticket=ticket.to_dict(),
    )


def _make_clawback(
    issuer_crypto: CryptoService,
    issuer_id: str,
    lock_id: str,
    payee_id: str,
    group_id: str = "grp_research",
    directive_id: str = "cb_001",
    reason: str = "fabricated_data",
    sign: bool = True,
) -> ClawbackDirective:
    directive = ClawbackDirective(
        directive_id=directive_id,
        lock_id=lock_id,
        payee_id=payee_id,
        group_id=group_id,
        reason=reason,
        issuer_id=issuer_id,
        issuer_public_key=issuer_crypto.get_public_key_string(),
    )
    if sign:
        directive.sign(issuer_crypto)
    return directive


def _make_hierarchy() -> HierarchyManager:
    groups = {
        "root": Group(group_id="root", level=2, parent_id=None, name="Root"),
        "grp_a": Group(group_id="grp_a", level=1, parent_id="root", name="Group A"),
        "grp_b": Group(group_id="grp_b", level=1, parent_id="root", name="Group B"),
        "island": Group(group_id="island", level=1, parent_id=None, name="Island"),
    }
    groups["root"].add_child("grp_a")
    groups["root"].add_child("grp_b")
    return HierarchyManager(groups=groups)


def _make_signed_detail_and_report(
    payer_crypto: CryptoService,
    payer_id: str,
    payee_crypto: CryptoService,
    payee_id: str,
    tx_id: str = "ptx_001",
    payer_group_id: str = "grp_a",
    payee_group_id: str = "grp_b",
    amount: float = 42.5,
    purpose: str = "secret_dataset_purchase",
    timestamp: str = "2026-12-20T10:00:00+00:00",
) -> tuple[PrivateTxDetail, PrivateTxReport]:
    detail = PrivateTxDetail(
        tx_id=tx_id,
        payer_id=payer_id,
        payee_id=payee_id,
        payer_group_id=payer_group_id,
        payee_group_id=payee_group_id,
        amount=amount,
        purpose=purpose,
        timestamp=timestamp,
        payer_public_key=payer_crypto.get_public_key_string(),
    )
    detail.sign_payer(payer_crypto)
    # Late-attached payee key after payer already signed
    detail.sign_payee(payee_crypto)

    report = detail.to_report(include_signature=False)
    report.sign(payer_crypto)
    return detail, report


def _run_sequential_settlement(
    reconciler: CrossGroupReconciler,
    report: PrivateTxReport,
    payer_core: tuple[CryptoService, str, str],
    payee_core: tuple[CryptoService, str, str],
    lca_core: tuple[CryptoService, str, str],
    verifier_crypto: CryptoService,
) -> None:
    p_cr, p_id, p_pk = payer_core
    r_cr, r_id, r_pk = payee_core
    l_cr, l_id, l_pk = lca_core
    for role, grp, cr, cid, cpk in (
        ("payer_core", report.payer_group_id, p_cr, p_id, p_pk),
        ("payee_core", report.counterparty_group_id, r_cr, r_id, r_pk),
        ("lca_core", "root", l_cr, l_id, l_pk),
    ):
        sig = cr.sign_message(attestation_signable(report.tx_id, role, grp, report.detail_hash, True))
        ok, reason = reconciler.record_core_attestation(
            tx_id=report.tx_id,
            role=role,
            group_id=grp,
            core_node_id=cid,
            core_public_key=cpk,
            signature=sig,
            crypto_service=verifier_crypto,
            expected_core_ids={cid},
        )
        assert ok, f"{role} attestation failed: {reason}"


# ---------------------------------------------------------------------------
# Part 1: Reward Vesting Lockup & Clawback (economy.py)
# ---------------------------------------------------------------------------

def test_mint_locked_reward_validation_and_spending_block(tmp_path: Path):
    core_cr, core_id, _ = _make_crypto(tmp_path, "core")
    payee_cr, payee_id, payee_pk = _make_crypto(tmp_path, "payee")
    _, other_id, _ = _make_crypto(tmp_path, "other")

    ledger = Ledger(
        storage_path=str(tmp_path / "ledger.json"),
        crypto_service=core_cr,
        require_signatures=True,
    )
    tx = _make_mint_tx(core_cr, core_id, payee_id, amount=100.0)

    # Invalid lock durations
    for bad_dur in (0, -5.0, math.nan, math.inf, True):
        ok, lock, reason = ledger.mint_locked_reward(
            tx, bad_dur, core_cr, expected_core_node_ids={core_id}, now=1000.0
        )
        assert not ok and lock is None and reason == "invalid_lock_duration"

    # Non-mint transfer rejected
    transfer_tx = Transaction(
        transaction_id="tx_tr_1",
        payer_id=payee_id,
        payee_id=other_id,
        amount=10.0,
        details="transfer",
        category="TRANSFER",
    )
    ok, _, reason = ledger.mint_locked_reward(
        transfer_tx, 3600.0, core_cr, expected_core_node_ids={core_id}, now=1000.0
    )
    assert not ok and reason == "not_a_mint_transaction"

    # Missing / forged consensus ticket rejected
    unsigned_tx = _make_mint_tx(core_cr, core_id, payee_id, tx_id="tx_unsigned", sign_ticket=False)
    ok, _, _ = ledger.mint_locked_reward(
        unsigned_tx, 3600.0, core_cr, expected_core_node_ids={core_id}, now=1000.0
    )
    assert not ok

    # Empty core allowlist rejects fail-closed
    ok, _, _ = ledger.mint_locked_reward(
        tx, 3600.0, core_cr, expected_core_node_ids=set(), now=1000.0
    )
    assert not ok

    # Valid locked reward mint
    ok, lock, reason = ledger.mint_locked_reward(
        tx, 3600.0, core_cr, expected_core_node_ids={core_id}, now=1000.0, lock_id="lock_1"
    )
    assert ok and reason == "ok" and isinstance(lock, RewardVestingLock)
    assert lock.unlock_at == 4600.0 and lock.status == "locked"
    assert ledger.get_available_balance(payee_id) == 0.0
    assert ledger.get_locked_balance(payee_id) == 100.0
    assert ledger.get_total_balance(payee_id) == 100.0

    # Duplicate lock_id / tx_id / context_id rejected
    tx_dup_ctx = _make_mint_tx(core_cr, core_id, payee_id, tx_id="tx_mint_002", context_id="aip_001")
    assert not ledger.mint_locked_reward(
        tx, 3600.0, core_cr, expected_core_node_ids={core_id}, now=1000.0, lock_id="lock_1"
    )[0]
    assert not ledger.mint_locked_reward(
        tx, 3600.0, core_cr, expected_core_node_ids={core_id}, now=1000.0, lock_id="lock_2"
    )[0]
    assert not ledger.mint_locked_reward(
        tx_dup_ctx, 3600.0, core_cr, expected_core_node_ids={core_id}, now=1000.0, lock_id="lock_3"
    )[0]

    # Spending locked balance fails automatically
    spend_tx = Transaction(
        transaction_id="tx_spend_locked",
        payer_id=payee_id,
        payee_id=other_id,
        amount=10.0,
        details="spend locked",
        category="TRANSFER",
        payer_public_key=payee_pk,
    )
    spend_tx.sign(payee_cr)
    assert not ledger.record_transaction(spend_tx)
    assert ledger.get_available_balance(payee_id) == 0.0
    assert ledger.get_locked_balance(payee_id) == 100.0


def test_release_matured_locks_idempotent_and_persistence(tmp_path: Path):
    core_cr, core_id, _ = _make_crypto(tmp_path, "core")
    payee_cr, payee_id, payee_pk = _make_crypto(tmp_path, "payee")
    _, other_id, _ = _make_crypto(tmp_path, "other")
    store_path = tmp_path / "ledger.json"

    ledger = Ledger(storage_path=str(store_path), crypto_service=core_cr, require_signatures=True)
    tx1 = _make_mint_tx(core_cr, core_id, payee_id, amount=60.0, tx_id="tx_1", context_id="c1", ticket_id="t1")
    tx2 = _make_mint_tx(core_cr, core_id, payee_id, amount=40.0, tx_id="tx_2", context_id="c2", ticket_id="t2")
    assert ledger.mint_locked_reward(tx1, 100.0, core_cr, {core_id}, now=1000.0, lock_id="l1")[0]
    assert ledger.mint_locked_reward(tx2, 500.0, core_cr, {core_id}, now=1000.0, lock_id="l2")[0]

    # Before unlock_at: nothing releases
    assert ledger.release_matured_locks(now=1099.9) == []

    # Reload from disk preserves locks & balances
    reloaded = Ledger(storage_path=str(store_path), crypto_service=core_cr, require_signatures=True)
    assert reloaded.get_available_balance(payee_id) == 0.0
    assert reloaded.get_locked_balance(payee_id) == 100.0
    assert set(reloaded.vesting_locks.keys()) == {"l1", "l2"}

    # Release first lock only, idempotently
    released = reloaded.release_matured_locks(now=1100.0)
    assert [lk.lock_id for lk in released] == ["l1"]
    assert reloaded.get_available_balance(payee_id) == 60.0
    assert reloaded.get_locked_balance(payee_id) == 40.0
    assert reloaded.get_total_balance(payee_id) == 100.0
    assert reloaded.release_matured_locks(now=1100.0) == []
    assert reloaded.get_available_balance(payee_id) == 60.0

    # Spending released portion succeeds, exceeding it fails
    spend_ok = Transaction(
        transaction_id="tx_ok",
        payer_id=payee_id,
        payee_id=other_id,
        amount=50.0,
        details="spend ok",
        category="TRANSFER",
        payer_public_key=payee_pk,
    )
    spend_ok.sign(payee_cr)
    assert reloaded.record_transaction(spend_ok)
    spend_over = Transaction(
        transaction_id="tx_over",
        payer_id=payee_id,
        payee_id=other_id,
        amount=20.0,
        details="spend over",
        category="TRANSFER",
        payer_public_key=payee_pk,
    )
    spend_over.sign(payee_cr)
    assert not reloaded.record_transaction(spend_over)

    # Second lock persisted state survives another reload
    reloaded2 = Ledger(storage_path=str(store_path), crypto_service=core_cr, require_signatures=True)
    assert reloaded2.vesting_locks["l1"].status == "released"
    assert reloaded2.vesting_locks["l2"].status == "locked"
    assert reloaded2.get_available_balance(payee_id) == 10.0
    assert reloaded2.get_locked_balance(payee_id) == 40.0


def test_execute_clawback_auth_and_state_invariants(tmp_path: Path):
    core_cr, core_id, _ = _make_crypto(tmp_path, "core")
    outsider_cr, outsider_id, _ = _make_crypto(tmp_path, "outsider")
    _, payee_id, _ = _make_crypto(tmp_path, "payee")
    store_path = tmp_path / "ledger.json"

    ledger = Ledger(storage_path=str(store_path), crypto_service=core_cr, require_signatures=True)
    tx_free = _make_mint_tx(core_cr, core_id, payee_id, amount=25.0, tx_id="tx_free", context_id="cf", ticket_id="tf")
    tx_lock = _make_mint_tx(core_cr, core_id, payee_id, amount=75.0, tx_id="tx_lock", context_id="cl", ticket_id="tl")
    assert ledger.mint_locked_reward(tx_free, 10.0, core_cr, {core_id}, now=1000.0, lock_id="l_free")[0]
    assert ledger.mint_locked_reward(tx_lock, 1000.0, core_cr, {core_id}, now=1000.0, lock_id="l_lock")[0]
    assert len(ledger.release_matured_locks(now=1020.0)) == 1
    assert ledger.get_available_balance(payee_id) == 25.0
    assert ledger.get_locked_balance(payee_id) == 75.0

    valid_cb = _make_clawback(core_cr, core_id, "l_lock", payee_id, reason="plagiarism")

    # Empty core allowlist rejects
    ok, reason = ledger.execute_clawback(valid_cb, core_cr, expected_core_node_ids=set())
    assert not ok and reason == "unauthorized_core_node"

    # Non-core issuer rejects
    outsider_cb = _make_clawback(outsider_cr, outsider_id, "l_lock", payee_id, directive_id="cb_out")
    ok, reason = ledger.execute_clawback(outsider_cb, core_cr, expected_core_node_ids={core_id})
    assert not ok and reason == "unauthorized_core_node"

    # Forged signature rejects
    forged = ClawbackDirective.from_dict({**valid_cb.to_dict(), "reason": "tampered_reason"})
    ok, reason = ledger.execute_clawback(forged, core_cr, expected_core_node_ids={core_id})
    assert not ok and reason == "invalid_signature"

    # Payee mismatch rejects
    wrong_payee = _make_clawback(core_cr, core_id, "l_lock", "wrong_node", directive_id="cb_wp")
    ok, reason = ledger.execute_clawback(wrong_payee, core_cr, expected_core_node_ids={core_id})
    assert not ok and reason == "payee_mismatch"

    # Already-released lock cannot be clawed back
    released_cb = _make_clawback(core_cr, core_id, "l_free", payee_id, directive_id="cb_rel")
    ok, reason = ledger.execute_clawback(released_cb, core_cr, expected_core_node_ids={core_id})
    assert not ok and reason == "lock_already_released"

    # Valid clawback removes locked balance without touching available balance
    ok, reason = ledger.execute_clawback(valid_cb, core_cr, expected_core_node_ids={core_id})
    assert ok and reason == "ok"
    assert ledger.get_available_balance(payee_id) == 25.0
    assert ledger.get_locked_balance(payee_id) == 0.0
    assert ledger.get_total_balance(payee_id) == 25.0
    assert ledger.vesting_locks["l_lock"].status == "clawed_back"
    assert ledger.vesting_locks["l_lock"].reason == "plagiarism"

    # Double clawback rejected
    ok, reason = ledger.execute_clawback(valid_cb, core_cr, expected_core_node_ids={core_id})
    assert not ok and reason == "lock_already_clawed_back"

    # Persisted across reload
    reloaded = Ledger(storage_path=str(store_path), crypto_service=core_cr, require_signatures=True)
    assert reloaded.vesting_locks["l_lock"].status == "clawed_back"
    assert reloaded.get_available_balance(payee_id) == 25.0
    assert reloaded.get_locked_balance(payee_id) == 0.0


# ---------------------------------------------------------------------------
# Part 2: Privacy-Preserving Reconciliation & Disclosure (privacy_settlement.py)
# ---------------------------------------------------------------------------

def test_private_tx_report_strips_identity_and_detail_dual_sigs(tmp_path: Path):
    payer_cr, payer_id, payer_pk = _make_crypto(tmp_path, "payer")
    payee_cr, payee_id, payee_pk = _make_crypto(tmp_path, "payee")

    detail, report = _make_signed_detail_and_report(payer_cr, payer_id, payee_cr, payee_id)
    assert detail.verify_dual_signatures(payer_cr, expected_payer_pub=payer_pk, expected_payee_pub=payee_pk) == (True, "ok")
    assert report.verify(payer_cr, expected_payer_pub=payer_pk) == (True, "ok")

    report_dict = report.to_dict()
    report_json = json.dumps(report_dict)
    for forbidden in ("payer_id", "payee_id", "purpose", "payee_public_key", "payee_signature"):
        assert forbidden not in report_dict
    for leaked_value in (payer_id, payee_id, "secret_dataset_purchase"):
        assert leaked_value not in report_json

    # Self-transfer rejected
    self_detail = PrivateTxDetail(
        tx_id="ptx_self",
        payer_id=payer_id,
        payee_id=payer_id,
        payer_group_id="grp_a",
        payee_group_id="grp_b",
        amount=10.0,
        purpose="loop",
        timestamp="2026-12-20T10:00:00+00:00",
        payer_public_key=payer_pk,
    )
    self_detail.sign_payer(payer_cr)
    self_detail.sign_payee(payer_cr)
    assert not self_detail.verify_dual_signatures(payer_cr)[0]


def test_reconciler_sequential_workflow_auth_and_conservation(tmp_path: Path):
    payer_cr, payer_id, _ = _make_crypto(tmp_path, "payer")
    payee_cr, payee_id, _ = _make_crypto(tmp_path, "payee")
    p_core = _make_crypto(tmp_path, "p_core")
    r_core = _make_crypto(tmp_path, "r_core")
    l_core = _make_crypto(tmp_path, "l_core")
    outsider = _make_crypto(tmp_path, "outsider")

    hm = _make_hierarchy()
    reconciler = CrossGroupReconciler(hierarchy_manager=hm)
    _, report = _make_signed_detail_and_report(payer_cr, payer_id, payee_cr, payee_id, amount=55.0)

    # No-LCA group pair fails closed
    _, island_report = _make_signed_detail_and_report(
        payer_cr, payer_id, payee_cr, payee_id, tx_id="ptx_island", payer_group_id="grp_a", payee_group_id="island"
    )
    assert reconciler.submit_report(island_report, payer_cr) == (False, "lca_group_not_found")

    # Submit valid report + dedup
    assert reconciler.submit_report(report, payer_cr) == (True, "ok")
    assert reconciler.submit_report(report, payer_cr) == (False, "duplicate_tx_id")

    # Out-of-order rejected (payee before payer)
    r_sig = r_core[0].sign_message(attestation_signable(report.tx_id, "payee_core", "grp_b", report.detail_hash, True))
    ok, reason = reconciler.record_core_attestation(
        report.tx_id, "payee_core", "grp_b", r_core[1], r_core[2], r_sig, payer_cr, expected_core_ids={r_core[1]}
    )
    assert not ok and reason == "invalid_state:reported"

    # Empty core allowlist rejects
    p_sig = p_core[0].sign_message(attestation_signable(report.tx_id, "payer_core", "grp_a", report.detail_hash, True))
    ok, reason = reconciler.record_core_attestation(
        report.tx_id, "payer_core", "grp_a", p_core[1], p_core[2], p_sig, payer_cr, expected_core_ids=set()
    )
    assert not ok and reason == "empty_expected_core_ids"

    # Non-core signer rejects
    o_sig = outsider[0].sign_message(attestation_signable(report.tx_id, "payer_core", "grp_a", report.detail_hash, True))
    ok, reason = reconciler.record_core_attestation(
        report.tx_id, "payer_core", "grp_a", outsider[1], outsider[2], o_sig, payer_cr, expected_core_ids={p_core[1]}
    )
    assert not ok and reason == "unauthorized_core_node"

    # Wrong group rejects
    wrong_g_sig = p_core[0].sign_message(attestation_signable(report.tx_id, "payer_core", "grp_b", report.detail_hash, True))
    ok, reason = reconciler.record_core_attestation(
        report.tx_id, "payer_core", "grp_b", p_core[1], p_core[2], wrong_g_sig, payer_cr, expected_core_ids={p_core[1]}
    )
    assert not ok and reason == "group_id_mismatch"

    # Forged signature rejects
    ok, reason = reconciler.record_core_attestation(
        report.tx_id, "payer_core", "grp_a", p_core[1], p_core[2], "AAAA", payer_cr, expected_core_ids={p_core[1]}
    )
    assert not ok and reason == "invalid_signature"

    # Valid sequential payer -> payee -> LCA completes and preserves net conservation
    _run_sequential_settlement(reconciler, report, p_core, r_core, l_core, payer_cr)
    assert reconciler.records[report.tx_id]["status"] == "lca_confirmed"
    assert reconciler.group_ledger_totals["grp_a"] == pytest.approx(-55.0)
    assert reconciler.group_ledger_totals["grp_b"] == pytest.approx(55.0)
    assert sum(reconciler.group_ledger_totals.values()) == pytest.approx(0.0)


def test_reconciler_insufficient_balance_invalidates(tmp_path: Path):
    payer_cr, payer_id, _ = _make_crypto(tmp_path, "payer")
    payee_cr, payee_id, _ = _make_crypto(tmp_path, "payee")
    p_core = _make_crypto(tmp_path, "p_core")
    r_core = _make_crypto(tmp_path, "r_core")

    reconciler = CrossGroupReconciler(hierarchy_manager=_make_hierarchy())
    _, report = _make_signed_detail_and_report(payer_cr, payer_id, payee_cr, payee_id, tx_id="ptx_insuf")
    assert reconciler.submit_report(report, payer_cr) == (True, "ok")

    deny_sig = p_core[0].sign_message(attestation_signable(report.tx_id, "payer_core", "grp_a", report.detail_hash, False))
    ok, reason = reconciler.record_core_attestation(
        report.tx_id,
        "payer_core",
        "grp_a",
        p_core[1],
        p_core[2],
        deny_sig,
        payer_cr,
        expected_core_ids={p_core[1]},
        has_sufficient_balance=False,
    )
    assert not ok and reason == "insufficient_balance"
    assert reconciler.records[report.tx_id]["status"] == "invalidated"
    assert reconciler.group_ledger_totals == {}

    r_sig = r_core[0].sign_message(attestation_signable(report.tx_id, "payee_core", "grp_b", report.detail_hash, True))
    ok, reason = reconciler.record_core_attestation(
        report.tx_id, "payee_core", "grp_b", r_core[1], r_core[2], r_sig, payer_cr, expected_core_ids={r_core[1]}
    )
    assert not ok and reason == "invalid_state:invalidated"


def test_disclosure_tamper_mismatch_and_fraud_sanction(tmp_path: Path):
    payer_cr, payer_id, payer_pk = _make_crypto(tmp_path, "payer")
    payee_cr, payee_id, payee_pk = _make_crypto(tmp_path, "payee")
    p_core = _make_crypto(tmp_path, "p_core")
    r_core = _make_crypto(tmp_path, "r_core")
    l_core = _make_crypto(tmp_path, "l_core")
    outsider = _make_crypto(tmp_path, "outsider")

    gov = GovernanceManager(node_id=l_core[1], storage_path=str(tmp_path / "gov.json"))
    reconciler = CrossGroupReconciler(hierarchy_manager=_make_hierarchy(), governance_manager=gov)

    detail, report = _make_signed_detail_and_report(payer_cr, payer_id, payee_cr, payee_id, tx_id="ptx_fraud", amount=30.0)
    assert reconciler.submit_report(report, payer_cr) == (True, "ok")
    _run_sequential_settlement(reconciler, report, p_core, r_core, l_core, payer_cr)

    order = DisclosureOrder(
        order_id="ord_1",
        tx_id=report.tx_id,
        lca_group_id="root",
        reason="wash_trading_audit",
        issuer_id=l_core[1],
        issuer_public_key=l_core[2],
        scope=["payer_id", "payee_id", "amount", "purpose"],
    )
    order.sign(l_core[0])

    # Empty core allowlist & unauthorized order issuer reject
    assert reconciler.verify_disclosure(order, detail, payer_cr, expected_lca_core_ids=set())[1] == "empty_expected_core_ids"
    bad_order = DisclosureOrder(
        order_id="ord_bad",
        tx_id=report.tx_id,
        lca_group_id="root",
        reason="fake",
        issuer_id=outsider[1],
        issuer_public_key=outsider[2],
        scope=["amount"],
    )
    bad_order.sign(outsider[0])
    assert reconciler.verify_disclosure(bad_order, detail, payer_cr, expected_lca_core_ids={l_core[1]})[1] == "unauthorized_lca_core"

    # Mismatched amount against report with matching detail_hash rejects
    lied_report = PrivateTxReport(
        tx_id="ptx_lie",
        timestamp=detail.timestamp,
        payer_group_id=detail.payer_group_id,
        counterparty_group_id=detail.payee_group_id,
        amount=999.0,  # does not match detail.amount (30.0)
        detail_hash=detail.compute_detail_hash(),
        payer_public_key=payer_pk,
    )
    lied_report.sign(payer_cr)
    assert reconciler.submit_report(lied_report, payer_cr) == (True, "ok")
    lie_order = DisclosureOrder(
        order_id="ord_lie",
        tx_id="ptx_lie",
        lca_group_id="root",
        reason="amount_check",
        issuer_id=l_core[1],
        issuer_public_key=l_core[2],
        scope=["amount"],
    )
    lie_order.sign(l_core[0])
    assert reconciler.verify_disclosure(
        lie_order, detail, payer_cr, expected_lca_core_ids={l_core[1]}
    ) == (False, "detail_tx_id_mismatch")

    # Now use matching tx_id to test detail_amount_mismatch directly
    detail2, _ = _make_signed_detail_and_report(payer_cr, payer_id, payee_cr, payee_id, tx_id="ptx_amt", amount=15.0)
    lied_report2 = PrivateTxReport(
        tx_id="ptx_amt",
        timestamp=detail2.timestamp,
        payer_group_id=detail2.payer_group_id,
        counterparty_group_id=detail2.payee_group_id,
        amount=150.0,
        detail_hash=detail2.compute_detail_hash(),
        payer_public_key=payer_pk,
    )
    lied_report2.sign(payer_cr)
    assert reconciler.submit_report(lied_report2, payer_cr) == (True, "ok")
    lie_order2 = DisclosureOrder(
        order_id="ord_lie2",
        tx_id="ptx_amt",
        lca_group_id="root",
        reason="amount_check",
        issuer_id=l_core[1],
        issuer_public_key=l_core[2],
        scope=["amount"],
    )
    lie_order2.sign(l_core[0])
    assert reconciler.verify_disclosure(
        lie_order2, detail2, payer_cr, expected_lca_core_ids={l_core[1]}
    ) == (False, "detail_amount_mismatch")

    # Valid fraud disclosure reverses totals and sanctions fraud_node_id via GovernanceManager
    ok, reason = reconciler.verify_disclosure(
        order,
        detail,
        payer_cr,
        expected_lca_core_ids={l_core[1]},
        expected_payer_pub=payer_pk,
        expected_payee_pub=payee_pk,
        is_fraud=True,
        fraud_node_id=payer_id,
        sanction_duration_seconds=3600.0,
    )
    assert (ok, reason) == (True, "fraud_invalidated")
    rec = reconciler.records[report.tx_id]
    assert rec["status"] == "invalidated" and rec["fraud"] is True
    assert rec["sanction_id"] is not None
    assert reconciler.group_ledger_totals["grp_a"] == pytest.approx(0.0)
    assert reconciler.group_ledger_totals["grp_b"] == pytest.approx(0.0)
    assert gov.get_active_sanctions(group_id="root", node_id=payer_id)

    # Tampered detail_hash on a second confirmed tx invalidates and reverses totals
    detail3, report3 = _make_signed_detail_and_report(payer_cr, payer_id, payee_cr, payee_id, tx_id="ptx_tamper", amount=20.0)
    assert reconciler.submit_report(report3, payer_cr) == (True, "ok")
    _run_sequential_settlement(reconciler, report3, p_core, r_core, l_core, payer_cr)
    assert reconciler.group_ledger_totals["grp_a"] == pytest.approx(-20.0)
    tampered_detail = PrivateTxDetail.from_dict({**detail3.to_dict(), "purpose": "altered_purpose"})
    order3 = DisclosureOrder(
        order_id="ord_tamper",
        tx_id="ptx_tamper",
        lca_group_id="root",
        reason="hash_audit",
        issuer_id=l_core[1],
        issuer_public_key=l_core[2],
        scope=["purpose"],
    )
    order3.sign(l_core[0])
    assert reconciler.verify_disclosure(
        order3, tampered_detail, payer_cr, expected_lca_core_ids={l_core[1]}
    ) == (False, "detail_hash_mismatch")
    assert reconciler.records["ptx_tamper"]["status"] == "invalidated"
    assert reconciler.group_ledger_totals["grp_a"] == pytest.approx(0.0)
    assert reconciler.group_ledger_totals["grp_b"] == pytest.approx(0.0)
