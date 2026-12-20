"""
Privacy-Preserving Cross-Group Reconciliation & Directional Disclosure (Bit Politeia v1.1 §8).

Implements:
- `PrivateTxDetail`: full transaction detail retained locally by payer and payee only.
- `PrivateTxReport`: group-level settlement report stripped of counterparty IDs and purpose.
- `DisclosureOrder`: LCA common-superior core-node authorization for dispute/fraud disclosure.
- `attestation_signable`: canonical JSON payload for sequential core-node attestations.
- `CrossGroupReconciler`: thread-safe sequential reconciliation engine
  (`reported -> payer_approved -> payee_approved -> lca_confirmed | invalidated`)
  with net group conservation tracking and directional disclosure + fraud sanctioning.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from typing import Any

from .economy import (
    _canonical_json,
    _is_pem_public_key,
    _is_valid_amount,
    _normalize_expected_core_ids,
    _normalize_public_key,
    _now_iso_utc,
    _sign_content,
    _verify_sig,
)

logger = logging.getLogger(__name__)

_VALID_ROLES = ("payer_core", "payee_core", "lca_core")
_ROLE_TRANSITIONS = {
    "payer_core": ("reported", "payer_approved"),
    "payee_core": ("payer_approved", "payee_approved"),
    "lca_core": ("payee_approved", "lca_confirmed"),
}


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _normalize_amount(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return value


def _check_public_key(
    public_key: str,
    expected_public_key: str | None,
    prefix: str = "",
) -> tuple[bool, str]:
    if not _is_pem_public_key(public_key):
        return False, f"{prefix}invalid_public_key"
    if expected_public_key is not None:
        if not _is_pem_public_key(expected_public_key) or (
            _normalize_public_key(public_key) != _normalize_public_key(expected_public_key)
        ):
            return False, f"{prefix}public_key_mismatch"
    return True, "ok"


def _check_core_authority(
    node_id: str,
    expected_core_ids: Iterable[str] | None,
    unauthorized_error: str = "unauthorized_core_node",
) -> tuple[bool, str]:
    if expected_core_ids is None:
        return True, "ok"
    allowed = _normalize_expected_core_ids(expected_core_ids)
    if not allowed:
        return False, "empty_expected_core_ids"
    if not _is_nonempty_str(node_id) or node_id.strip() not in allowed:
        return False, unauthorized_error
    return True, "ok"


def attestation_signable(
    tx_id: str,
    role: str,
    group_id: str,
    detail_hash: str,
    approved: bool,
) -> str:
    """Canonical JSON payload signed by payer_core, payee_core, or lca_core."""
    return _canonical_json(
        {
            "tx_id": tx_id,
            "role": role,
            "group_id": group_id,
            "detail_hash": detail_hash,
            "approved": bool(approved),
        }
    )


@dataclass
class PrivateTxReport:
    """Group-level transaction report that never exposes payer_id, payee_id, or purpose."""

    tx_id: str
    timestamp: str
    payer_group_id: str
    counterparty_group_id: str
    amount: float
    detail_hash: str
    payer_public_key: str = ""
    payer_signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON payload signed by the payer (excludes payer_signature)."""
        return _canonical_json(
            {
                "tx_id": self.tx_id,
                "timestamp": self.timestamp,
                "payer_group_id": self.payer_group_id,
                "counterparty_group_id": self.counterparty_group_id,
                "amount": _normalize_amount(self.amount),
                "detail_hash": self.detail_hash,
                "payer_public_key": self.payer_public_key,
            }
        )

    def sign(self, crypto_service: Any, payer_public_key: str = "") -> str:
        """Sign this group-level report with the payer's crypto_service."""
        if payer_public_key:
            self.payer_public_key = payer_public_key
        elif not self.payer_public_key and callable(
            getattr(crypto_service, "get_public_key_string", None)
        ):
            self.payer_public_key = crypto_service.get_public_key_string()
        self.payer_signature = _sign_content(crypto_service, self.get_signable_content())
        return self.payer_signature

    def verify(
        self,
        crypto_service: Any,
        expected_payer_pub: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of report fields, amount, PEM key, and payer signature."""
        for name in ("tx_id", "timestamp", "payer_group_id", "counterparty_group_id", "detail_hash"):
            if not _is_nonempty_str(getattr(self, name)):
                return False, f"missing_{name}"
        if not _is_valid_amount(self.amount):
            return False, "invalid_amount"
        pk_ok, pk_reason = _check_public_key(self.payer_public_key, expected_payer_pub, "payer_")
        if not pk_ok:
            return False, pk_reason
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.payer_signature,
            self.payer_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrivateTxReport:
        if not isinstance(data, dict):
            raise ValueError("PrivateTxReport data must be a dict")
        known = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        if "amount" in filtered:
            filtered["amount"] = _normalize_amount(filtered["amount"])
        return cls(**filtered)


@dataclass
class PrivateTxDetail:
    """Full private transaction record retained locally by payer and payee only."""

    tx_id: str
    payer_id: str
    payee_id: str
    payer_group_id: str
    payee_group_id: str
    amount: float
    purpose: str
    timestamp: str
    payer_public_key: str
    payee_public_key: str = ""
    payer_signature: str = ""
    payee_signature: str = ""

    def _core_detail_fields(self) -> dict[str, Any]:
        return {
            "tx_id": self.tx_id,
            "payer_id": self.payer_id,
            "payee_id": self.payee_id,
            "payer_group_id": self.payer_group_id,
            "payee_group_id": self.payee_group_id,
            "amount": _normalize_amount(self.amount),
            "purpose": self.purpose,
            "timestamp": self.timestamp,
        }

    def get_signable_content(self) -> str:
        """Canonical JSON of core detail fields (excludes signatures and late-attached keys)."""
        return _canonical_json(self._core_detail_fields())

    def compute_detail_hash(self) -> str:
        """SHA-256 hex digest of canonical JSON core detail fields."""
        return hashlib.sha256(self.get_signable_content().encode("utf-8")).hexdigest()

    def sign_payer(self, crypto_service: Any) -> str:
        """Sign detail payload as payer; auto-populates payer_public_key if unset."""
        if not self.payer_public_key and callable(
            getattr(crypto_service, "get_public_key_string", None)
        ):
            self.payer_public_key = crypto_service.get_public_key_string()
        self.payer_signature = _sign_content(crypto_service, self.get_signable_content())
        return self.payer_signature

    def sign_payee(self, crypto_service: Any) -> str:
        """Sign detail payload as payee; auto-populates payee_public_key if unset."""
        if not self.payee_public_key and callable(
            getattr(crypto_service, "get_public_key_string", None)
        ):
            self.payee_public_key = crypto_service.get_public_key_string()
        self.payee_signature = _sign_content(crypto_service, self.get_signable_content())
        return self.payee_signature

    def verify_dual_signatures(
        self,
        crypto_service: Any,
        expected_payer_pub: str | None = None,
        expected_payee_pub: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of core detail invariants and both party signatures."""
        for name in ("tx_id", "payer_id", "payee_id", "payer_group_id", "payee_group_id", "timestamp"):
            if not _is_nonempty_str(getattr(self, name)):
                return False, f"missing_{name}"
        if not isinstance(self.purpose, str):
            return False, "invalid_purpose"
        if self.payer_id.strip() == self.payee_id.strip():
            return False, "self_transfer_not_allowed"
        if not _is_valid_amount(self.amount):
            return False, "invalid_amount"

        payer_pk_ok, payer_pk_reason = _check_public_key(
            self.payer_public_key, expected_payer_pub, "payer_"
        )
        if not payer_pk_ok:
            return False, payer_pk_reason

        payee_pk_ok, payee_pk_reason = _check_public_key(
            self.payee_public_key, expected_payee_pub, "payee_"
        )
        if not payee_pk_ok:
            return False, payee_pk_reason

        signable = self.get_signable_content()
        p_ok, p_reason = _verify_sig(crypto_service, signable, self.payer_signature, self.payer_public_key)
        if not p_ok:
            return False, f"payer_{p_reason}"

        r_ok, r_reason = _verify_sig(crypto_service, signable, self.payee_signature, self.payee_public_key)
        if not r_ok:
            return False, f"payee_{r_reason}"

        return True, "ok"

    def to_report(self, include_signature: bool = True) -> PrivateTxReport:
        """Convert to a privacy-preserving report stripping counterparty IDs, purpose, and payee fields.

        Note: `PrivateTxReport.verify()` validates a signature over the report's own signable
        content, so callers submitting the report should invoke `report.sign(payer_crypto)` first.
        """
        return PrivateTxReport(
            tx_id=self.tx_id,
            timestamp=self.timestamp,
            payer_group_id=self.payer_group_id,
            counterparty_group_id=self.payee_group_id,
            amount=_normalize_amount(self.amount),
            detail_hash=self.compute_detail_hash(),
            payer_public_key=self.payer_public_key if include_signature else "",
            payer_signature=self.payer_signature if include_signature else "",
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrivateTxDetail:
        if not isinstance(data, dict):
            raise ValueError("PrivateTxDetail data must be a dict")
        known = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        if "amount" in filtered:
            filtered["amount"] = _normalize_amount(filtered["amount"])
        return cls(**filtered)


@dataclass
class DisclosureOrder:
    """Signed directional-disclosure order issued by the LCA common-superior group core."""

    order_id: str
    tx_id: str
    lca_group_id: str
    reason: str
    issuer_id: str
    issuer_public_key: str
    scope: list[str]
    timestamp: str = field(default_factory=_now_iso_utc)
    signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON payload signed by the LCA core node (excludes signature)."""
        norm_scope = (
            sorted(s.strip() for s in self.scope if isinstance(s, str) and s.strip())
            if isinstance(self.scope, (list, tuple, set))
            else self.scope
        )
        return _canonical_json(
            {
                "order_id": self.order_id,
                "tx_id": self.tx_id,
                "lca_group_id": self.lca_group_id,
                "reason": self.reason,
                "issuer_id": self.issuer_id,
                "issuer_public_key": self.issuer_public_key,
                "scope": norm_scope,
                "timestamp": self.timestamp,
            }
        )

    def sign(self, crypto_service: Any) -> str:
        """Sign this disclosure order with the LCA core node's crypto_service."""
        if not self.issuer_public_key and callable(
            getattr(crypto_service, "get_public_key_string", None)
        ):
            self.issuer_public_key = crypto_service.get_public_key_string()
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_lca_core_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of disclosure order metadata, LCA authority, and signature."""
        for name in ("order_id", "tx_id", "lca_group_id", "issuer_id", "timestamp"):
            if not _is_nonempty_str(getattr(self, name)):
                return False, f"missing_{name}"
        if not isinstance(self.reason, str):
            return False, "invalid_reason"
        if (
            not isinstance(self.scope, list)
            or not self.scope
            or not all(_is_nonempty_str(item) for item in self.scope)
        ):
            return False, "invalid_scope"

        auth_ok, auth_reason = _check_core_authority(
            self.issuer_id, expected_lca_core_ids, "unauthorized_lca_core"
        )
        if not auth_ok:
            return False, auth_reason

        pk_ok, pk_reason = _check_public_key(self.issuer_public_key, expected_public_key)
        if not pk_ok:
            return False, pk_reason

        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.issuer_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["scope"] = list(self.scope)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DisclosureOrder:
        if not isinstance(data, dict):
            raise ValueError("DisclosureOrder data must be a dict")
        known = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        if "scope" in filtered and isinstance(filtered["scope"], (list, tuple, set)):
            filtered["scope"] = list(filtered["scope"])
        return cls(**filtered)


class CrossGroupReconciler:
    """Thread-safe reconciler for privacy-preserving cross-group settlement and disclosure."""

    def __init__(self, hierarchy_manager: Any = None, governance_manager: Any = None):
        self._lock = threading.RLock()
        self.hierarchy_manager = hierarchy_manager
        self.governance_manager = governance_manager
        self.records: dict[str, dict[str, Any]] = {}
        self.group_ledger_totals: dict[str, float] = {}

    def _reverse_ledger_locked(self, record: dict[str, Any]) -> None:
        if not record.get("ledger_applied"):
            return
        report = record["report"]
        amount = float(report["amount"])
        payer_g = report["payer_group_id"]
        counterparty_g = report["counterparty_group_id"]
        self.group_ledger_totals[payer_g] = self.group_ledger_totals.get(payer_g, 0.0) + amount
        self.group_ledger_totals[counterparty_g] = (
            self.group_ledger_totals.get(counterparty_g, 0.0) - amount
        )
        record["ledger_applied"] = False

    def submit_report(
        self,
        report_data: PrivateTxReport | dict[str, Any],
        crypto_service: Any,
        expected_payer_pub: str | None = None,
    ) -> tuple[bool, str]:
        """Verify and register a group-level PrivateTxReport (fail-closed if no LCA)."""
        try:
            report = (
                report_data
                if isinstance(report_data, PrivateTxReport)
                else PrivateTxReport.from_dict(report_data)
            )
        except Exception as exc:
            logger.warning(f"[PrivacySettlement] Malformed report: {exc}")
            return False, "malformed_report"

        ok, reason = report.verify(crypto_service, expected_payer_pub=expected_payer_pub)
        if not ok:
            return False, reason

        find_lca = (
            getattr(self.hierarchy_manager, "find_lca_group", None)
            if self.hierarchy_manager is not None
            else None
        )
        if not callable(find_lca):
            return False, "hierarchy_manager_unavailable"
        lca_group_id = find_lca(report.payer_group_id, report.counterparty_group_id)
        if not _is_nonempty_str(lca_group_id):
            return False, "lca_group_not_found"

        with self._lock:
            if report.tx_id in self.records:
                return False, "duplicate_tx_id"
            self.records[report.tx_id] = {
                "report": report.to_dict(),
                "lca_group_id": lca_group_id,
                "status": "reported",
                "attestations": {},
                "ledger_applied": False,
                "disclosed": False,
                "disclosure_orders": [],
                "fraud": False,
                "sanction_id": None,
            }
        return True, "ok"

    def record_core_attestation(
        self,
        tx_id: str,
        role: str,
        group_id: str,
        core_node_id: str,
        core_public_key: str,
        signature: str,
        crypto_service: Any,
        expected_core_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
        has_sufficient_balance: bool = True,
    ) -> tuple[bool, str]:
        """Record a sequential core-node attestation and confirm on LCA approval."""
        if role not in _VALID_ROLES:
            return False, "invalid_role"
        if not _is_nonempty_str(tx_id):
            return False, "missing_tx_id"
        if not _is_nonempty_str(group_id):
            return False, "missing_group_id"
        if not _is_nonempty_str(core_node_id):
            return False, "missing_core_node_id"

        auth_ok, auth_reason = _check_core_authority(core_node_id, expected_core_ids)
        if not auth_ok:
            return False, auth_reason

        pk_ok, pk_reason = _check_public_key(core_public_key, expected_public_key)
        if not pk_ok:
            return False, pk_reason

        required_state, next_state = _ROLE_TRANSITIONS[role]
        approved = bool(has_sufficient_balance) if role == "payer_core" else True

        with self._lock:
            record = self.records.get(tx_id)
            if record is None:
                return False, "tx_not_found"
            if record["status"] != required_state:
                return False, f"invalid_state:{record['status']}"

            report = record["report"]
            expected_group = {
                "payer_core": report["payer_group_id"],
                "payee_core": report["counterparty_group_id"],
                "lca_core": record["lca_group_id"],
            }[role]
            if group_id != expected_group:
                return False, "group_id_mismatch"

            signable = attestation_signable(tx_id, role, group_id, report["detail_hash"], approved)
            sig_ok, sig_reason = _verify_sig(crypto_service, signable, signature, core_public_key)
            if not sig_ok:
                return False, sig_reason

            record["attestations"][role] = {
                "group_id": group_id,
                "core_node_id": core_node_id,
                "core_public_key": core_public_key,
                "signature": signature,
                "approved": approved,
                "timestamp": _now_iso_utc(),
            }

            if role == "payer_core" and not has_sufficient_balance:
                record["status"] = "invalidated"
                return False, "insufficient_balance"

            record["status"] = next_state
            if role == "lca_core" and not record["ledger_applied"]:
                amount = float(report["amount"])
                payer_g = report["payer_group_id"]
                counterparty_g = report["counterparty_group_id"]
                self.group_ledger_totals[payer_g] = (
                    self.group_ledger_totals.get(payer_g, 0.0) - amount
                )
                self.group_ledger_totals[counterparty_g] = (
                    self.group_ledger_totals.get(counterparty_g, 0.0) + amount
                )
                record["ledger_applied"] = True

        return True, "ok"

    def verify_disclosure(
        self,
        order_data: DisclosureOrder | dict[str, Any],
        detail_data: PrivateTxDetail | dict[str, Any],
        crypto_service: Any,
        expected_lca_core_ids: Iterable[str] | None = None,
        expected_order_pub: str | None = None,
        expected_payer_pub: str | None = None,
        expected_payee_pub: str | None = None,
        is_fraud: bool = False,
        fraud_node_id: str = "",
        sanction_duration_seconds: float = 86400.0,
    ) -> tuple[bool, str]:
        """Verify an LCA DisclosureOrder against a revealed PrivateTxDetail and handle fraud."""
        try:
            order = (
                order_data
                if isinstance(order_data, DisclosureOrder)
                else DisclosureOrder.from_dict(order_data)
            )
        except Exception as exc:
            logger.warning(f"[PrivacySettlement] Malformed disclosure order: {exc}")
            return False, "malformed_disclosure_order"

        try:
            detail = (
                detail_data
                if isinstance(detail_data, PrivateTxDetail)
                else PrivateTxDetail.from_dict(detail_data)
            )
        except Exception as exc:
            logger.warning(f"[PrivacySettlement] Malformed tx detail: {exc}")
            return False, "malformed_tx_detail"

        order_ok, order_reason = order.verify(
            crypto_service,
            expected_lca_core_ids=expected_lca_core_ids,
            expected_public_key=expected_order_pub,
        )
        if not order_ok:
            return False, order_reason

        sanction_kwargs: dict[str, Any] | None = None
        with self._lock:
            record = self.records.get(order.tx_id)
            if record is None:
                return False, "tx_not_found"
            if order.lca_group_id != record["lca_group_id"]:
                return False, "lca_group_mismatch"
            if detail.tx_id != order.tx_id:
                return False, "detail_tx_id_mismatch"

            report = record["report"]
            if detail.compute_detail_hash() != report["detail_hash"]:
                record["status"] = "invalidated"
                self._reverse_ledger_locked(record)
                return False, "detail_hash_mismatch"

            if not _is_valid_amount(detail.amount) or float(detail.amount) != float(report["amount"]):
                return False, "detail_amount_mismatch"
            if (
                detail.payer_group_id != report["payer_group_id"]
                or detail.payee_group_id != report["counterparty_group_id"]
            ):
                return False, "detail_group_mismatch"

            if report.get("payer_public_key") and (
                _normalize_public_key(detail.payer_public_key)
                != _normalize_public_key(report["payer_public_key"])
            ):
                return False, "detail_payer_key_mismatch"

            sig_ok, sig_reason = detail.verify_dual_signatures(
                crypto_service,
                expected_payer_pub=expected_payer_pub,
                expected_payee_pub=expected_payee_pub,
            )
            if not sig_ok:
                return False, sig_reason

            record["disclosed"] = True
            record["disclosure_orders"].append(order.to_dict())

            if is_fraud:
                record["fraud"] = True
                record["status"] = "invalidated"
                self._reverse_ledger_locked(record)
                if self.governance_manager is not None and _is_nonempty_str(fraud_node_id):
                    sanction_kwargs = {
                        "node_id": fraud_node_id.strip(),
                        "group_id": order.lca_group_id,
                        "reason": f"fraud_disclosure:{order.tx_id}:{order.reason}",
                        "restricted_actions": ["transfer", "propose", "vote", "core_eligible"],
                        "duration_seconds": sanction_duration_seconds,
                        "issued_by": order.issuer_id,
                        "expected_core_node_ids": (
                            _normalize_expected_core_ids(expected_lca_core_ids)
                            if expected_lca_core_ids is not None
                            else None
                        ),
                    }

        if sanction_kwargs is not None:
            s_ok, s_rec, s_reason = self.governance_manager.issue_sanction(**sanction_kwargs)
            if s_ok and s_rec is not None:
                with self._lock:
                    self.records[order.tx_id]["sanction_id"] = s_rec.sanction_id
            else:
                logger.warning(
                    f"[PrivacySettlement] Failed to issue fraud sanction for {order.tx_id}: {s_reason}"
                )

        return (True, "fraud_invalidated") if is_fraud else (True, "ok")
