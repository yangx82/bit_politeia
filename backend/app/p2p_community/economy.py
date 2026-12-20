import asyncio
import json
import logging
import math
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from typing import Any

from .security_guard import canonical_json, is_valid_pem

UTC = timezone.utc

logger = logging.getLogger(__name__)


def _now_iso_utc() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_json(data: dict[str, Any]) -> str:
    return canonical_json(data, ensure_ascii=False)


_is_pem_public_key = is_valid_pem


def _normalize_public_key(key: str | None) -> str:
    return (key or "").strip()


def _is_valid_amount(amount: Any) -> bool:
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return False
    return math.isfinite(amount) and amount > 0


def _normalize_expected_core_ids(
    expected_core_node_ids: Iterable[str] | None,
) -> set[str] | None:
    if expected_core_node_ids is None:
        return None
    return {
        item.strip()
        for item in expected_core_node_ids
        if isinstance(item, str) and item.strip()
    }


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw)
    raise ValueError(f"Unsupported timestamp value: {value!r}")


def _verify_sig(
    crypto_service: Any,
    message: str,
    signature: str,
    public_key: str,
) -> tuple[bool, str]:
    verify_fn = (
        getattr(crypto_service, "verify_signature", None)
        if crypto_service is not None
        else None
    )
    if not callable(verify_fn):
        return False, "crypto_service_unavailable"
    if not signature or not isinstance(signature, str):
        return False, "missing_signature"
    if not _is_pem_public_key(public_key):
        return False, "invalid_public_key"
    try:
        valid = verify_fn(message, signature, public_key) is True
    except Exception as exc:
        logger.warning(f"[Economy] Signature verification error: {exc}")
        return False, "signature_verification_error"
    if not valid:
        return False, "invalid_signature"
    return True, "ok"


def _sign_content(crypto_service: Any, content: str) -> str:
    if crypto_service is None or not hasattr(crypto_service, "sign_message"):
        raise ValueError("crypto_service with sign_message is required")
    return crypto_service.sign_message(content)


def _is_mint_tx(tx: "Transaction") -> bool:
    return tx.payer_id == "system" or (tx.category or "").upper() == "MINT"


@dataclass
class ConsensusTicket:
    """Signed Core-Node consensus ticket authorizing Stater minting (Bit Politeia v1.1 §7)."""

    ticket_id: str
    context_id: str
    group_id: str
    total_nodes: int
    evaluator_ids: list[str]
    suggested_amount: float
    core_node_id: str
    core_public_key: str
    payee_id: str = ""
    proposer_id: str = ""
    timestamp: str = field(default_factory=_now_iso_utc)
    signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON payload signed by the issuing Core Node (excludes signature)."""
        payload = {
            "ticket_id": self.ticket_id,
            "context_id": self.context_id,
            "group_id": self.group_id,
            "total_nodes": self.total_nodes,
            "evaluator_ids": sorted(
                e.strip() for e in self.evaluator_ids if isinstance(e, str) and e.strip()
            ),
            "suggested_amount": float(self.suggested_amount)
            if isinstance(self.suggested_amount, (int, float))
            and not isinstance(self.suggested_amount, bool)
            else self.suggested_amount,
            "core_node_id": self.core_node_id,
            "core_public_key": self.core_public_key,
            "payee_id": self.payee_id,
            "proposer_id": self.proposer_id,
            "timestamp": self.timestamp,
        }
        return _canonical_json(payload)

    def sign(self, crypto_service: Any) -> str:
        """Sign this consensus ticket using the issuing Core Node's crypto_service."""
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
        min_total_nodes: int = 4,
        min_evaluators: int = 3,
    ) -> tuple[bool, str]:
        """Strictly verify v1.1 §7 minting threshold, self-eval exclusion, and signature."""
        if not self.ticket_id or not isinstance(self.ticket_id, str):
            return False, "missing_ticket_id"
        if not self.context_id or not isinstance(self.context_id, str):
            return False, "missing_context_id"
        if not self.group_id or not isinstance(self.group_id, str):
            return False, "missing_group_id"
        if not self.core_node_id or not isinstance(self.core_node_id, str):
            return False, "missing_core_node_id"

        if isinstance(self.total_nodes, bool) or not isinstance(self.total_nodes, int):
            return False, "invalid_total_nodes"
        if self.total_nodes < min_total_nodes:
            return False, f"insufficient_total_nodes:{self.total_nodes}<{min_total_nodes}"

        if not _is_valid_amount(self.suggested_amount):
            return False, "invalid_suggested_amount"

        if not isinstance(self.evaluator_ids, (list, tuple, set)):
            return False, "invalid_evaluator_ids"

        # Exclude proposer_id from evaluator quorum; if proposer_id is empty, exclude payee_id.
        excluded_id = ""
        if isinstance(self.proposer_id, str) and self.proposer_id.strip():
            excluded_id = self.proposer_id.strip()
        elif isinstance(self.payee_id, str) and self.payee_id.strip():
            excluded_id = self.payee_id.strip()

        unique_evaluators = {
            e.strip()
            for e in self.evaluator_ids
            if isinstance(e, str) and e.strip() and e.strip() != excluded_id
        }
        if len(unique_evaluators) < min_evaluators:
            return False, f"insufficient_evaluators:{len(unique_evaluators)}<{min_evaluators}"

        expected_core_set = _normalize_expected_core_ids(expected_core_node_ids)
        if expected_core_set is not None and self.core_node_id not in expected_core_set:
            return False, "unauthorized_core_node"

        if not _is_pem_public_key(self.core_public_key):
            return False, "invalid_core_public_key"

        if expected_public_key is not None:
            if not _is_pem_public_key(expected_public_key) or (
                _normalize_public_key(self.core_public_key)
                != _normalize_public_key(expected_public_key)
            ):
                return False, "core_public_key_mismatch"

        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.core_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ConsensusTicket":
        if not isinstance(data, dict):
            raise ValueError("ConsensusTicket data must be a dict")
        known_fields = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        if "evaluator_ids" in filtered and isinstance(
            filtered["evaluator_ids"], (list, tuple, set)
        ):
            filtered["evaluator_ids"] = list(filtered["evaluator_ids"])
        if "suggested_amount" in filtered:
            val = filtered["suggested_amount"]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                filtered["suggested_amount"] = float(val)
        return cls(**filtered)


