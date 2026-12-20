"""
Blockchain Archiving & Tree Summary Module (Milestone M2, Bit Politeia v1.1 §9).

Provides:
- `Block`: Individual node archive block with deterministic canonical hashing
  and RSA/PEM cryptographic signing & fail-closed verification.
- `ArchiveChain`: Per-node hash-linked archive chain with optional persistence
  and strict signature verification modes.
- `GroupSummaryBlock`: Core-node signed group summary block committing to a
  sorted snapshot of member chain tips (`member_chain_tips` -> `summary_digest`).
- `GroupSummaryChain`: Per-group summary chain enforcing epoch monotonicity,
  `prev_summary_hash` continuity, idempotency/conflict checks, and core-node auth.
- `ArchiveManager`: Unified archive coordinator exposing both the local node
  `ArchiveChain` and per-group `GroupSummaryChain` instances.
"""

import copy
import hashlib
import json
import logging
import math
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .security_guard import canonical_json, is_valid_pem

UTC = timezone.utc

logger = logging.getLogger(__name__)

VALID_SUMMARY_STATUSES = ("pending_parent", "confirmed", "rejected", "remediated")

_canonical_json = canonical_json
_is_valid_pem = is_valid_pem


def _can_verify_signature(crypto_service: Any) -> bool:
    """Return True if crypto_service provides a callable verify_signature."""
    return crypto_service is not None and callable(getattr(crypto_service, "verify_signature", None))


def _can_sign_message(crypto_service: Any) -> bool:
    """Return True if crypto_service provides a callable sign_message."""
    return crypto_service is not None and callable(getattr(crypto_service, "sign_message", None))


def _normalize_tips(member_chain_tips: dict[str, str]) -> dict[str, str]:
    """Return a sorted copy of member_chain_tips mapping node_id -> block_hash."""
    return {str(k): str(v) for k, v in sorted(member_chain_tips.items())}


def _validate_tips(member_chain_tips: Any) -> bool:
    """Validate that member_chain_tips is a dict of non-empty str -> non-empty str."""
    if not isinstance(member_chain_tips, dict):
        return False
    for node_id, tip_hash in member_chain_tips.items():
        if not isinstance(node_id, str) or not node_id.strip():
            return False
        if not isinstance(tip_hash, str) or not tip_hash.strip():
            return False
    return True


