"""
SyncKey Incremental Synchronization & Deterministic Anti-Entropy Module

Manages monotonic sequence IDs (SeqId / SyncKey) per peer session and group channel,
plus deterministic SHA-256 anti-entropy manifests and diffs across core state domains.
"""

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any

from app.p2p_community.message_protocol import SignedMessage

from .security_guard import canonical_json

UTC = timezone.utc
logger = logging.getLogger(__name__)

ANTI_ENTROPY_DOMAINS: tuple[str, ...] = (
    "proposals",
    "votes",
    "closed_topics",
    "group_summaries",
    "tx_settlements",
    "reputation_evals",
)


def _canonical_json(value: Any) -> str:
    return canonical_json(value, default_str=True)


def compute_domain_digest(items: list[dict[str, Any]] | dict[str, Any]) -> str:
    """
    Compute a deterministic SHA-256 hex digest for a domain snapshot.

    For lists, elements are canonically serialized and sorted so ordering differences
    between peers holding the same set of records produce identical digests.
    For dicts, the dict is serialized with sorted keys and compact separators.
    """
    if isinstance(items, dict):
        payload = _canonical_json(items)
    elif isinstance(items, list):
        canonical_items = sorted(_canonical_json(item) for item in items)
        payload = json.dumps(canonical_items, separators=(",", ":"))
    else:
        payload = _canonical_json(items)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_anti_entropy_manifest(
    group_id: str,
    domain_items: dict[str, list[dict[str, Any]] | dict[str, Any]],
    channel_watermarks: dict[str, int] | None = None,
) -> dict[str, Any]:
    """
    Build a deterministic anti-entropy manifest summarizing local state per domain
    and channel watermarks for a group.
    """
    source = domain_items if isinstance(domain_items, dict) else {}
    ordered_domains: list[str] = list(ANTI_ENTROPY_DOMAINS)
    for extra in sorted(source.keys()):
        if extra not in ordered_domains:
            ordered_domains.append(extra)

    domains: dict[str, dict[str, Any]] = {}
    for domain in ordered_domains:
        items = source.get(domain, [])
        if items is None:
            items = []
        count = len(items) if isinstance(items, (list, dict)) else 0
        domains[domain] = {
            "digest": compute_domain_digest(items),
            "count": count,
        }

    watermarks: dict[str, int] = {}
    if isinstance(channel_watermarks, dict):
        for cid, wm in channel_watermarks.items():
            try:
                watermarks[str(cid)] = int(wm)
            except (TypeError, ValueError):
                continue

    return {
        "group_id": group_id,
        "generated_at": datetime.now(UTC).isoformat(),
        "domains": domains,
        "channel_watermarks": watermarks,
    }


def diff_anti_entropy_manifests(
    local_manifest: dict[str, Any],
    remote_manifest: dict[str, Any],
) -> dict[str, Any]:
    """
    Compare local and remote anti-entropy manifests.

    Returns:
        {
            "drifted_domains": [...],        # domains whose digest or count differ
            "behind_channels": {cid: since_seq},  # channels where remote watermark > local watermark
        }
    """
    local_domains = local_manifest.get("domains", {}) if isinstance(local_manifest, dict) else {}
    remote_domains = remote_manifest.get("domains", {}) if isinstance(remote_manifest, dict) else {}

    all_domains: list[str] = [d for d in ANTI_ENTROPY_DOMAINS if d in local_domains or d in remote_domains]
    extra_domains = sorted(
        (set(local_domains.keys()) | set(remote_domains.keys())) - set(ANTI_ENTROPY_DOMAINS)
    )
    all_domains.extend(extra_domains)

    drifted_domains: list[str] = []
    for domain in all_domains:
        local_entry = local_domains.get(domain)
        remote_entry = remote_domains.get(domain)
        if not isinstance(local_entry, dict) or not isinstance(remote_entry, dict):
            drifted_domains.append(domain)
            continue
        if (
            local_entry.get("digest") != remote_entry.get("digest")
            or local_entry.get("count") != remote_entry.get("count")
        ):
            drifted_domains.append(domain)

    local_wm = local_manifest.get("channel_watermarks", {}) if isinstance(local_manifest, dict) else {}
    remote_wm = remote_manifest.get("channel_watermarks", {}) if isinstance(remote_manifest, dict) else {}

    behind_channels: dict[str, int] = {}
    if isinstance(remote_wm, dict):
        for cid, r_val in remote_wm.items():
            try:
                r_seq = int(r_val)
            except (TypeError, ValueError):
                continue
            try:
                l_seq = int(local_wm.get(cid, 0)) if isinstance(local_wm, dict) else 0
            except (TypeError, ValueError):
                l_seq = 0
            if r_seq > l_seq:
                behind_channels[str(cid)] = l_seq

    return {
        "drifted_domains": drifted_domains,
        "behind_channels": behind_channels,
    }