@dataclass
class SettlementProof:
    """Signed Core-Node confirmation for TX_SETTLEMENT (Bit Politeia v1.1 §8)."""

    settlement_id: str
    transaction_id: str
    group_id: str
    core_node_id: str
    core_public_key: str
    status: str  # "SETTLED" or "REJECTED"
    reason: str = ""
    timestamp: str = field(default_factory=_now_iso_utc)
    signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON payload signed by the settling Core Node (excludes signature)."""
        payload = {
            "settlement_id": self.settlement_id,
            "transaction_id": self.transaction_id,
            "group_id": self.group_id,
            "core_node_id": self.core_node_id,
            "core_public_key": self.core_public_key,
            "status": self.status,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }
        return _canonical_json(payload)

    def sign(self, crypto_service: Any) -> str:
        """Sign this settlement proof using the Core Node's crypto_service."""
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Strictly verify core-node authorization, status, PEM key, and signature."""
        if not self.settlement_id or not isinstance(self.settlement_id, str):
            return False, "missing_settlement_id"
        if not self.transaction_id or not isinstance(self.transaction_id, str):
            return False, "missing_transaction_id"
        if not self.group_id or not isinstance(self.group_id, str):
            return False, "missing_group_id"
        if not self.core_node_id or not isinstance(self.core_node_id, str):
            return False, "missing_core_node_id"
        if self.status not in {"SETTLED", "REJECTED"}:
            return False, f"invalid_settlement_status:{self.status}"

        expected_core_set = _normalize_expected_core_ids(expected_core_node_ids)
        if expected_core_set is not None and self.core_node_id not in expected_core_set:
            return False, "unauthorized_core_node"

        if not _is_pem_public_key(self.core_public_key):
            return False, "invalid_core_public_key"

        if expected_public_key is not None:
            if not _is_pem_public_key(expected_public_key) or (
                _normalize_public_key(self.core_public_key)
                != _normalize_public_key(expected_public_key)
            ):
                return False, "core_public_key_mismatch"

        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.core_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SettlementProof":
        if not isinstance(data, dict):
            raise ValueError("SettlementProof data must be a dict")
        known_fields = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered)


@dataclass
class RewardVestingLock:
    """Time-locked research reward entry preventing immediate spending (v1.1 §7 & §10)."""

    lock_id: str
    transaction_id: str
    payee_id: str
    amount: float
    unlock_at: float
    created_at: float
    status: str = "locked"  # "locked" | "released" | "clawed_back"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RewardVestingLock":
        if not isinstance(data, dict):
            raise ValueError("RewardVestingLock data must be a dict")
        known_fields = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        for num_field in ("amount", "unlock_at", "created_at"):
            if num_field in filtered:
                val = filtered[num_field]
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    filtered[num_field] = float(val)
        status = filtered.get("status", "locked")
        if status not in {"locked", "released", "clawed_back"}:
            raise ValueError(f"Invalid vesting lock status: {status!r}")
        return cls(**filtered)


@dataclass
class ClawbackDirective:
    """Signed Core-Node directive clawing back a locked reward for misconduct (v1.1 §7 & §10)."""

    directive_id: str
    lock_id: str
    payee_id: str
    group_id: str
    reason: str
    issuer_id: str
    issuer_public_key: str
    timestamp: str = field(default_factory=_now_iso_utc)
    signature: str = ""

    def get_signable_content(self) -> str:
        """Canonical JSON payload signed by the issuing Core Node (excludes signature)."""
        payload = {
            "directive_id": self.directive_id,
            "lock_id": self.lock_id,
            "payee_id": self.payee_id,
            "group_id": self.group_id,
            "reason": self.reason,
            "issuer_id": self.issuer_id,
            "issuer_public_key": self.issuer_public_key,
            "timestamp": self.timestamp,
        }
        return _canonical_json(payload)

    def sign(self, crypto_service: Any) -> str:
        """Sign this clawback directive using the issuing Core Node's crypto_service."""
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of clawback core-node auth, PEM key, and signature."""
        for attr in ("directive_id", "lock_id", "payee_id", "group_id", "issuer_id", "timestamp"):
            val = getattr(self, attr)
            if not val or not isinstance(val, str):
                return False, f"missing_{attr}"
        if not isinstance(self.reason, str) or not self.reason.strip():
            return False, "missing_reason"

        expected_core_set = _normalize_expected_core_ids(expected_core_node_ids)
        if expected_core_set is not None and self.issuer_id not in expected_core_set:
            return False, "unauthorized_core_node"

        if not _is_pem_public_key(self.issuer_public_key):
            return False, "invalid_issuer_public_key"

        if expected_public_key is not None:
            if not _is_pem_public_key(expected_public_key) or (
                _normalize_public_key(self.issuer_public_key)
                != _normalize_public_key(expected_public_key)
            ):
                return False, "issuer_public_key_mismatch"

        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.issuer_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClawbackDirective":
        if not isinstance(data, dict):
            raise ValueError("ClawbackDirective data must be a dict")
        known_fields = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered)


@dataclass
class Transaction:
    transaction_id: str
    payer_id: str
    payee_id: str
    amount: float
    details: str
    category: str = "TRANSFER"  # e.g., TRANSFER, REWARD, PENALTY, GOVERNANCE, MINT
    context_id: str | None = None  # e.g., proposal_id, election_id, or message_id
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    signature: str = ""
    payer_public_key: str = ""
    consensus_ticket: dict[str, Any] | None = None
    settlement_proof: dict[str, Any] | None = None

    def get_signable_content(self) -> str:
        """Canonical JSON payload signed by payer (excludes signature and settlement_proof)."""
        ts_str = (
            self.timestamp.isoformat()
            if isinstance(self.timestamp, datetime)
            else str(self.timestamp)
        )
        amount_val: Any = self.amount
        if isinstance(self.amount, (int, float)) and not isinstance(self.amount, bool):
            amount_val = float(self.amount)
        payload = {
            "transaction_id": self.transaction_id,
            "payer_id": self.payer_id,
            "payee_id": self.payee_id,
            "amount": amount_val,
            "details": self.details,
            "category": self.category,
            "context_id": self.context_id,
            "timestamp": ts_str,
            "payer_public_key": self.payer_public_key,
            "consensus_ticket": self.consensus_ticket,
        }
        return _canonical_json(payload)

    def sign(self, crypto_service: Any, payer_public_key: str = "") -> str:
        """Sign this transaction; sets payer_public_key first if provided."""
        if payer_public_key:
            self.payer_public_key = payer_public_key
        elif not self.payer_public_key and hasattr(crypto_service, "get_public_key_string"):
            self.payer_public_key = crypto_service.get_public_key_string()
        self.signature = _sign_content(crypto_service, self.get_signable_content())
        return self.signature

    def verify_signature(
        self,
        crypto_service: Any,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Verify payer signature against payer_public_key and optional expected key."""
        pk = _normalize_public_key(self.payer_public_key)
        expected_pk = (
            _normalize_public_key(expected_public_key)
            if expected_public_key is not None
            else None
        )
        if expected_pk is not None:
            if not _is_pem_public_key(expected_pk):
                return False, "invalid_expected_public_key"
            if pk and pk != expected_pk:
                return False, "payer_public_key_mismatch"
            pk_to_use = pk or expected_pk
        else:
            pk_to_use = pk
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            pk_to_use,
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if isinstance(d["timestamp"], datetime):
            d["timestamp"] = d["timestamp"].isoformat()
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Transaction":
        if not isinstance(data, dict):
            raise ValueError("Transaction data must be a dict")
        known_fields = {f.name for f in fields(cls)}
        filtered: dict[str, Any] = {k: v for k, v in data.items() if k in known_fields}
        if "timestamp" in filtered and isinstance(filtered["timestamp"], str):
            filtered["timestamp"] = _parse_datetime(filtered["timestamp"])
        if "amount" in filtered:
            val = filtered["amount"]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                filtered["amount"] = float(val)
        if "consensus_ticket" in filtered:
            ticket = filtered["consensus_ticket"]
            if isinstance(ticket, ConsensusTicket):
                filtered["consensus_ticket"] = ticket.to_dict()
            elif isinstance(ticket, dict):
                filtered["consensus_ticket"] = dict(ticket)
            elif ticket is not None:
                filtered["consensus_ticket"] = None
        if "settlement_proof" in filtered:
            proof = filtered["settlement_proof"]
            if isinstance(proof, SettlementProof):
                filtered["settlement_proof"] = proof.to_dict()
            elif isinstance(proof, dict):
                filtered["settlement_proof"] = dict(proof)
            elif proof is not None:
                filtered["settlement_proof"] = None
        return cls(**filtered)


