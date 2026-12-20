"""
Random Third-Party Witness Archiving Module (Milestone M8, Bit Politeia v1.1 §5).

Provides:
- `select_witness_nodes`: Deterministic SHA-256 hash-ranking witness selector
  excluding message parties (sender and recipient).
- `WitnessAttestation`: Signed attestation from a third-party witness node
  committing to a message's canonical hash with fail-closed verification.
- `WitnessArchiveManager`: Thread-safe archive registry tracking interaction
  records, validated third-party attestations, and witness quorum status.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.p2p_community.blockchain import (
    _can_sign_message,
    _can_verify_signature,
    _canonical_json,
    _is_finite_number,
    _is_valid_pem,
)
from app.p2p_community.message_protocol import ArchiveRecord, SignedMessage

UTC = timezone.utc

logger = logging.getLogger(__name__)


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _compute_canonical_message_hash(message: SignedMessage) -> str:
    """Compute canonical SHA-256 hash over SignedMessage.to_dict()."""
    return hashlib.sha256(_canonical_json(message.to_dict()).encode("utf-8")).hexdigest()


def select_witness_nodes(
    message_hash: str,
    sender_id: str,
    recipient_id: str,
    candidate_node_ids: list[str],
    w: int = 2,
) -> list[str]:
    """
    Deterministically select up to `w` third-party witness node IDs via SHA-256 ranking.

    Excludes `sender_id` and `recipient_id` and deduplicates candidate IDs.
    Returns `[]` if `w <= 0` or no eligible candidates remain.
    """
    if isinstance(w, bool) or not isinstance(w, int) or w <= 0:
        return []
    if not _non_empty_str(message_hash):
        return []

    excluded = {sender_id, recipient_id}
    eligible = {
        nid
        for nid in candidate_node_ids
        if _non_empty_str(nid) and nid not in excluded
    }
    if not eligible:
        return []

    ranked = sorted(
        eligible,
        key=lambda nid: (
            hashlib.sha256(f"{message_hash}:{nid}".encode("utf-8")).hexdigest(),
            nid,
        ),
    )
    return ranked[:w]


@dataclass
class WitnessAttestation:
    """Signed third-party witness attestation over an archived interaction message hash."""

    attestation_id: str
    message_id: str
    message_hash: str
    witness_id: str
    witness_public_key: str
    timestamp: float
    signature: str = ""

    def get_signable_content(self) -> str:
        """Return canonical JSON payload signed by the witness node."""
        return _canonical_json(
            {
                "attestation_id": self.attestation_id,
                "message_id": self.message_id,
                "message_hash": self.message_hash,
                "witness_id": self.witness_id,
                "witness_public_key": self.witness_public_key,
                "timestamp": self.timestamp,
            }
        )

    def sign(self, crypto_service: Any) -> str:
        """Sign this attestation with the witness node's crypto_service."""
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        if not _non_empty_str(self.attestation_id):
            raise ValueError("attestation_id must be a non-empty string")
        if not _non_empty_str(self.message_id):
            raise ValueError("message_id must be a non-empty string")
        if not _non_empty_str(self.message_hash):
            raise ValueError("message_hash must be a non-empty string")
        if not _non_empty_str(self.witness_id):
            raise ValueError("witness_id must be a non-empty string")
        if not _is_finite_number(self.timestamp):
            raise ValueError("timestamp must be a finite number")

        if not self.witness_public_key and callable(
            getattr(crypto_service, "get_public_key_string", None)
        ):
            self.witness_public_key = crypto_service.get_public_key_string()

        if not _is_valid_pem(self.witness_public_key):
            raise ValueError("witness_public_key must be a valid PEM public key")

        self.signature = crypto_service.sign_message(self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of attestation fields, PEM key, and signature."""
        if not _non_empty_str(self.attestation_id):
            return False, "missing_attestation_id"
        if not _non_empty_str(self.message_id):
            return False, "missing_message_id"
        if not _non_empty_str(self.message_hash):
            return False, "missing_message_hash"
        if not _non_empty_str(self.witness_id):
            return False, "missing_witness_id"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"
        if not _is_valid_pem(self.witness_public_key):
            return False, "invalid_witness_public_key"

        if expected_public_key is not None:
            if not _is_valid_pem(expected_public_key):
                return False, "invalid_expected_public_key"
            if self.witness_public_key.strip() != expected_public_key.strip():
                return False, "witness_public_key_mismatch"

        if not _non_empty_str(self.signature):
            return False, "missing_signature"
        if not _can_verify_signature(crypto_service):
            return False, "crypto_service_unavailable"

        try:
            ok = crypto_service.verify_signature(
                self.get_signable_content(),
                self.signature,
                self.witness_public_key,
            )
            if ok is not True:
                return False, "invalid_signature"
        except Exception as e:
            logger.warning(
                "[Security] WitnessAttestation %s verification error: %s",
                self.attestation_id,
                e,
            )
            return False, "invalid_signature"

        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        """Serialize attestation to a plain dictionary."""
        return {
            "attestation_id": self.attestation_id,
            "message_id": self.message_id,
            "message_hash": self.message_hash,
            "witness_id": self.witness_id,
            "witness_public_key": self.witness_public_key,
            "timestamp": self.timestamp,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WitnessAttestation:
        """Deserialize WitnessAttestation from a dictionary."""
        if not isinstance(data, dict):
            raise ValueError("WitnessAttestation data must be a dictionary")
        return cls(
            attestation_id=data["attestation_id"],
            message_id=data["message_id"],
            message_hash=data["message_hash"],
            witness_id=data["witness_id"],
            witness_public_key=data["witness_public_key"],
            timestamp=data["timestamp"],
            signature=data.get("signature", "") or "",
        )


class WitnessArchiveManager:
    """Thread-safe manager for distributed interaction archiving and witness quorum."""

    def __init__(self, required_witnesses: int = 2):
        if isinstance(required_witnesses, bool) or not isinstance(required_witnesses, int) or required_witnesses < 0:
            raise ValueError("required_witnesses must be a non-negative integer")
        self.required_witnesses = required_witnesses
        self._lock = threading.RLock()
        self.records: dict[str, ArchiveRecord] = {}
        self.attestations: dict[str, dict[str, WitnessAttestation]] = {}

    def register_message(
        self,
        message: SignedMessage | dict[str, Any],
        message_hash: str | None = None,
    ) -> tuple[bool, str]:
        """Register a signed message for third-party witness archiving."""
        if isinstance(message, dict):
            try:
                msg_obj = SignedMessage.from_dict(message)
            except Exception as e:
                return False, f"invalid_message_format: {e}"
        elif isinstance(message, SignedMessage):
            try:
                msg_obj = SignedMessage.from_dict(message.to_dict())
            except Exception as e:
                return False, f"invalid_message_format: {e}"
        else:
            return False, "invalid_message_type"

        if not _non_empty_str(msg_obj.message_id):
            return False, "missing_message_id"
        if not _non_empty_str(msg_obj.sender_id):
            return False, "missing_sender_id"
        if not _non_empty_str(msg_obj.recipient_id):
            return False, "missing_recipient_id"

        effective_hash = (
            _compute_canonical_message_hash(msg_obj)
            if message_hash is None
            else message_hash
        )
        if not _non_empty_str(effective_hash):
            return False, "invalid_message_hash"

        with self._lock:
            existing = self.records.get(msg_obj.message_id)
            if existing is not None:
                if existing.hash_value != effective_hash:
                    return False, "message_hash_conflict"
                return False, "duplicate_message"

            archived_by = [msg_obj.sender_id]
            if msg_obj.recipient_id != msg_obj.sender_id:
                archived_by.append(msg_obj.recipient_id)

            self.records[msg_obj.message_id] = ArchiveRecord(
                record_id=f"arc_{msg_obj.message_id}",
                message=msg_obj,
                archived_by=archived_by,
                archive_timestamp=datetime.now(UTC),
                hash_value=effective_hash,
            )
            self.attestations[msg_obj.message_id] = {}
            return True, "ok"

    def add_attestation(
        self,
        att_data: dict[str, Any] | WitnessAttestation,
        crypto_service: Any,
        expected_public_key: str | None = None,
        allowed_witness_ids: set[str] | list[str] | None = None,
    ) -> tuple[bool, str]:
        """Validate and record a third-party witness attestation for a registered message."""
        if isinstance(att_data, dict):
            try:
                att = WitnessAttestation.from_dict(att_data)
            except Exception as e:
                return False, f"invalid_attestation_format: {e}"
        elif isinstance(att_data, WitnessAttestation):
            try:
                att = WitnessAttestation.from_dict(att_data.to_dict())
            except Exception as e:
                return False, f"invalid_attestation_format: {e}"
        else:
            return False, "invalid_attestation_type"

        if not _non_empty_str(att.message_id):
            return False, "missing_message_id"
        if not _non_empty_str(att.witness_id):
            return False, "missing_witness_id"

        with self._lock:
            record = self.records.get(att.message_id)
            if record is None:
                return False, "message_not_registered"

            parties = {record.message.sender_id, record.message.recipient_id}
            if att.witness_id in parties:
                return False, "party_cannot_witness"

            if att.message_hash != record.hash_value:
                return False, "message_hash_mismatch"

            if allowed_witness_ids is not None:
                allowed = {str(wid) for wid in allowed_witness_ids}
                if att.witness_id not in allowed:
                    return False, "unauthorized_witness"

            msg_atts = self.attestations.setdefault(att.message_id, {})
            if att.witness_id in msg_atts:
                return False, "duplicate_witness_attestation"

            ok, reason = att.verify(
                crypto_service,
                expected_public_key=expected_public_key,
            )
            if not ok:
                return False, reason

            msg_atts[att.witness_id] = att
            if att.witness_id not in record.archived_by:
                record.archived_by.append(att.witness_id)
            return True, "ok"

    def has_quorum(
        self,
        message_id: str,
        required_witnesses: int | None = None,
    ) -> bool:
        """Return True iff unique third-party witness attestations >= required."""
        req = self.required_witnesses if required_witnesses is None else required_witnesses
        if isinstance(req, bool) or not isinstance(req, int) or req < 0:
            return False

        with self._lock:
            record = self.records.get(message_id)
            if record is None:
                return False
            parties = {record.message.sender_id, record.message.recipient_id}
            msg_atts = self.attestations.get(message_id, {})
            count = sum(1 for wid in msg_atts if wid not in parties)
            return count >= req

    def get_archive_record(self, message_id: str) -> ArchiveRecord | None:
        """Return a defensive copy of the ArchiveRecord for message_id, or None."""
        with self._lock:
            record = self.records.get(message_id)
            if record is None:
                return None
            return ArchiveRecord(
                record_id=record.record_id,
                message=SignedMessage.from_dict(record.message.to_dict()),
                archived_by=list(record.archived_by),
                archive_timestamp=record.archive_timestamp,
                hash_value=record.hash_value,
            )