def _is_finite_number(value: Any) -> bool:
    """Return True if value is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _validate_rewards(confirmed_rewards: Any) -> bool:
    """Validate confirmed_rewards is a list of dicts each with finite amount > 0."""
    if not isinstance(confirmed_rewards, list):
        return False
    for reward in confirmed_rewards:
        if not isinstance(reward, dict) or "amount" not in reward:
            return False
        amt = reward["amount"]
        if not _is_finite_number(amt) or amt <= 0:
            return False
    return True


@dataclass
class Block:
    index: int
    prev_hash: str
    timestamp: float
    data: dict[str, Any]  # Contains summary, hashes of activities
    signature: str = ""
    hash: str = ""
    signer_public_key: str = ""

    def calculate_hash(self) -> str:
        """Calculate deterministic SHA-256 hash over canonical block header & data."""
        block_string = _canonical_json(
            {
                "index": self.index,
                "prev_hash": self.prev_hash,
                "timestamp": self.timestamp,
                "data": self.data,
            }
        )
        return hashlib.sha256(block_string.encode("utf-8")).hexdigest()

    def _calculate_legacy_hash(self) -> str:
        """Legacy default-spacing SHA-256 hash for pre-M2 unsigned blocks on disk."""
        block_string = json.dumps(
            {
                "index": self.index,
                "prev_hash": self.prev_hash,
                "timestamp": self.timestamp,
                "data": self.data,
            },
            sort_keys=True,
        )
        return hashlib.sha256(block_string.encode("utf-8")).hexdigest()

    def get_signable_content(self) -> str:
        """Return canonical JSON string signed by the block owner."""
        return _canonical_json(
            {
                "index": self.index,
                "prev_hash": self.prev_hash,
                "timestamp": self.timestamp,
                "data": self.data,
                "signer_public_key": self.signer_public_key,
            }
        )

    def sign(self, crypto_service: Any, signer_public_key: str = "") -> str:
        """Sign this block with crypto_service using a valid PEM signer public key."""
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")

        pubkey = signer_public_key or self.signer_public_key
        if not pubkey and callable(getattr(crypto_service, "get_public_key_string", None)):
            pubkey = crypto_service.get_public_key_string()

        if not _is_valid_pem(pubkey):
            raise ValueError("signer_public_key must be a valid PEM public key")

        self.signer_public_key = pubkey
        self.signature = crypto_service.sign_message(self.get_signable_content())
        if not self.hash:
            self.hash = self.calculate_hash()
        return self.signature

    def verify_signature(
        self,
        crypto_service: Any,
        expected_public_key: str | None = None,
    ) -> bool:
        """
        Fail-closed signature verification for this block.

        Requires:
        - crypto_service providing verify_signature
        - non-empty signature string
        - valid PEM signer_public_key
        - exact match to expected_public_key if provided
        - crypto_service.verify_signature(signable, signature, pubkey) is True
        """
        if not _can_verify_signature(crypto_service):
            logger.warning(
                "[Security] Block %s signature verification rejected: crypto_service lacks verify_signature",
                self.index,
            )
            return False

        if not isinstance(self.signature, str) or not self.signature.strip():
            return False

        if not _is_valid_pem(self.signer_public_key):
            return False

        if expected_public_key is not None:
            if not _is_valid_pem(expected_public_key):
                return False
            if self.signer_public_key.strip() != expected_public_key.strip():
                return False

        try:
            ok = crypto_service.verify_signature(
                self.get_signable_content(),
                self.signature,
                self.signer_public_key,
            )
            return ok is True
        except Exception as e:
            logger.warning("[Security] Block %s signature verification error: %s", self.index, e)
            return False

    def to_dict(self) -> dict[str, Any]:
        """Serialize block to a plain dictionary without exposing internal mutable data."""
        return copy.deepcopy(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Block":
        """Deserialize block from dictionary with backward compatibility for legacy blocks."""
        if not isinstance(data, dict):
            raise ValueError("Block data must be a dictionary")
        return cls(
            index=data["index"],
            prev_hash=data["prev_hash"],
            timestamp=data["timestamp"],
            data=copy.deepcopy(data["data"]),
            signature=data.get("signature", "") or "",
            hash=data.get("hash", "") or "",
            signer_public_key=data.get("signer_public_key", "") or "",
        )


class ArchiveChain:
    def __init__(
        self,
        owner_id: str,
        data_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        persist: bool = True,
    ):
        self.owner_id = owner_id
        self.chain: list[Block] = []
        self.persist = persist
        self._lock = threading.RLock()

        # Paths
        if db_path is not None:
            self.db_path = Path(db_path)
            self.data_dir = Path(data_dir) if data_dir is not None else self.db_path.parent
        elif data_dir is not None:
            self.data_dir = Path(data_dir)
            self.db_path = self.data_dir / "blockchain.json"
        else:
            base_dir = Path(__file__).parent.parent.parent
            self.data_dir = base_dir / "data"
            self.db_path = self.data_dir / "blockchain.json"

        if self.persist:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if not self._load_from_disk():
                self._create_genesis_block()
        else:
            self._create_genesis_block()

    def _create_genesis_block(self):
        genesis = Block(
            index=0,
            prev_hash="0",
            timestamp=datetime.now(UTC).timestamp(),
            data={"note": "Genesis Block"},
        )
        genesis.hash = genesis.calculate_hash()
        self.chain.append(genesis)
        logger.info(f"ArchiveChain initialized for {self.owner_id}")
        self._save_to_disk()

    def _load_from_disk(self) -> bool:
        if not self.db_path.exists():
            return False
        try:
            with open(self.db_path, encoding="utf-8") as f:
                data = json.load(f)

            self.chain = [Block.from_dict(item) for item in data.get("chain", [])]

            if len(self.chain) > 0:
                logger.info(f"ArchiveChain loaded from disk. {len(self.chain)} blocks.")
                return True
            return False
        except Exception as e:
            logger.error(f"Failed to load blockchain from disk: {e}")
            return False

    def _save_to_disk(self):
        if not self.persist:
            return
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.db_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                payload = {"owner_id": self.owner_id, "chain": self.get_chain_dict()}
                json.dump(payload, f, indent=2)
            temp_path.replace(self.db_path)
        except Exception as e:
            logger.error(f"Failed to save blockchain to disk: {e}")

    @property
    def latest_block(self) -> Block:
        with self._lock:
            return self.chain[-1]

    def add_block(
        self,
        data: dict[str, Any],
        signature: str = "",
        signer_public_key: str = "",
        crypto_service: Any = None,
    ) -> Block:
        """Append a new block to the chain, auto-signing when crypto_service is provided."""
        with self._lock:
            prev_block = self.latest_block
            new_block = Block(
                index=prev_block.index + 1,
                prev_hash=prev_block.hash,
                timestamp=datetime.now(UTC).timestamp(),
                data=copy.deepcopy(data),
                signature=signature,
                signer_public_key=signer_public_key,
            )
            if crypto_service is not None:
                new_block.sign(crypto_service, signer_public_key=signer_public_key)
            new_block.hash = new_block.calculate_hash()
            self.chain.append(new_block)
            logger.info(f"Block {new_block.index} added. Hash: {str(new_block.hash)[:8]}...")
            self._save_to_disk()
            return new_block

    def get_chain_dict(self) -> list[dict[str, Any]]:
        with self._lock:
            return [b.to_dict() for b in self.chain]

    def _block_hash_valid(self, block: Block, allow_legacy: bool = True) -> bool:
        if not block.hash:
            return False
        if block.hash == block.calculate_hash():
            return True
        if allow_legacy and not block.signature and not block.signer_public_key:
            return block.hash == block._calculate_legacy_hash()
        return False

    def validate_chain(
        self,
        crypto_service: Any = None,
        require_signatures: bool = False,
        expected_public_key: str | None = None,
    ) -> bool:
        """
        Validate hash linkage, index continuity, and optional/required block signatures.

        - When `require_signatures=True`: fails closed if `crypto_service` lacks
          `verify_signature`, or if any non-genesis block lacks a valid PEM
          `signer_public_key`, non-empty `signature`, or valid signature.
        - When `require_signatures=False` and `crypto_service` is provided:
          verifies every block that carries a non-empty `signature`.
        """
        with self._lock:
            if not self.chain:
                return False

            if require_signatures and not _can_verify_signature(crypto_service):
                logger.warning(
                    "[Security] ArchiveChain validation rejected: crypto_service lacks verify_signature"
                )
                return False

            genesis = self.chain[0]
            if genesis.index != 0 or genesis.prev_hash != "0":
                return False
            if not self._block_hash_valid(genesis, allow_legacy=not require_signatures):
                return False
            if genesis.signature and crypto_service is not None:
                if not genesis.verify_signature(crypto_service, expected_public_key=expected_public_key):
                    return False

            for i in range(1, len(self.chain)):
                current = self.chain[i]
                prev = self.chain[i - 1]

                if current.index != prev.index + 1:
                    return False
                if current.prev_hash != prev.hash:
                    return False
                if not self._block_hash_valid(current, allow_legacy=not require_signatures):
                    return False

                if require_signatures:
                    if not current.verify_signature(crypto_service, expected_public_key=expected_public_key):
                        return False
                elif crypto_service is not None and current.signature:
                    if not current.verify_signature(crypto_service, expected_public_key=expected_public_key):
                        return False

            return True


@dataclass
class GroupSummaryBlock:
    """Core-node signed group summary block committing to member chain tips and optional child summaries."""

    group_id: str
    epoch: int
    prev_summary_hash: str
    member_chain_tips: dict[str, str]
    summary_digest: str
    core_node_id: str
    core_public_key: str
    timestamp: float
    signature: str = ""
    hash: str = ""
    child_summary_hashes: dict[str, str] = field(default_factory=dict)
    status: str = "pending_parent"

    @staticmethod
    def compute_summary_digest(
        member_chain_tips: dict[str, str],
        child_summary_hashes: dict[str, str] | None = None,
    ) -> str:
        """Compute canonical SHA-256 digest over member chain tips (and child summaries when non-empty)."""
        normalized = _normalize_tips(member_chain_tips)
        if child_summary_hashes:
            payload = {
                "member_chain_tips": normalized,
                "child_summary_hashes": _normalize_tips(child_summary_hashes),
            }
            return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
        return hashlib.sha256(_canonical_json(normalized).encode("utf-8")).hexdigest()

    def get_signable_content(self) -> str:
        """Return canonical JSON string signed by the group core node."""
        payload: dict[str, Any] = {
            "group_id": self.group_id,
            "epoch": self.epoch,
            "prev_summary_hash": self.prev_summary_hash,
            "member_chain_tips": _normalize_tips(self.member_chain_tips),
            "summary_digest": self.summary_digest,
            "core_node_id": self.core_node_id,
            "core_public_key": self.core_public_key,
            "timestamp": self.timestamp,
        }
        if self.child_summary_hashes:
            payload["child_summary_hashes"] = _normalize_tips(self.child_summary_hashes)
        return _canonical_json(payload)

    def calculate_hash(self) -> str:
        """Compute SHA-256 hash committing to canonical summary content and signature."""
        payload = f"{self.get_signable_content()}|{self.signature}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def sign(self, crypto_service: Any) -> str:
        """Sign this summary block with the core node's crypto_service and compute its hash."""
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        if not isinstance(self.group_id, str) or not self.group_id.strip():
            raise ValueError("group_id must be a non-empty string")
        if not isinstance(self.core_node_id, str) or not self.core_node_id.strip():
            raise ValueError("core_node_id must be a non-empty string")
        if not _validate_tips(self.member_chain_tips):
            raise ValueError("member_chain_tips must map non-empty node_id strings to non-empty hash strings")
        if not _validate_tips(self.child_summary_hashes):
            raise ValueError("child_summary_hashes must map non-empty group_id strings to non-empty hash strings")
        if not _is_valid_pem(self.core_public_key):
            raise ValueError("core_public_key must be a valid PEM public key")

        expected_digest = self.compute_summary_digest(self.member_chain_tips, self.child_summary_hashes)
        if not self.summary_digest:
            self.summary_digest = expected_digest
        elif self.summary_digest != expected_digest:
            raise ValueError("summary_digest does not match member_chain_tips")

        self.member_chain_tips = _normalize_tips(self.member_chain_tips)
        self.child_summary_hashes = _normalize_tips(self.child_summary_hashes)
        self.signature = crypto_service.sign_message(self.get_signable_content())
        self.hash = self.calculate_hash()
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_core_node_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of integrity, core-node authority, and signature."""
        if not isinstance(self.group_id, str) or not self.group_id.strip():
            return False, "missing_group_id"
        if not isinstance(self.core_node_id, str) or not self.core_node_id.strip():
            return False, "missing_core_node_id"
        if isinstance(self.epoch, bool) or not isinstance(self.epoch, int) or self.epoch < 0:
            return False, "invalid_epoch"
        if not isinstance(self.prev_summary_hash, str) or not self.prev_summary_hash.strip():
            return False, "missing_prev_summary_hash"
        if not _validate_tips(self.member_chain_tips):
            return False, "invalid_member_chain_tips"
        if not _validate_tips(self.child_summary_hashes):
            return False, "invalid_child_summary_hashes"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"

        if expected_core_node_ids is not None:
            allowed_cores = {str(cid) for cid in expected_core_node_ids}
            if self.core_node_id not in allowed_cores:
                return False, "unauthorized_core_node"

        if not _is_valid_pem(self.core_public_key):
            return False, "invalid_core_public_key"

        if expected_public_key is not None:
            if not _is_valid_pem(expected_public_key):
                return False, "invalid_expected_public_key"
            if self.core_public_key.strip() != expected_public_key.strip():
                return False, "core_public_key_mismatch"

        expected_digest = self.compute_summary_digest(self.member_chain_tips, self.child_summary_hashes)
        if self.summary_digest != expected_digest:
            return False, "summary_digest_mismatch"

        if not isinstance(self.signature, str) or not self.signature.strip():
            return False, "missing_signature"

        if not self.hash or self.hash != self.calculate_hash():
            return False, "hash_mismatch"

        if not _can_verify_signature(crypto_service):
            return False, "crypto_service_unavailable"

        try:
            ok = crypto_service.verify_signature(
                self.get_signable_content(),
                self.signature,
                self.core_public_key,
            )
            if ok is not True:
                return False, "invalid_signature"
        except Exception as e:
            logger.warning("[Security] GroupSummaryBlock verification error: %s", e)
            return False, "invalid_signature"

        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        """Serialize summary block to a detached dictionary."""
        return {
            "group_id": self.group_id,
            "epoch": self.epoch,
            "prev_summary_hash": self.prev_summary_hash,
            "member_chain_tips": _normalize_tips(self.member_chain_tips),
            "summary_digest": self.summary_digest,
            "core_node_id": self.core_node_id,
            "core_public_key": self.core_public_key,
            "timestamp": self.timestamp,
            "signature": self.signature,
            "hash": self.hash,
            "child_summary_hashes": _normalize_tips(self.child_summary_hashes),
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GroupSummaryBlock":
        """Deserialize GroupSummaryBlock without mutating caller's dict."""
        if not isinstance(data, dict):
            raise ValueError("GroupSummaryBlock data must be a dictionary")
        raw_tips = data["member_chain_tips"]
        if not isinstance(raw_tips, dict):
            raise ValueError("member_chain_tips must be a dictionary")
        raw_children = data.get("child_summary_hashes", {})
        if raw_children is None:
            raw_children = {}
        if not isinstance(raw_children, dict):
            raise ValueError("child_summary_hashes must be a dictionary")
        status = data.get("status", "pending_parent") or "pending_parent"
        return cls(
            group_id=data["group_id"],
            epoch=data["epoch"],
            prev_summary_hash=data["prev_summary_hash"],
            member_chain_tips=copy.deepcopy(raw_tips),
            summary_digest=data.get("summary_digest", ""),
            core_node_id=data["core_node_id"],
            core_public_key=data["core_public_key"],
            timestamp=data["timestamp"],
            signature=data.get("signature", "") or "",
            hash=data.get("hash", "") or "",
            child_summary_hashes=copy.deepcopy(raw_children),
            status=status,
        )