class Ledger:
    def __init__(
        self,
        storage_path: str | None = None,
        crypto_service: Any | None = None,
        require_signatures: bool = False,
        require_consensus_mint: bool | None = None,
        public_key_resolver: Callable[[str], str | None] | None = None,
        core_node_resolver: Callable[[str], Iterable[str] | None] | None = None,
        min_total_nodes: int = 4,
        min_evaluators: int = 3,
    ):
        self._lock = threading.RLock()
        self.balances: dict[str, float] = {}
        self.transactions: list[Transaction] = []
        self.vesting_locks: dict[str, RewardVestingLock] = {}
        self.storage_path = storage_path
        self.crypto_service = crypto_service
        self.require_signatures = require_signatures
        # Default strict consensus minting whenever crypto_service is provided;
        # legacy Ledger(storage_path=None) without crypto_service preserves existing unit tests.
        # Settlement/mint ingestion entrypoints (issue_settlement/apply_settlement/ingest_mint_transaction)
        # ALWAYS enforce strict fail-closed verification regardless of this flag.
        self.require_consensus_mint = (
            bool(crypto_service is not None)
            if require_consensus_mint is None
            else bool(require_consensus_mint)
        )
        self.public_key_resolver = public_key_resolver
        self.core_node_resolver = core_node_resolver
        self.min_total_nodes = min_total_nodes
        self.min_evaluators = min_evaluators
        self._event_callback = None

        if self.storage_path:
            self.load_state()

    def set_event_callback(self, callback):
        """Set callback function for transaction events.

        Args:
            callback: Sync or async function that accepts (event_type, transaction_data)
        """
        self._event_callback = callback

    def _emit_event(self, event_type: str, event_data: dict[str, Any]) -> None:
        if not self._event_callback:
            return
        try:
            if asyncio.iscoroutinefunction(self._event_callback):
                asyncio.ensure_future(self._event_callback(event_type, event_data))
            else:
                self._event_callback(event_type, event_data)
        except Exception as e:
            logger.warning(f"Transaction event callback failed: {e}")

    def _resolve_public_key(self, node_id: str, explicit: str | None = None) -> str | None:
        if _is_pem_public_key(explicit):
            return explicit
        if self.public_key_resolver and node_id:
            try:
                resolved = self.public_key_resolver(node_id)
                if isinstance(resolved, str) and resolved.strip():
                    return resolved
            except Exception as exc:
                logger.warning(f"[Economy] public_key_resolver failed for {node_id}: {exc}")
        return explicit

    def _resolve_core_node_ids(
        self,
        group_id: str,
        explicit: Iterable[str] | None = None,
    ) -> set[str] | None:
        if explicit is not None:
            return _normalize_expected_core_ids(explicit)
        if self.core_node_resolver and group_id:
            try:
                resolved = self.core_node_resolver(group_id)
                if resolved is not None:
                    return _normalize_expected_core_ids(resolved)
            except Exception as exc:
                logger.warning(f"[Economy] core_node_resolver failed for {group_id}: {exc}")
        return None

    def get_balance(self, node_id: str) -> float:
        with self._lock:
            return self.balances.get(node_id, 0.0)

    def get_available_balance(self, node_id: str) -> float:
        return self.get_balance(node_id)

    def get_locked_balance(self, node_id: str) -> float:
        with self._lock:
            return sum(
                lock.amount
                for lock in self.vesting_locks.values()
                if lock.payee_id == node_id and lock.status == "locked"
            )

    def get_total_balance(self, node_id: str) -> float:
        with self._lock:
            return self.balances.get(node_id, 0.0) + sum(
                lock.amount
                for lock in self.vesting_locks.values()
                if lock.payee_id == node_id and lock.status == "locked"
            )

    def has_transaction_id(self, transaction_id: str) -> bool:
        with self._lock:
            return any(tx.transaction_id == transaction_id for tx in self.transactions)

    def get_transaction_by_context(
        self, context_id: str, category: str | None = None
    ) -> Transaction | None:
        """Find an existing transaction by context_id and optionally category."""
        with self._lock:
            for tx in self.transactions:
                if tx.context_id == context_id:
                    if category is None or tx.category == category:
                        return tx
            return None

    def credit(self, node_id: str, amount: float):
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount < 0:
            raise ValueError("Cannot credit negative or non-finite amount")
        with self._lock:
            self.balances[node_id] = self.balances.get(node_id, 0.0) + float(amount)
            self.save_state()

    def _verify_consensus_ticket_for_tx(
        self,
        tx: Transaction,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        min_total_nodes: int | None = None,
        min_evaluators: int | None = None,
        settlement_proof: SettlementProof | None = None,
        expected_proof_public_key: str | None = None,
        ticket_public_key_resolver: Callable[[str], str | None] | None = None,
    ) -> tuple[bool, ConsensusTicket | None, str]:
        if not isinstance(tx.consensus_ticket, dict):
            return False, None, "missing_consensus_ticket"
        try:
            ticket = ConsensusTicket.from_dict(tx.consensus_ticket)
        except Exception as exc:
            logger.warning(f"[Economy] Invalid consensus ticket payload: {exc}")
            return False, None, "malformed_consensus_ticket"

        core_ids = self._resolve_core_node_ids(ticket.group_id, expected_core_node_ids)
        if settlement_proof is not None:
            if not ticket.core_node_id or not isinstance(ticket.core_node_id, str):
                return False, ticket, "missing_core_node_id"
            if ticket.core_node_id == settlement_proof.core_node_id:
                expected_core_pk = (
                    expected_proof_public_key
                    if expected_proof_public_key is not None
                    else settlement_proof.core_public_key
                )
            else:
                resolver = (
                    ticket_public_key_resolver
                    if ticket_public_key_resolver is not None
                    else self.public_key_resolver
                )
                if not callable(resolver):
                    return False, ticket, "ticket_core_public_key_unresolved"
                try:
                    resolved = resolver(ticket.core_node_id)
                except Exception as exc:
                    logger.warning(
                        f"[Economy] ticket_public_key_resolver failed for {ticket.core_node_id}: {exc}"
                    )
                    return False, ticket, "ticket_core_public_key_unresolved"
                if not _is_pem_public_key(resolved):
                    return False, ticket, "ticket_core_public_key_unresolved"
                expected_core_pk = resolved
        else:
            expected_core_pk = self._resolve_public_key(ticket.core_node_id)

        ok, reason = ticket.verify(
            crypto_service,
            expected_core_node_ids=core_ids,
            expected_public_key=expected_core_pk,
            min_total_nodes=self.min_total_nodes if min_total_nodes is None else min_total_nodes,
            min_evaluators=self.min_evaluators if min_evaluators is None else min_evaluators,
        )
        if not ok:
            return False, ticket, reason

        if tx.context_id and ticket.context_id != tx.context_id:
            return False, ticket, "ticket_context_mismatch"
        if ticket.payee_id and ticket.payee_id != tx.payee_id:
            return False, ticket, "ticket_payee_mismatch"
        if tx.amount > ticket.suggested_amount:
            return False, ticket, "amount_exceeds_ticket"

        return True, ticket, "ok"

    def _verify_transaction_internal(
        self,
        tx: Transaction,
        crypto_service: Any | None,
        expected_core_node_ids: Iterable[str] | None = None,
        min_total_nodes: int | None = None,
        min_evaluators: int | None = None,
        require_signature: bool = False,
        require_consensus_mint: bool = False,
        settlement_proof: SettlementProof | None = None,
        expected_proof_public_key: str | None = None,
        ticket_public_key_resolver: Callable[[str], str | None] | None = None,
    ) -> tuple[bool, ConsensusTicket | None, str]:
        if not tx.transaction_id or not isinstance(tx.transaction_id, str):
            return False, None, "missing_transaction_id"
        if not tx.payer_id or not isinstance(tx.payer_id, str):
            return False, None, "missing_payer_id"
        if not tx.payee_id or not isinstance(tx.payee_id, str):
            return False, None, "missing_payee_id"
        if not _is_valid_amount(tx.amount):
            return False, None, "invalid_amount"

        if self.has_transaction_id(tx.transaction_id):
            return False, None, "duplicate_transaction_id"

        if tx.context_id:
            existing = self.get_transaction_by_context(tx.context_id, tx.category)
            if existing is not None:
                return False, None, "duplicate_context_transaction"

        if _is_mint_tx(tx):
            if require_consensus_mint or tx.consensus_ticket is not None:
                return self._verify_consensus_ticket_for_tx(
                    tx,
                    crypto_service,
                    expected_core_node_ids=expected_core_node_ids,
                    min_total_nodes=min_total_nodes,
                    min_evaluators=min_evaluators,
                    settlement_proof=settlement_proof,
                    expected_proof_public_key=expected_proof_public_key,
                    ticket_public_key_resolver=ticket_public_key_resolver,
                )
            return True, None, "ok"

        payer_balance = self.get_balance(tx.payer_id)
        if payer_balance < tx.amount:
            return False, None, "insufficient_funds"

        if require_signature or tx.signature:
            expected_pk = self._resolve_public_key(tx.payer_id)
            ok, reason = tx.verify_signature(crypto_service, expected_public_key=expected_pk)
            if not ok:
                return False, None, reason

        return True, None, "ok"

    def _apply_verified_transaction_locked(self, tx: Transaction) -> None:
        if not _is_mint_tx(tx):
            self.balances[tx.payer_id] = self.balances.get(tx.payer_id, 0.0) - float(tx.amount)
        self.balances[tx.payee_id] = self.balances.get(tx.payee_id, 0.0) + float(tx.amount)
        self.transactions.append(tx)
        logger.info(
            f"Transaction recorded: {tx.transaction_id} [{tx.category}] "
            f"from {tx.payer_id[:8]} to {tx.payee_id[:8]} amount {tx.amount}"
        )
        self.save_state()

    def verify_transaction(self, tx: Transaction) -> bool:
        with self._lock:
            ok, _, reason = self._verify_transaction_internal(
                tx,
                crypto_service=self.crypto_service,
                require_signature=self.require_signatures,
                require_consensus_mint=self.require_consensus_mint,
            )
            if not ok:
                logger.warning(f"Transaction rejected ({tx.transaction_id}): {reason}")
            return ok

    def record_transaction(self, tx: Transaction) -> bool:
        event_data: dict[str, Any] | None = None
        with self._lock:
            ok, _, reason = self._verify_transaction_internal(
                tx,
                crypto_service=self.crypto_service,
                require_signature=self.require_signatures,
                require_consensus_mint=self.require_consensus_mint,
            )
            if not ok:
                logger.warning(f"Transaction blocked ({tx.transaction_id}): {reason}")
                return False

            self._apply_verified_transaction_locked(tx)
            event_data = tx.to_dict()

        if event_data is not None:
            self._emit_event("transaction.completed", event_data)
        return True

    def create_transaction(
        self,
        payer_id: str,
        payee_id: str,
        amount: float,
        details: str,
        category: str = "TRANSFER",
        context_id: str | None = None,
        payer_public_key: str = "",
        consensus_ticket: dict[str, Any] | ConsensusTicket | None = None,
        sign: bool = False,
    ) -> Transaction | None:
        ticket_dict: dict[str, Any] | None = None
        if isinstance(consensus_ticket, ConsensusTicket):
            ticket_dict = consensus_ticket.to_dict()
        elif isinstance(consensus_ticket, dict):
            ticket_dict = dict(consensus_ticket)

        tx = Transaction(
            transaction_id=str(uuid.uuid4()),
            payer_id=payer_id,
            payee_id=payee_id,
            amount=amount,
            details=details,
            category=category,
            context_id=context_id,
            payer_public_key=payer_public_key,
            consensus_ticket=ticket_dict,
        )
        if sign and self.crypto_service is not None and not _is_mint_tx(tx):
            tx.sign(self.crypto_service, payer_public_key=payer_public_key)
        if self.record_transaction(tx):
            return tx
        return None

    def issue_settlement(
        self,
        tx: Transaction,
        group_id: str,
        core_node_id: str,
        core_public_key: str,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        min_total_nodes: int | None = None,
        min_evaluators: int | None = None,
    ) -> tuple[bool, SettlementProof | None, str]:
        """Strictly verify and record a transaction, returning a signed SettlementProof."""
        if not group_id or not isinstance(group_id, str):
            return False, None, "missing_group_id"
        if not core_node_id or not isinstance(core_node_id, str):
            return False, None, "missing_core_node_id"
        if not _is_pem_public_key(core_public_key):
            return False, None, "invalid_core_public_key"
        if crypto_service is None or not hasattr(crypto_service, "sign_message") or not hasattr(crypto_service, "verify_signature"):
            return False, None, "crypto_service_unavailable"

        core_ids = self._resolve_core_node_ids(group_id, expected_core_node_ids)
        if core_ids is not None and core_node_id not in core_ids:
            return False, None, "unauthorized_core_node"

        event_data: dict[str, Any] | None = None
        proof: SettlementProof | None = None
        with self._lock:
            ok, ticket, reason = self._verify_transaction_internal(
                tx,
                crypto_service=crypto_service,
                expected_core_node_ids=core_ids,
                min_total_nodes=min_total_nodes,
                min_evaluators=min_evaluators,
                require_signature=True,
                require_consensus_mint=True,
            )
            if not ok:
                logger.warning(f"[Economy] issue_settlement rejected {tx.transaction_id}: {reason}")
                return False, None, reason

            if ticket is not None and ticket.group_id != group_id:
                return False, None, "ticket_group_mismatch"

            proof = SettlementProof(
                settlement_id=str(uuid.uuid4()),
                transaction_id=tx.transaction_id,
                group_id=group_id,
                core_node_id=core_node_id,
                core_public_key=core_public_key,
                status="SETTLED",
                reason="ok",
                timestamp=_now_iso_utc(),
            )
            proof.sign(crypto_service)
            tx.settlement_proof = proof.to_dict()
            self._apply_verified_transaction_locked(tx)
            event_data = tx.to_dict()

        if event_data is not None:
            self._emit_event("transaction.completed", event_data)
        return True, proof, "ok"

    def apply_settlement(
        self,
        tx_data: dict[str, Any] | Transaction,
        proof_data: dict[str, Any] | SettlementProof,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
        min_total_nodes: int | None = None,
        min_evaluators: int | None = None,
        ticket_public_key_resolver: Callable[[str], str | None] | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed ingestion of a peer TX_SETTLEMENT (proof + tx)."""
        try:
            tx = tx_data if isinstance(tx_data, Transaction) else Transaction.from_dict(tx_data)
        except Exception as exc:
            logger.warning(f"[Economy] Malformed transaction in settlement: {exc}")
            return False, "malformed_transaction"

        try:
            proof = (
                proof_data
                if isinstance(proof_data, SettlementProof)
                else SettlementProof.from_dict(proof_data)
            )
        except Exception as exc:
            logger.warning(f"[Economy] Malformed settlement proof: {exc}")
            return False, "malformed_settlement_proof"

        if proof.status != "SETTLED":
            return False, f"settlement_rejected:{proof.reason or proof.status}"

        if proof.transaction_id != tx.transaction_id:
            return False, "settlement_tx_id_mismatch"

        core_ids = self._resolve_core_node_ids(proof.group_id, expected_core_node_ids)
        proof_ok, proof_reason = proof.verify(
            crypto_service,
            expected_core_node_ids=core_ids,
            expected_public_key=expected_public_key,
        )
        if not proof_ok:
            logger.warning(f"[Economy] SettlementProof verification failed: {proof_reason}")
            return False, proof_reason

        event_data: dict[str, Any] | None = None
        with self._lock:
            tx_ok, ticket, tx_reason = self._verify_transaction_internal(
                tx,
                crypto_service=crypto_service,
                expected_core_node_ids=core_ids,
                min_total_nodes=min_total_nodes,
                min_evaluators=min_evaluators,
                require_signature=True,
                require_consensus_mint=True,
                settlement_proof=proof,
                expected_proof_public_key=expected_public_key,
                ticket_public_key_resolver=ticket_public_key_resolver,
            )
            if not tx_ok:
                logger.warning(
                    f"[Economy] Settlement transaction verification failed ({tx.transaction_id}): {tx_reason}"
                )
                return False, tx_reason

            if ticket is not None and ticket.group_id != proof.group_id:
                return False, "ticket_group_mismatch"

            tx_copy = Transaction.from_dict(tx.to_dict())
            tx_copy.settlement_proof = proof.to_dict()
            self._apply_verified_transaction_locked(tx_copy)
            event_data = tx_copy.to_dict()

        if event_data is not None:
            self._emit_event("transaction.completed", event_data)
        return True, "ok"

    def ingest_mint_transaction(
        self,
        tx_data: dict[str, Any] | Transaction,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        min_total_nodes: int | None = None,
        min_evaluators: int | None = None,
    ) -> tuple[bool, str]:
        """Strictly verify and ingest a mint transaction backed by a valid ConsensusTicket."""
        try:
            tx = tx_data if isinstance(tx_data, Transaction) else Transaction.from_dict(tx_data)
        except Exception as exc:
            logger.warning(f"[Economy] Malformed mint transaction: {exc}")
            return False, "malformed_transaction"

        if not _is_mint_tx(tx):
            return False, "not_a_mint_transaction"

        event_data: dict[str, Any] | None = None
        with self._lock:
            ok, _, reason = self._verify_transaction_internal(
                tx,
                crypto_service=crypto_service,
                expected_core_node_ids=expected_core_node_ids,
                min_total_nodes=min_total_nodes,
                min_evaluators=min_evaluators,
                require_signature=True,
                require_consensus_mint=True,
            )
            if not ok:
                logger.warning(f"[Economy] Mint transaction rejected ({tx.transaction_id}): {reason}")
                return False, reason

            tx_copy = Transaction.from_dict(tx.to_dict())
            self._apply_verified_transaction_locked(tx_copy)
            event_data = tx_copy.to_dict()

        if event_data is not None:
            self._emit_event("transaction.completed", event_data)
        return True, "ok"

    def mint_locked_reward(
        self,
        tx_data: dict[str, Any] | Transaction,
        lock_duration_seconds: float,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        now: float | None = None,
        lock_id: str | None = None,
    ) -> tuple[bool, RewardVestingLock | None, str]:
        """Mint a consensus-backed reward into a vesting lock without crediting available balance."""
        if not _is_valid_amount(lock_duration_seconds):
            return False, None, "invalid_lock_duration"
        if now is not None and (
            isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now)
        ):
            return False, None, "invalid_timestamp"
        ts = float(time.time() if now is None else now)

        try:
            tx = tx_data if isinstance(tx_data, Transaction) else Transaction.from_dict(tx_data)
        except Exception as exc:
            logger.warning(f"[Economy] Malformed locked reward transaction: {exc}")
            return False, None, "malformed_transaction"

        if not _is_mint_tx(tx):
            return False, None, "not_a_mint_transaction"

        if lock_id is None:
            resolved_lock_id = str(uuid.uuid4())
        elif isinstance(lock_id, str) and lock_id.strip():
            resolved_lock_id = lock_id.strip()
        else:
            return False, None, "invalid_lock_id"

        with self._lock:
            if resolved_lock_id in self.vesting_locks:
                return False, None, "duplicate_lock_id"
            ok, _, reason = self._verify_transaction_internal(
                tx,
                crypto_service=crypto_service,
                expected_core_node_ids=expected_core_node_ids,
                require_signature=True,
                require_consensus_mint=True,
            )
            if not ok:
                logger.warning(f"[Economy] Locked reward rejected ({tx.transaction_id}): {reason}")
                return False, None, reason

            tx_copy = Transaction.from_dict(tx.to_dict())
            lock = RewardVestingLock(
                lock_id=resolved_lock_id,
                transaction_id=tx_copy.transaction_id,
                payee_id=tx_copy.payee_id,
                amount=float(tx_copy.amount),
                unlock_at=ts + float(lock_duration_seconds),
                created_at=ts,
                status="locked",
                reason="",
            )
            self.transactions.append(tx_copy)
            self.vesting_locks[lock.lock_id] = lock
            self.save_state()
            return True, lock, "ok"

    def release_matured_locks(self, now: float | None = None) -> list[RewardVestingLock]:
        """Release all active vesting locks with unlock_at <= now into available balance."""
        if now is not None and (
            isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now)
        ):
            raise ValueError("now must be a finite number")
        ts = float(time.time() if now is None else now)

        released: list[RewardVestingLock] = []
        with self._lock:
            for lock in self.vesting_locks.values():
                if lock.status == "locked" and lock.unlock_at <= ts:
                    lock.status = "released"
                    self.balances[lock.payee_id] = self.balances.get(lock.payee_id, 0.0) + float(
                        lock.amount
                    )
                    released.append(lock)
            if released:
                self.save_state()
        return released

    def execute_clawback(
        self,
        directive_data: dict[str, Any] | ClawbackDirective,
        crypto_service: Any,
        expected_core_node_ids: Iterable[str] | None = None,
        expected_public_key: str | None = None,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Execute a signed Core-Node clawback directive against an active locked reward."""
        try:
            directive = (
                directive_data
                if isinstance(directive_data, ClawbackDirective)
                else ClawbackDirective.from_dict(directive_data)
            )
        except Exception as exc:
            logger.warning(f"[Economy] Malformed clawback directive: {exc}")
            return False, "malformed_clawback_directive"

        core_ids = self._resolve_core_node_ids(directive.group_id, expected_core_node_ids)
        resolved_pk = (
            expected_public_key
            if expected_public_key is not None
            else self._resolve_public_key(directive.issuer_id)
        )
        ok, reason = directive.verify(
            crypto_service,
            expected_core_node_ids=core_ids,
            expected_public_key=resolved_pk,
        )
        if not ok:
            logger.warning(f"[Economy] ClawbackDirective verification failed: {reason}")
            return False, reason

        with self._lock:
            lock = self.vesting_locks.get(directive.lock_id)
            if lock is None:
                return False, "lock_not_found"
            if lock.payee_id != directive.payee_id:
                return False, "payee_mismatch"
            if lock.status == "released":
                return False, "lock_already_released"
            if lock.status == "clawed_back":
                return False, "lock_already_clawed_back"
            if lock.status != "locked":
                return False, f"invalid_lock_status:{lock.status}"

            lock.status = "clawed_back"
            lock.reason = directive.reason
            self.save_state()
            return True, "ok"

    def save_state(self):
        if not self.storage_path:
            return

        with self._lock:
            try:
                parent = os.path.dirname(self.storage_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                data = {
                    "balances": self.balances,
                    "transactions": [tx.to_dict() for tx in self.transactions],
                    "vesting_locks": {
                        lock_id: lock.to_dict()
                        for lock_id, lock in self.vesting_locks.items()
                    },
                }
                with open(self.storage_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.error(f"Failed to save ledger: {e}")

    def load_state(self):
        if not self.storage_path or not os.path.exists(self.storage_path):
            return

        with self._lock:
            try:
                with open(self.storage_path, encoding="utf-8") as f:
                    data = json.load(f)
                    self.balances = data.get("balances", {})
                    loaded_txs: list[Transaction] = []
                    for raw_tx in data.get("transactions", []):
                        try:
                            loaded_txs.append(Transaction.from_dict(raw_tx))
                        except Exception as tx_exc:
                            logger.warning(f"Skipping corrupted ledger transaction: {tx_exc}")
                    self.transactions = loaded_txs
                    loaded_locks: dict[str, RewardVestingLock] = {}
                    raw_locks = data.get("vesting_locks", {})
                    if isinstance(raw_locks, dict):
                        for raw_id, raw_lock in raw_locks.items():
                            try:
                                lock = RewardVestingLock.from_dict(raw_lock)
                                loaded_locks[lock.lock_id or raw_id] = lock
                            except Exception as lock_exc:
                                logger.warning(
                                    f"Skipping corrupted vesting lock {raw_id}: {lock_exc}"
                                )
                    self.vesting_locks = loaded_locks
                    logger.info(
                        f"Ledger loaded: {len(self.balances)} balances, "
                        f"{len(self.transactions)} transactions, "
                        f"{len(self.vesting_locks)} vesting locks."
                    )
            except Exception as e:
                logger.error(f"Failed to load ledger: {e}")