class SyncKeyManager:
    """
    Manages channel sequence IDs, incremental delta slices, and watermark alignment.
    """

    def __init__(self, storage_dir: str | None = None, max_history_per_channel: int = 1000):
        if storage_dir is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            self.storage_dir = os.path.join(base_dir, "data", "sync_state")
        else:
            self.storage_dir = storage_dir

        self.max_history = max_history_per_channel
        os.makedirs(self.storage_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._state_file = os.path.join(self.storage_dir, "synckey_state.json")

        # channel_id -> latest monotonic seq_id (int)
        self._latest_seq: dict[str, int] = {}
        # channel_id -> list of raw SignedMessage dicts in chronological order
        self._channel_history: dict[str, list[dict[str, Any]]] = {}
        # channel_id -> local watermark (the highest seq_id we have processed from this channel)
        self._local_watermarks: dict[str, int] = {}

        self._load_state()

    def _load_state(self):
        """Loads sync state and history index from disk."""
        with self._lock:
            if os.path.exists(self._state_file):
                try:
                    with open(self._state_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        self._latest_seq = data.get("latest_seq", {})
                        self._local_watermarks = data.get("local_watermarks", {})
                        self._channel_history = data.get("channel_history", {})
                except Exception as e:
                    logger.error(f"[SyncKeyManager] Failed to load sync state: {e}")

    def _save_state(self):
        """Persists sync state and sequence index to disk."""
        with self._lock:
            try:
                data = {
                    "latest_seq": self._latest_seq,
                    "local_watermarks": self._local_watermarks,
                    "channel_history": self._channel_history,
                }
                with open(self._state_file, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
            except Exception as e:
                logger.error(f"[SyncKeyManager] Failed to save sync state: {e}")

    def get_channel_id(self, peer_a: str, peer_b: str) -> str:
        """Returns deterministic channel ID for 1-on-1 direct conversations."""
        sorted_peers = sorted([peer_a, peer_b])
        return f"dm_{sorted_peers[0]}_{sorted_peers[1]}"

    def peek_next_seq(self, channel_id: str) -> int:
        """
        Returns what the next monotonic seq_id will be and advances the counter.
        Used to sign messages with their true seq_id prior to hashing/signing.
        """
        with self._lock:
            current = self._latest_seq.get(channel_id, 0)
            next_seq = current + 1
            self._latest_seq[channel_id] = next_seq
        self._save_state()
        return next_seq

    def record_outbound_message(self, channel_id: str, message: SignedMessage):
        """
        Indexes an outbound message after it has already been created and signed.
        """
        with self._lock:
            if channel_id not in self._channel_history:
                self._channel_history[channel_id] = []

            self._channel_history[channel_id].append(message.to_dict())
            if len(self._channel_history[channel_id]) > self.max_history:
                self._channel_history[channel_id] = self._channel_history[channel_id][-self.max_history:]
        self._save_state()

    def assign_next_seq(self, channel_id: str, message: SignedMessage) -> SignedMessage:
        """
        Assigns the next monotonic sequence ID to an outbound message and indexes it.
        Kept for backward compatibility.
        """
        with self._lock:
            current = self._latest_seq.get(channel_id, 0)
            next_seq = current + 1
            self._latest_seq[channel_id] = next_seq
            message.seq_id = next_seq

            if channel_id not in self._channel_history:
                self._channel_history[channel_id] = []

            self._channel_history[channel_id].append(message.to_dict())
            if len(self._channel_history[channel_id]) > self.max_history:
                self._channel_history[channel_id] = self._channel_history[channel_id][-self.max_history:]

        self._save_state()
        return message

    def record_inbound_message(self, channel_id: str, message: SignedMessage):
        """
        Records an inbound message and updates the local watermark.
        """
        with self._lock:
            if message.seq_id > 0:
                current_watermark = self._local_watermarks.get(channel_id, 0)
                if message.seq_id > current_watermark:
                    self._local_watermarks[channel_id] = message.seq_id

                if channel_id not in self._channel_history:
                    self._channel_history[channel_id] = []

                # Avoid duplicate insertion
                msg_dict = message.to_dict()
                if not any(m.get("message_id") == message.message_id for m in self._channel_history[channel_id]):
                    self._channel_history[channel_id].append(msg_dict)
                    if len(self._channel_history[channel_id]) > self.max_history:
                        self._channel_history[channel_id] = self._channel_history[channel_id][-self.max_history:]

        self._save_state()

    def get_delta_slice(self, channel_id: str, since_seq: int) -> list[SignedMessage]:
        """
        Returns delta slice of messages with seq_id > since_seq.
        """
        raw_slice = []
        with self._lock:
            history = self._channel_history.get(channel_id, [])
            for m in history:
                if m.get("seq_id", 0) > since_seq:
                    raw_slice.append(m)

        delta = []
        for d in raw_slice:
            try:
                delta.append(SignedMessage.from_dict(d))
            except Exception as e:
                logger.error(f"[SyncKeyManager] Failed to parse delta message: {e}")
        return delta

    def get_latest_seq(self, channel_id: str) -> int:
        """Returns the current highest sequence ID for a channel."""
        with self._lock:
            return self._latest_seq.get(channel_id, 0)

    def get_local_watermark(self, channel_id: str) -> int:
        """Returns our processed watermark for a channel."""
        with self._lock:
            return self._local_watermarks.get(channel_id, 0)

    def get_channel_watermarks(self) -> dict[str, int]:
        """Returns a copy of all tracked local channel watermarks."""
        with self._lock:
            return dict(self._local_watermarks)

    def get_sync_pull_payload(
        self,
        channel_id: str,
        since_seq: int,
        domain_digests: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a unified SYNC_PULL request payload with optional anti-entropy digests."""
        clean_since = max(0, int(since_seq))
        return {
            "sync_type": "sync_pull",
            "channel_id": channel_id,
            "since_seq": clean_since,
            "local_watermark": self.get_local_watermark(channel_id),
            "latest_seq": self.get_latest_seq(channel_id),
            "domain_digests": dict(domain_digests) if isinstance(domain_digests, dict) else {},
            "timestamp": datetime.now(UTC).isoformat(),
        }

    def build_sync_resp_payload(
        self,
        channel_id: str,
        since_seq: int,
        domain_deltas: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a unified SYNC_RESP response payload carrying delta messages and domain deltas."""
        clean_since = max(0, int(since_seq))
        delta_messages = self.get_delta_slice(channel_id, clean_since)
        return {
            "sync_type": "sync_resp",
            "channel_id": channel_id,
            "since_seq": clean_since,
            "latest_seq": self.get_latest_seq(channel_id),
            "messages": [m.to_dict() for m in delta_messages],
            "message_count": len(delta_messages),
            "domain_deltas": dict(domain_deltas) if isinstance(domain_deltas, dict) else {},
            "timestamp": datetime.now(UTC).isoformat(),
        }


# Singleton instance
synckey_manager = SyncKeyManager()