class GroupSummaryChain:
    """Append-only chain of core-node signed GroupSummaryBlocks for one group."""

    def __init__(self, group_id: str, storage_path: str | Path | None = None):
        if not isinstance(group_id, str) or not group_id.strip():
            raise ValueError("group_id must be a non-empty string")
        self.group_id = group_id
        self.storage_path = Path(storage_path) if storage_path is not None else None
        self.chain: list[GroupSummaryBlock] = []
        self._lock = threading.RLock()

        if self.storage_path is not None:
            self._load_from_disk()

    @property
    def latest_summary(self) -> GroupSummaryBlock | None:
        with self._lock:
            return self.chain[-1] if self.chain else None

    def _load_from_disk(self) -> bool:
        if self.storage_path is None or not self.storage_path.exists():
            return False
        try:
            with open(self.storage_path, encoding="utf-8") as f:
                data = json.load(f)
            loaded = [GroupSummaryBlock.from_dict(item) for item in data.get("chain", [])]
            self.chain = loaded
            return bool(self.chain)
        except Exception as e:
            logger.error("Failed to load group summary chain %s: %s", self.group_id, e)
            return False

    def _save_to_disk(self) -> None:
        if self.storage_path is None:
            return
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.storage_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                payload = {"group_id": self.group_id, "chain": self.get_chain_dict()}
                json.dump(payload, f, indent=2)
            temp_path.replace(self.storage_path)
        except Exception as e:
            logger.error("Failed to save group summary chain %s: %s", self.group_id, e)

    def create_summary_block(
        self,
        member_chain_tips: dict[str, str],
        core_node_id: str,
        core_public_key: str,
        crypto_service: Any,
        timestamp: float | None = None,
        child_summary_hashes: dict[str, str] | None = None,
    ) -> GroupSummaryBlock:
        """Create, sign, append, and optionally persist the next epoch summary block."""
        with self._lock:
            if child_summary_hashes is not None and not _validate_tips(child_summary_hashes):
                raise ValueError(
                    "child_summary_hashes must map non-empty group_id strings to non-empty hash strings"
                )
            prev = self.latest_summary
            epoch = 0 if prev is None else prev.epoch + 1
            prev_hash = "0" if prev is None else prev.hash
            normalized_tips = _normalize_tips(member_chain_tips)
            normalized_children = _normalize_tips(child_summary_hashes) if child_summary_hashes else {}
            ts = datetime.now(UTC).timestamp() if timestamp is None else float(timestamp)

            summary = GroupSummaryBlock(
                group_id=self.group_id,
                epoch=epoch,
                prev_summary_hash=prev_hash,
                member_chain_tips=normalized_tips,
                summary_digest=GroupSummaryBlock.compute_summary_digest(
                    normalized_tips, normalized_children
                ),
                core_node_id=core_node_id,
                core_public_key=core_public_key,
                timestamp=ts,
                child_summary_hashes=normalized_children,
            )
            summary.sign(crypto_service)
            self.chain.append(summary)
            self._save_to_disk()
            return summary

    def set_summary_status(self, summary_hash: str, status: str) -> bool:
        """Update mutable status of a summary block without altering its signature."""
        if status not in VALID_SUMMARY_STATUSES:
            return False
        with self._lock:
            for block in self.chain:
                if block.hash == summary_hash:
                    block.status = status
                    self._save_to_disk()
                    return True
            return False

    def ingest_summary_block(
        self,
        summary: GroupSummaryBlock | dict[str, Any],
        crypto_service: Any,
        expected_core_node_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """
        Fail-closed ingestion of a peer/core-node GroupSummaryBlock.

        Enforces:
        - exact group_id match
        - integrity, core-node auth, PEM key match, and cryptographic signature
        - idempotency/duplicate detection and epoch conflict rejection
        - strict epoch monotonicity (0, 1, 2, ...) and prev_summary_hash continuity
        """
        with self._lock:
            if isinstance(summary, dict):
                try:
                    summary_obj = GroupSummaryBlock.from_dict(summary)
                except Exception as e:
                    return False, f"invalid_summary_format: {e}"
            elif isinstance(summary, GroupSummaryBlock):
                summary_obj = GroupSummaryBlock.from_dict(summary.to_dict())
            else:
                return False, "invalid_summary_type"

            if summary_obj.group_id != self.group_id:
                return False, "group_id_mismatch"

            ok, reason = summary_obj.verify(
                crypto_service,
                expected_core_node_ids=expected_core_node_ids,
                expected_public_key=expected_public_key,
            )
            if not ok:
                return False, reason

            for existing in self.chain:
                if existing.epoch == summary_obj.epoch:
                    if existing.hash == summary_obj.hash:
                        return False, "duplicate_summary"
                    return False, "epoch_conflict"

            prev = self.latest_summary
            if prev is None:
                if summary_obj.epoch != 0:
                    return False, "invalid_initial_epoch"
                if summary_obj.prev_summary_hash != "0":
                    return False, "invalid_prev_summary_hash"
            else:
                if summary_obj.epoch <= prev.epoch:
                    return False, "stale_epoch"
                if summary_obj.epoch != prev.epoch + 1:
                    return False, "non_monotonic_epoch"
                if summary_obj.prev_summary_hash != prev.hash:
                    return False, "prev_summary_hash_mismatch"

            self.chain.append(summary_obj)
            self._save_to_disk()
            return True, "ok"

    def validate_chain(
        self,
        crypto_service: Any,
        expected_core_node_ids: set[str] | list[str] | None = None,
    ) -> bool:
        """Validate every summary block, epoch continuity, hash linkage, and signatures."""
        with self._lock:
            if not self.chain:
                return True

            for i, block in enumerate(self.chain):
                if block.group_id != self.group_id:
                    return False
                if i == 0:
                    if block.epoch != 0 or block.prev_summary_hash != "0":
                        return False
                else:
                    prev = self.chain[i - 1]
                    if block.epoch != prev.epoch + 1:
                        return False
                    if block.prev_summary_hash != prev.hash:
                        return False

                ok, _ = block.verify(
                    crypto_service,
                    expected_core_node_ids=expected_core_node_ids,
                )
                if not ok:
                    return False

            return True

    def get_chain_dict(self) -> list[dict[str, Any]]:
        with self._lock:
            return [b.to_dict() for b in self.chain]


@dataclass
class CommunityGlobalBlock:
    """Top-level group signed global community block (Bit Politeia v1.1 §9, Fig. 7)."""

    block_index: int
    prev_global_hash: str
    top_group_id: str
    top_group_summary_hash: str
    confirmed_rewards: list[dict[str, Any]]
    timestamp: float
    finality_deadline: float
    core_node_id: str
    core_public_key: str
    signature: str = ""
    hash: str = ""
    rejected: bool = False
    rejection_reason: str = ""

    def get_signable_content(self) -> str:
        """Return canonical JSON excluding signature, hash, and mutable rejection metadata."""
        return _canonical_json(
            {
                "block_index": self.block_index,
                "prev_global_hash": self.prev_global_hash,
                "top_group_id": self.top_group_id,
                "top_group_summary_hash": self.top_group_summary_hash,
                "confirmed_rewards": self.confirmed_rewards,
                "timestamp": self.timestamp,
                "finality_deadline": self.finality_deadline,
                "core_node_id": self.core_node_id,
                "core_public_key": self.core_public_key,
            }
        )

    def calculate_hash(self) -> str:
        """Compute SHA-256 hash committing to canonical block content and signature."""
        payload = f"{self.get_signable_content()}|{self.signature}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def sign(self, crypto_service: Any) -> str:
        """Sign this global block with the top-level core node's crypto_service."""
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        if isinstance(self.block_index, bool) or not isinstance(self.block_index, int) or self.block_index < 0:
            raise ValueError("block_index must be a non-negative integer")
        if not isinstance(self.prev_global_hash, str) or not self.prev_global_hash.strip():
            raise ValueError("prev_global_hash must be a non-empty string")
        if not isinstance(self.top_group_id, str) or not self.top_group_id.strip():
            raise ValueError("top_group_id must be a non-empty string")
        if not isinstance(self.top_group_summary_hash, str) or not self.top_group_summary_hash.strip():
            raise ValueError("top_group_summary_hash must be a non-empty string")
        if not _validate_rewards(self.confirmed_rewards):
            raise ValueError("confirmed_rewards must be a list of dicts with finite amount > 0")
        if not _is_finite_number(self.timestamp) or not _is_finite_number(self.finality_deadline):
            raise ValueError("timestamp and finality_deadline must be finite numbers")
        if self.finality_deadline < self.timestamp:
            raise ValueError("finality_deadline must be >= timestamp")
        if not isinstance(self.core_node_id, str) or not self.core_node_id.strip():
            raise ValueError("core_node_id must be a non-empty string")
        if not _is_valid_pem(self.core_public_key):
            raise ValueError("core_public_key must be a valid PEM public key")

        self.confirmed_rewards = copy.deepcopy(self.confirmed_rewards)
        self.signature = crypto_service.sign_message(self.get_signable_content())
        self.hash = self.calculate_hash()
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        expected_top_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of integrity, top-group core authority, and signature."""
        if isinstance(self.block_index, bool) or not isinstance(self.block_index, int) or self.block_index < 0:
            return False, "invalid_block_index"
        if not isinstance(self.prev_global_hash, str) or not self.prev_global_hash.strip():
            return False, "missing_prev_global_hash"
        if not isinstance(self.top_group_id, str) or not self.top_group_id.strip():
            return False, "missing_top_group_id"
        if not isinstance(self.top_group_summary_hash, str) or not self.top_group_summary_hash.strip():
            return False, "missing_top_group_summary_hash"
        if not _validate_rewards(self.confirmed_rewards):
            return False, "invalid_confirmed_rewards"
        if not _is_finite_number(self.timestamp):
            return False, "invalid_timestamp"
        if not _is_finite_number(self.finality_deadline) or self.finality_deadline < self.timestamp:
            return False, "invalid_finality_deadline"
        if not isinstance(self.core_node_id, str) or not self.core_node_id.strip():
            return False, "missing_core_node_id"

        if expected_top_core_ids is not None:
            allowed_cores = {str(cid) for cid in expected_top_core_ids}
            if not allowed_cores or self.core_node_id not in allowed_cores:
                return False, "unauthorized_top_core_node"

        if not _is_valid_pem(self.core_public_key):
            return False, "invalid_core_public_key"

        if expected_public_key is not None:
            if not _is_valid_pem(expected_public_key):
                return False, "invalid_expected_public_key"
            if self.core_public_key.strip() != expected_public_key.strip():
                return False, "core_public_key_mismatch"

        if not isinstance(self.signature, str) or not self.signature.strip():
            return False, "missing_signature"

        if not self.hash or self.hash != self.calculate_hash():
            return False, "hash_mismatch"

        if not _can_verify_signature(crypto_service):
            return False, "crypto_service_unavailable"

        try:
            ok = crypto_service.verify_signature(
                self.get_signable_content(),
                self.signature,
                self.core_public_key,
            )
            if ok is not True:
                return False, "invalid_signature"
        except Exception as e:
            logger.warning("[Security] CommunityGlobalBlock verification error: %s", e)
            return False, "invalid_signature"

        return True, "ok"

    def is_finalized(self, now: float | None = None) -> bool:
        """Return True once finality_deadline has passed and the block has not been rejected."""
        current_ts = time.time() if now is None else now
        return not self.rejected and current_ts >= self.finality_deadline

    def to_dict(self) -> dict[str, Any]:
        """Serialize global block to a detached dictionary."""
        return copy.deepcopy(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CommunityGlobalBlock":
        """Deserialize CommunityGlobalBlock without mutating caller's dict."""
        if not isinstance(data, dict):
            raise ValueError("CommunityGlobalBlock data must be a dictionary")
        raw_rewards = data["confirmed_rewards"]
        if not isinstance(raw_rewards, list):
            raise ValueError("confirmed_rewards must be a list")
        return cls(
            block_index=data["block_index"],
            prev_global_hash=data["prev_global_hash"],
            top_group_id=data["top_group_id"],
            top_group_summary_hash=data["top_group_summary_hash"],
            confirmed_rewards=copy.deepcopy(raw_rewards),
            timestamp=data["timestamp"],
            finality_deadline=data["finality_deadline"],
            core_node_id=data["core_node_id"],
            core_public_key=data["core_public_key"],
            signature=data.get("signature", "") or "",
            hash=data.get("hash", "") or "",
            rejected=bool(data.get("rejected", False)),
            rejection_reason=str(data.get("rejection_reason", "") or ""),
        )


class GlobalBlockChain:
    """Append-only chain of top-group signed CommunityGlobalBlocks."""

    def __init__(self, storage_path: str | Path | None = None):
        self.storage_path = Path(storage_path) if storage_path is not None else None
        self.chain: list[CommunityGlobalBlock] = []
        self._lock = threading.RLock()

        if self.storage_path is not None:
            self._load_from_disk()

    @property
    def latest_block(self) -> CommunityGlobalBlock | None:
        with self._lock:
            return self.chain[-1] if self.chain else None

    def _load_from_disk(self) -> bool:
        if self.storage_path is None or not self.storage_path.exists():
            return False
        try:
            with open(self.storage_path, encoding="utf-8") as f:
                data = json.load(f)
            self.chain = [CommunityGlobalBlock.from_dict(item) for item in data.get("chain", [])]
            return bool(self.chain)
        except Exception as e:
            logger.error("Failed to load global block chain: %s", e)
            return False

    def _save_to_disk(self) -> None:
        if self.storage_path is None:
            return
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.storage_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump({"chain": self.get_chain_dict()}, f, indent=2)
            temp_path.replace(self.storage_path)
        except Exception as e:
            logger.error("Failed to save global block chain: %s", e)

    def create_global_block(
        self,
        top_group_id: str,
        top_group_summary_hash: str,
        confirmed_rewards: list[dict[str, Any]],
        core_node_id: str,
        core_public_key: str,
        crypto_service: Any,
        finality_deadline: float | None = None,
        timestamp: float | None = None,
    ) -> CommunityGlobalBlock:
        """Create, sign, append, and optionally persist the next global block."""
        with self._lock:
            prev = self.latest_block
            block_index = 0 if prev is None else prev.block_index + 1
            prev_hash = "0" if prev is None else prev.hash
            ts = datetime.now(UTC).timestamp() if timestamp is None else float(timestamp)
            deadline = ts + 86400.0 if finality_deadline is None else float(finality_deadline)

            block = CommunityGlobalBlock(
                block_index=block_index,
                prev_global_hash=prev_hash,
                top_group_id=top_group_id,
                top_group_summary_hash=top_group_summary_hash,
                confirmed_rewards=copy.deepcopy(confirmed_rewards),
                timestamp=ts,
                finality_deadline=deadline,
                core_node_id=core_node_id,
                core_public_key=core_public_key,
            )
            block.sign(crypto_service)
            self.chain.append(block)
            self._save_to_disk()
            return block

    def ingest_global_block(
        self,
        block: CommunityGlobalBlock | dict[str, Any],
        crypto_service: Any,
        expected_top_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed ingestion enforcing verification, deduplication, index monotonicity, and hash linkage."""
        with self._lock:
            if isinstance(block, dict):
                try:
                    block_obj = CommunityGlobalBlock.from_dict(block)
                except Exception as e:
                    return False, f"invalid_global_block_format: {e}"
            elif isinstance(block, CommunityGlobalBlock):
                block_obj = CommunityGlobalBlock.from_dict(block.to_dict())
            else:
                return False, "invalid_global_block_type"

            ok, reason = block_obj.verify(
                crypto_service,
                expected_top_core_ids=expected_top_core_ids,
                expected_public_key=expected_public_key,
            )
            if not ok:
                return False, reason

            for existing in self.chain:
                if existing.block_index == block_obj.block_index:
                    if existing.hash == block_obj.hash:
                        return False, "duplicate_global_block"
                    return False, "block_index_conflict"

            prev = self.latest_block
            if prev is None:
                if block_obj.block_index != 0:
                    return False, "invalid_initial_block_index"
                if block_obj.prev_global_hash != "0":
                    return False, "invalid_prev_global_hash"
            else:
                if block_obj.block_index <= prev.block_index:
                    return False, "stale_block_index"
                if block_obj.block_index != prev.block_index + 1:
                    return False, "non_monotonic_block_index"
                if block_obj.prev_global_hash != prev.hash:
                    return False, "prev_global_hash_mismatch"

            # Never let an untrusted peer pre-mark a newly ingested block as rejected.
            block_obj.rejected = False
            block_obj.rejection_reason = ""
            self.chain.append(block_obj)
            self._save_to_disk()
            return True, "ok"

    def mark_rejected(self, block_hash: str, reason: str) -> bool:
        """Mark an existing global block as rejected without altering its signature."""
        with self._lock:
            for block in self.chain:
                if block.hash == block_hash:
                    block.rejected = True
                    block.rejection_reason = str(reason)
                    self._save_to_disk()
                    return True
            return False

    def validate_chain(
        self,
        crypto_service: Any,
        expected_top_core_ids: set[str] | list[str] | None = None,
    ) -> bool:
        """Validate every global block, index continuity, hash linkage, and signatures."""
        with self._lock:
            if not self.chain:
                return True

            for i, block in enumerate(self.chain):
                if i == 0:
                    if block.block_index != 0 or block.prev_global_hash != "0":
                        return False
                else:
                    prev = self.chain[i - 1]
                    if block.block_index != prev.block_index + 1:
                        return False
                    if block.prev_global_hash != prev.hash:
                        return False

                ok, _ = block.verify(
                    crypto_service,
                    expected_top_core_ids=expected_top_core_ids,
                )
                if not ok:
                    return False

            return True

    def get_chain_dict(self) -> list[dict[str, Any]]:
        with self._lock:
            return [b.to_dict() for b in self.chain]


class ArchiveManager:
    def __init__(
        self,
        node_id: str,
        data_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        persist: bool = True,
    ):
        self.node_id = node_id
        self.chain = ArchiveChain(node_id, data_dir=data_dir, db_path=db_path, persist=persist)
        self.group_summaries: dict[str, GroupSummaryChain] = {}
        self._summary_lock = threading.RLock()
        global_storage = (
            self.chain.data_dir / "global_chain.json"
            if self.chain.persist and data_dir is not None
            else None
        )
        self.global_chain = GlobalBlockChain(storage_path=global_storage)

    def _summary_storage_path(self, group_id: str) -> Path | None:
        if not self.chain.persist:
            return None
        safe_gid = hashlib.sha256(group_id.encode("utf-8")).hexdigest()[:16]
        return self.chain.data_dir / "group_summaries" / f"{safe_gid}.json"

    def _get_or_create_summary_chain(self, group_id: str) -> GroupSummaryChain:
        with self._summary_lock:
            if group_id not in self.group_summaries:
                self.group_summaries[group_id] = GroupSummaryChain(
                    group_id,
                    storage_path=self._summary_storage_path(group_id),
                )
            return self.group_summaries[group_id]

    def create_group_summary(
        self,
        group_id: str,
        member_chain_tips: dict[str, str],
        core_node_id: str,
        core_public_key: str,
        crypto_service: Any,
        timestamp: float | None = None,
        child_summary_hashes: dict[str, str] | None = None,
    ) -> GroupSummaryBlock:
        """Create and append a core-node signed summary block for the specified group."""
        if not isinstance(group_id, str) or not group_id.strip():
            raise ValueError("group_id must be a non-empty string")
        chain = self._get_or_create_summary_chain(group_id)
        return chain.create_summary_block(
            member_chain_tips=member_chain_tips,
            core_node_id=core_node_id,
            core_public_key=core_public_key,
            crypto_service=crypto_service,
            timestamp=timestamp,
            child_summary_hashes=child_summary_hashes,
        )

    def set_summary_status(self, group_id: str, summary_hash: str, status: str) -> bool:
        """Update mutable status of an existing summary block in the specified group."""
        if not isinstance(group_id, str) or not group_id.strip():
            return False
        with self._summary_lock:
            chain = self.group_summaries.get(group_id)
            if chain is None:
                return False
            return chain.set_summary_status(summary_hash, status)

    def create_global_block(
        self,
        top_group_id: str,
        top_group_summary_hash: str,
        confirmed_rewards: list[dict[str, Any]],
        core_node_id: str,
        core_public_key: str,
        crypto_service: Any,
        finality_deadline: float | None = None,
        timestamp: float | None = None,
    ) -> CommunityGlobalBlock:
        """Create, sign, append, and optionally persist the next global community block."""
        return self.global_chain.create_global_block(
            top_group_id=top_group_id,
            top_group_summary_hash=top_group_summary_hash,
            confirmed_rewards=confirmed_rewards,
            core_node_id=core_node_id,
            core_public_key=core_public_key,
            crypto_service=crypto_service,
            finality_deadline=finality_deadline,
            timestamp=timestamp,
        )

    def ingest_global_block(
        self,
        block_data: dict[str, Any] | CommunityGlobalBlock,
        crypto_service: Any,
        expected_top_core_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """Verify and ingest a top-group signed CommunityGlobalBlock."""
        return self.global_chain.ingest_global_block(
            block_data,
            crypto_service=crypto_service,
            expected_top_core_ids=expected_top_core_ids,
            expected_public_key=expected_public_key,
        )

    def ingest_group_summary(
        self,
        summary_data: dict[str, Any] | GroupSummaryBlock,
        crypto_service: Any,
        expected_core_node_ids: set[str] | list[str] | None = None,
        expected_public_key: str | None = None,
    ) -> tuple[bool, str]:
        """
        Verify and ingest a GroupSummaryBlock for its group.

        Pre-validates format and signature before registering a new group chain
        entry in `self.group_summaries` so invalid packets cannot pollute memory.
        """
        if isinstance(summary_data, dict):
            try:
                summary_obj = GroupSummaryBlock.from_dict(summary_data)
            except Exception as e:
                return False, f"invalid_summary_format: {e}"
        elif isinstance(summary_data, GroupSummaryBlock):
            summary_obj = GroupSummaryBlock.from_dict(summary_data.to_dict())
        else:
            return False, "invalid_summary_type"

        ok, reason = summary_obj.verify(
            crypto_service,
            expected_core_node_ids=expected_core_node_ids,
            expected_public_key=expected_public_key,
        )
        if not ok:
            return False, reason

        with self._summary_lock:
            existing_chain = self.group_summaries.get(summary_obj.group_id)
            if existing_chain is not None:
                return existing_chain.ingest_summary_block(
                    summary_obj,
                    crypto_service=crypto_service,
                    expected_core_node_ids=expected_core_node_ids,
                    expected_public_key=expected_public_key,
                )

            candidate_chain = GroupSummaryChain(
                summary_obj.group_id,
                storage_path=self._summary_storage_path(summary_obj.group_id),
            )
            accepted, ingest_reason = candidate_chain.ingest_summary_block(
                summary_obj,
                crypto_service=crypto_service,
                expected_core_node_ids=expected_core_node_ids,
                expected_public_key=expected_public_key,
            )
            if accepted or candidate_chain.chain:
                self.group_summaries[summary_obj.group_id] = candidate_chain
            return accepted, ingest_reason

    def snapshot_local_state(
        self,
        votes: list[dict],
        transactions: list[dict],
        research: list[dict],
        messages: list[dict],
    ) -> dict[str, Any]:
        """
        Snapshot local state for archiving.
        Generates hashes of activity lists rather than storing full raw data in block (for efficiency).
        """
        # Calculate Merkle roots or simple hashes of lists
        votes_hash = self._hash_list(votes)
        tx_hash = self._hash_list(transactions)
        research_hash = self._hash_list(research)
        messages_hash = self._hash_list(messages)

        # Summary report
        summary = {
            "node_id": self.node_id,
            "vote_count": len(votes),
            "tx_count": len(transactions),
            "research_count": len(research),
            "message_count": len(messages),
            "votes_hash": votes_hash,
            "tx_hash": tx_hash,
            "research_hash": research_hash,
            "messages_hash": messages_hash,
            "period_end": datetime.now(UTC).isoformat(),
        }
        return summary

    def _hash_list(self, items: list[Any]) -> str:
        if not items:
            return ""
        s = json.dumps(items, sort_keys=True, default=str)
        return hashlib.sha256(s.encode()).hexdigest()

    def create_daily_archive(
        self,
        votes: list,
        txs: list,
        research: list,
        messages: list | None = None,
        signature: str = "",
        signer_public_key: str = "",
        crypto_service: Any = None,
    ) -> Block:
        if messages is None:
            messages = []
        data = self.snapshot_local_state(votes, txs, research, messages)
        return self.chain.add_block(
            data,
            signature=signature,
            signer_public_key=signer_public_key,
            crypto_service=crypto_service,
        )

    def generate_report(self) -> dict[str, Any]:
        """
        Generate a report for upstream reporting.
        Includes latest block hash and summary.
        """
        latest = self.chain.latest_block
        return {
            "reporter_id": self.node_id,
            "block_index": latest.index,
            "block_hash": latest.hash,
            "summary": latest.data,
            "timestamp": latest.timestamp,
            "signature": latest.signature,
            "signer_public_key": latest.signer_public_key,
        }
