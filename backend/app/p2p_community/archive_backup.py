"""
Tree Blockchain Rejection, Remediation, Cross-Group Backup & Core Handover (Milestone M6, Bit Politeia v1.1 §9, Fig. 7).

Provides:
- `RejectionDirective`, `RemediationRecord`, `RejectionRegistry`: parent-to-child
  rejection directives and child remediation records with fail-closed signatures.
- `select_backup_groups`: deterministic SHA-256 hash-ranking selection excluding
  the source group and lineage/excluded groups.
- `BackupReceipt`, `ArchiveHandoverBundle`, `CrossGroupBackupManager`: integrity-
  checked cross-group archive backups, signed receipts, and core handover bundles.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from app.p2p_community.blockchain import (
    GroupSummaryBlock,
    _can_sign_message,
    _can_verify_signature,
    _canonical_json,
    _is_finite_number,
    _is_valid_pem,
)

logger = logging.getLogger(__name__)

VALID_REMEDIATION_TYPES = ("reelect_core", "reevaluate_research", "revert_transaction")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(_nonempty_str(item) for item in value)


def _check_authority_and_key(
    actor_id: str,
    public_key: str,
    expected_ids: set[str] | list[str] | None,
    expected_public_key: str | None,
) -> tuple[bool, str]:
    if expected_ids is not None:
        allowed = {str(cid) for cid in expected_ids}
        if actor_id not in allowed:
            return False, "unauthorized_signer"
    if not _is_valid_pem(public_key):
        return False, "invalid_public_key"
    if expected_public_key is not None:
        if not _is_valid_pem(expected_public_key):
            return False, "invalid_expected_public_key"
        if public_key.strip() != expected_public_key.strip():
            return False, "public_key_mismatch"
    return True, "ok"


def _verify_sig(
    crypto_service: Any,
    content: str,
    signature: str,
    public_key: str,
) -> tuple[bool, str]:
    if not _nonempty_str(signature):
        return False, "missing_signature"
    if not _can_verify_signature(crypto_service):
        return False, "crypto_service_unavailable"
    try:
        if crypto_service.verify_signature(content, signature, public_key) is not True:
            return False, "invalid_signature"
    except Exception as exc:
        logger.warning("[Security] Signature verification error: %s", exc)
        return False, "invalid_signature"
    return True, "ok"


@dataclass
class RejectionDirective:
    directive_id: str
    target_group_id: str
    summary_hash: str
    parent_group_id: str
    remediation_type: str
    reason: str
    issuer_id: str
    issuer_public_key: str
    timestamp: float
    signature: str = ""

    def get_signable_content(self) -> str:
        return _canonical_json(
            {
                "directive_id": self.directive_id,
                "target_group_id": self.target_group_id,
                "summary_hash": self.summary_hash,
                "parent_group_id": self.parent_group_id,
                "remediation_type": self.remediation_type,
                "reason": self.reason,
                "issuer_id": self.issuer_id,
                "issuer_public_key": self.issuer_public_key,
                "timestamp": self.timestamp,
            }
        )

    def sign(self, crypto_service: Any) -> str:
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        for field_name in (
            "directive_id",
            "target_group_id",
            "summary_hash",
            "parent_group_id",
            "reason",
            "issuer_id",
        ):
            if not _nonempty_str(getattr(self, field_name)):
                raise ValueError(f"{field_name} must be a non-empty string")
        if self.target_group_id == self.parent_group_id:
            raise ValueError("parent_group_id must differ from target_group_id")
        if self.remediation_type not in VALID_REMEDIATION_TYPES:
            raise ValueError(f"invalid remediation_type: {self.remediation_type}")
        if not _is_finite_number(self.timestamp):
            raise ValueError("timestamp must be a finite number")
        if not _is_valid_pem(self.issuer_public_key):
            raise ValueError("issuer_public_key must be a valid PEM public key")
        self.signature = crypto_service.sign_message(self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_parent_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        for field_name in (
            "directive_id",
            "target_group_id",
            "summary_hash",
            "parent_group_id",
            "reason",
            "issuer_id",
        ):
            if not _nonempty_str(getattr(self, field_name)):
                return False, f"missing_{field_name}"
        if self.target_group_id == self.parent_group_id:
            return False, "self_parent_rejection"
        if self.remediation_type not in VALID_REMEDIATION_TYPES:
            return False, "invalid_remediation_type"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"
        ok, reason = _check_authority_and_key(
            self.issuer_id,
            self.issuer_public_key,
            expected_parent_core_ids,
            expected_public_key,
        )
        if not ok:
            return False, reason
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.issuer_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RejectionDirective:
        if not isinstance(data, dict):
            raise ValueError("RejectionDirective data must be a dictionary")
        return cls(
            directive_id=data["directive_id"],
            target_group_id=data["target_group_id"],
            summary_hash=data["summary_hash"],
            parent_group_id=data["parent_group_id"],
            remediation_type=data["remediation_type"],
            reason=data["reason"],
            issuer_id=data["issuer_id"],
            issuer_public_key=data["issuer_public_key"],
            timestamp=data["timestamp"],
            signature=data.get("signature", "") or "",
        )


@dataclass
class RemediationRecord:
    record_id: str
    directive_id: str
    group_id: str
    remediation_type: str
    action_summary: str
    new_summary_hash: str
    actor_id: str
    actor_public_key: str
    timestamp: float
    signature: str = ""

    def get_signable_content(self) -> str:
        return _canonical_json(
            {
                "record_id": self.record_id,
                "directive_id": self.directive_id,
                "group_id": self.group_id,
                "remediation_type": self.remediation_type,
                "action_summary": self.action_summary,
                "new_summary_hash": self.new_summary_hash,
                "actor_id": self.actor_id,
                "actor_public_key": self.actor_public_key,
                "timestamp": self.timestamp,
            }
        )

    def sign(self, crypto_service: Any) -> str:
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        for field_name in (
            "record_id",
            "directive_id",
            "group_id",
            "action_summary",
            "new_summary_hash",
            "actor_id",
        ):
            if not _nonempty_str(getattr(self, field_name)):
                raise ValueError(f"{field_name} must be a non-empty string")
        if self.remediation_type not in VALID_REMEDIATION_TYPES:
            raise ValueError(f"invalid remediation_type: {self.remediation_type}")
        if not _is_finite_number(self.timestamp):
            raise ValueError("timestamp must be a finite number")
        if not _is_valid_pem(self.actor_public_key):
            raise ValueError("actor_public_key must be a valid PEM public key")
        self.signature = crypto_service.sign_message(self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_group_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        for field_name in (
            "record_id",
            "directive_id",
            "group_id",
            "action_summary",
            "new_summary_hash",
            "actor_id",
        ):
            if not _nonempty_str(getattr(self, field_name)):
                return False, f"missing_{field_name}"
        if self.remediation_type not in VALID_REMEDIATION_TYPES:
            return False, "invalid_remediation_type"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"
        ok, reason = _check_authority_and_key(
            self.actor_id,
            self.actor_public_key,
            expected_group_core_ids,
            expected_public_key,
        )
        if not ok:
            return False, reason
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.actor_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RemediationRecord:
        if not isinstance(data, dict):
            raise ValueError("RemediationRecord data must be a dictionary")
        return cls(
            record_id=data["record_id"],
            directive_id=data["directive_id"],
            group_id=data["group_id"],
            remediation_type=data["remediation_type"],
            action_summary=data["action_summary"],
            new_summary_hash=data["new_summary_hash"],
            actor_id=data["actor_id"],
            actor_public_key=data["actor_public_key"],
            timestamp=data["timestamp"],
            signature=data.get("signature", "") or "",
        )


class RejectionRegistry:
    """Thread-safe registry for signed rejection directives and remediation records."""

    def __init__(self, archive_manager: Any = None):
        self.archive_manager = archive_manager
        self.directives: dict[str, RejectionDirective] = {}
        self.remediations: dict[str, RemediationRecord] = {}
        self._lock = threading.RLock()

    def _set_summary_status(self, group_id: str, summary_hash: str, status: str) -> None:
        if self.archive_manager is None:
            return
        fn = getattr(self.archive_manager, "set_summary_status", None)
        if callable(fn):
            fn(group_id, summary_hash, status)

    def record_rejection(
        self,
        directive_data: RejectionDirective | dict[str, Any],
        crypto_service: Any,
        expected_parent_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        if isinstance(directive_data, dict):
            try:
                directive = RejectionDirective.from_dict(directive_data)
            except Exception as exc:
                return False, f"invalid_directive_format: {exc}"
        elif isinstance(directive_data, RejectionDirective):
            directive = RejectionDirective.from_dict(directive_data.to_dict())
        else:
            return False, "invalid_directive_type"

        ok, reason = directive.verify(
            crypto_service,
            expected_parent_core_ids=expected_parent_core_ids,
            expected_public_key=expected_public_key,
        )
        if not ok:
            return False, reason

        with self._lock:
            if directive.directive_id in self.directives:
                return False, "duplicate_directive"
            self.directives[directive.directive_id] = directive

        self._set_summary_status(directive.target_group_id, directive.summary_hash, "rejected")
        return True, "ok"

    def record_remediation(
        self,
        record_data: RemediationRecord | dict[str, Any],
        crypto_service: Any,
        expected_group_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        if isinstance(record_data, dict):
            try:
                record = RemediationRecord.from_dict(record_data)
            except Exception as exc:
                return False, f"invalid_remediation_format: {exc}"
        elif isinstance(record_data, RemediationRecord):
            record = RemediationRecord.from_dict(record_data.to_dict())
        else:
            return False, "invalid_remediation_type"

        ok, reason = record.verify(
            crypto_service,
            expected_group_core_ids=expected_group_core_ids,
            expected_public_key=expected_public_key,
        )
        if not ok:
            return False, reason

        with self._lock:
            directive = self.directives.get(record.directive_id)
            if directive is None:
                return False, "unknown_directive"
            if record.group_id != directive.target_group_id:
                return False, "group_id_mismatch"
            if record.remediation_type != directive.remediation_type:
                return False, "remediation_type_mismatch"
            if record.record_id in self.remediations:
                return False, "duplicate_remediation"
            self.remediations[record.record_id] = record

        self._set_summary_status(directive.target_group_id, directive.summary_hash, "remediated")
        return True, "ok"


def select_backup_groups(
    seed_hash: str,
    source_group_id: str,
    candidate_group_ids: list[str],
    exclude_group_ids: set[str] | None = None,
    k: int = 2,
) -> list[str]:
    """Deterministically select up to k non-excluded backup groups using SHA-256 ranking."""
    if not _nonempty_str(seed_hash) or not _nonempty_str(source_group_id) or k <= 0:
        return []
    excluded = {source_group_id}
    if exclude_group_ids:
        excluded.update(exclude_group_ids)
    eligible = {gid for gid in candidate_group_ids if _nonempty_str(gid) and gid not in excluded}
    ranked = sorted(
        eligible,
        key=lambda gid: (_sha256(f"{seed_hash}:{source_group_id}:{gid}"), gid),
    )
    return ranked[:k]


@dataclass
class BackupReceipt:
    receipt_id: str
    source_group_id: str
    backup_group_id: str
    summary_hash: str
    archive_digest: str
    verifier_id: str
    verifier_public_key: str
    timestamp: float
    signature: str = ""

    def get_signable_content(self) -> str:
        return _canonical_json(
            {
                "receipt_id": self.receipt_id,
                "source_group_id": self.source_group_id,
                "backup_group_id": self.backup_group_id,
                "summary_hash": self.summary_hash,
                "archive_digest": self.archive_digest,
                "verifier_id": self.verifier_id,
                "verifier_public_key": self.verifier_public_key,
                "timestamp": self.timestamp,
            }
        )

    def sign(self, crypto_service: Any) -> str:
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        for field_name in (
            "receipt_id",
            "source_group_id",
            "backup_group_id",
            "summary_hash",
            "archive_digest",
            "verifier_id",
        ):
            if not _nonempty_str(getattr(self, field_name)):
                raise ValueError(f"{field_name} must be a non-empty string")
        if self.source_group_id == self.backup_group_id:
            raise ValueError("backup_group_id must differ from source_group_id")
        if not _is_finite_number(self.timestamp):
            raise ValueError("timestamp must be a finite number")
        if not _is_valid_pem(self.verifier_public_key):
            raise ValueError("verifier_public_key must be a valid PEM public key")
        self.signature = crypto_service.sign_message(self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_verifier_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        for field_name in (
            "receipt_id",
            "source_group_id",
            "backup_group_id",
            "summary_hash",
            "archive_digest",
            "verifier_id",
        ):
            if not _nonempty_str(getattr(self, field_name)):
                return False, f"missing_{field_name}"
        if self.source_group_id == self.backup_group_id:
            return False, "self_backup_not_allowed"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"
        ok, reason = _check_authority_and_key(
            self.verifier_id,
            self.verifier_public_key,
            expected_verifier_ids,
            expected_public_key,
        )
        if not ok:
            return False, reason
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.verifier_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackupReceipt:
        if not isinstance(data, dict):
            raise ValueError("BackupReceipt data must be a dictionary")
        return cls(
            receipt_id=data["receipt_id"],
            source_group_id=data["source_group_id"],
            backup_group_id=data["backup_group_id"],
            summary_hash=data["summary_hash"],
            archive_digest=data["archive_digest"],
            verifier_id=data["verifier_id"],
            verifier_public_key=data["verifier_public_key"],
            timestamp=data["timestamp"],
            signature=data.get("signature", "") or "",
        )


@dataclass
class ArchiveHandoverBundle:
    bundle_id: str
    group_id: str
    from_core_id: str
    to_core_id: str
    from_public_key: str
    summary_hashes: list[str]
    manifest_digest: str
    timestamp: float
    signature: str = ""

    @staticmethod
    def compute_manifest_digest(summary_hashes: list[str]) -> str:
        return _sha256(_canonical_json(sorted(summary_hashes)))

    def get_signable_content(self) -> str:
        return _canonical_json(
            {
                "bundle_id": self.bundle_id,
                "group_id": self.group_id,
                "from_core_id": self.from_core_id,
                "to_core_id": self.to_core_id,
                "from_public_key": self.from_public_key,
                "summary_hashes": sorted(self.summary_hashes),
                "manifest_digest": self.manifest_digest,
                "timestamp": self.timestamp,
            }
        )

    def sign(self, crypto_service: Any) -> str:
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        for field_name in ("bundle_id", "group_id", "from_core_id", "to_core_id"):
            if not _nonempty_str(getattr(self, field_name)):
                raise ValueError(f"{field_name} must be a non-empty string")
        if self.from_core_id == self.to_core_id:
            raise ValueError("to_core_id must differ from from_core_id")
        if not _is_str_list(self.summary_hashes):
            raise ValueError("summary_hashes must be a list of non-empty strings")
        if not _is_finite_number(self.timestamp):
            raise ValueError("timestamp must be a finite number")
        if not _is_valid_pem(self.from_public_key):
            raise ValueError("from_public_key must be a valid PEM public key")
        expected_digest = self.compute_manifest_digest(self.summary_hashes)
        if not self.manifest_digest:
            self.manifest_digest = expected_digest
        elif self.manifest_digest != expected_digest:
            raise ValueError("manifest_digest does not match summary_hashes")
        self.summary_hashes = sorted(self.summary_hashes)
        self.signature = crypto_service.sign_message(self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_from_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        for field_name in ("bundle_id", "group_id", "from_core_id", "to_core_id"):
            if not _nonempty_str(getattr(self, field_name)):
                return False, f"missing_{field_name}"
        if self.from_core_id == self.to_core_id:
            return False, "same_core_handover"
        if not _is_str_list(self.summary_hashes):
            return False, "invalid_summary_hashes"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"
        ok, reason = _check_authority_and_key(
            self.from_core_id,
            self.from_public_key,
            expected_from_core_ids,
            expected_public_key,
        )
        if not ok:
            return False, reason
        if self.manifest_digest != self.compute_manifest_digest(self.summary_hashes):
            return False, "manifest_digest_mismatch"
        return _verify_sig(
            crypto_service,
            self.get_signable_content(),
            self.signature,
            self.from_public_key,
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["summary_hashes"] = sorted(self.summary_hashes)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArchiveHandoverBundle:
        if not isinstance(data, dict):
            raise ValueError("ArchiveHandoverBundle data must be a dictionary")
        raw_hashes = data["summary_hashes"]
        if not isinstance(raw_hashes, list):
            raise ValueError("summary_hashes must be a list")
        return cls(
            bundle_id=data["bundle_id"],
            group_id=data["group_id"],
            from_core_id=data["from_core_id"],
            to_core_id=data["to_core_id"],
            from_public_key=data["from_public_key"],
            summary_hashes=list(raw_hashes),
            manifest_digest=data.get("manifest_digest", "") or "",
            timestamp=data["timestamp"],
            signature=data.get("signature", "") or "",
        )


class CrossGroupBackupManager:
    """Thread-safe manager for cross-group archive backups, receipts, and core handover verification."""

    def __init__(self):
        self.backups: dict[tuple[str, str], dict[str, Any]] = {}
        self.receipts: dict[str, BackupReceipt] = {}
        self._lock = threading.RLock()

    def ingest_backup_request(
        self,
        payload: dict[str, Any],
        crypto_service: Any,
        expected_source_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
        local_backup_group_id: str = "",
        verifier_id: str = "",
        verifier_public_key: str = "",
        verifier_crypto: Any = None,
    ) -> tuple[bool, BackupReceipt | None, str]:
        if not isinstance(payload, dict):
            return False, None, "invalid_payload_type"

        source_group_id = payload.get("source_group_id")
        summary_hash = payload.get("summary_hash")
        archive_digest = payload.get("archive_digest")
        if not _nonempty_str(source_group_id):
            return False, None, "missing_source_group_id"
        if not _nonempty_str(summary_hash):
            return False, None, "missing_summary_hash"
        if not _nonempty_str(archive_digest):
            return False, None, "missing_archive_digest"
        if "archive_data" not in payload or payload["archive_data"] is None:
            return False, None, "missing_archive_data"
        if _nonempty_str(local_backup_group_id) and local_backup_group_id == source_group_id:
            return False, None, "self_backup_not_allowed"

        try:
            computed_digest = _sha256(_canonical_json(payload["archive_data"]))
        except (TypeError, ValueError):
            return False, None, "invalid_archive_data"
        if computed_digest != archive_digest:
            return False, None, "archive_digest_mismatch"

        summary_data = payload.get("summary")
        if summary_data is not None:
            try:
                summary_obj = GroupSummaryBlock.from_dict(summary_data)
            except Exception as exc:
                return False, None, f"invalid_summary_format: {exc}"
            if summary_obj.group_id != source_group_id:
                return False, None, "summary_group_id_mismatch"
            if summary_obj.hash != summary_hash:
                return False, None, "summary_hash_mismatch"
            ok, reason = summary_obj.verify(
                crypto_service,
                expected_core_node_ids=expected_source_core_ids,
                expected_public_key=expected_public_key,
            )
            if not ok:
                return False, None, reason

        receipt: BackupReceipt | None = None
        if (
            _nonempty_str(local_backup_group_id)
            and _nonempty_str(verifier_id)
            and _is_valid_pem(verifier_public_key)
            and _can_sign_message(verifier_crypto)
        ):
            receipt = BackupReceipt(
                receipt_id=_sha256(
                    f"{source_group_id}:{local_backup_group_id}:{summary_hash}:{archive_digest}"
                )[:32],
                source_group_id=source_group_id,
                backup_group_id=local_backup_group_id,
                summary_hash=summary_hash,
                archive_digest=archive_digest,
                verifier_id=verifier_id,
                verifier_public_key=verifier_public_key,
                timestamp=time.time(),
            )
            receipt.sign(verifier_crypto)

        detached = copy.deepcopy(payload)
        with self._lock:
            self.backups[(source_group_id, summary_hash)] = detached
            if receipt is not None:
                self.receipts[receipt.receipt_id] = receipt

        return True, receipt, "ok"

    def verify_handover_bundle(
        self,
        bundle_data: ArchiveHandoverBundle | dict[str, Any],
        crypto_service: Any,
        expected_from_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        if isinstance(bundle_data, dict):
            try:
                bundle = ArchiveHandoverBundle.from_dict(bundle_data)
            except Exception as exc:
                return False, f"invalid_bundle_format: {exc}"
        elif isinstance(bundle_data, ArchiveHandoverBundle):
            bundle = ArchiveHandoverBundle.from_dict(bundle_data.to_dict())
        else:
            return False, "invalid_bundle_type"

        return bundle.verify(
            crypto_service,
            expected_from_core_ids=expected_from_core_ids,
            expected_public_key=expected_public_key,
        )
