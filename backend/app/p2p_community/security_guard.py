"""
P2P Security Guard: Replay Protection, Timestamp Skew Validation, and Rate Limiting.

Provides thread-safe, bounded-memory admission control for inbound P2P messages
before cryptographic verification, governance ingestion, or gossip forwarding.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import Any

UTC = timezone.utc

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 600.0
DEFAULT_MAX_CACHE_SIZE = 10000
DEFAULT_MAX_CLOCK_SKEW_SECONDS = 600.0
DEFAULT_RATE_LIMIT_MAX = 60
DEFAULT_RATE_LIMIT_WINDOW_SECONDS = 60.0


def canonical_json(
    payload: Any,
    *,
    ensure_ascii: bool = True,
    default_str: bool = False,
) -> str:
    """Serialize payload into deterministic canonical JSON."""
    if default_str:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=ensure_ascii,
            default=str,
        )
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
    )


def is_valid_pem(public_key: Any) -> bool:
    """Return True if value looks like a PEM-encoded public key string."""
    return isinstance(public_key, str) and public_key.strip().startswith("-----BEGIN")


def _read_env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logger.warning(f"[Security] Invalid integer env {name}={raw!r}; using default {default}")
        return default


def _read_env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        logger.warning(f"[Security] Invalid float env {name}={raw!r}; using default {default}")
        return default


def _parse_timestamp_utc(timestamp: datetime | str | int | float) -> datetime | None:
    """Parse a timestamp into a timezone-aware UTC datetime (naive assumed UTC)."""
    if isinstance(timestamp, datetime):
        return timestamp.astimezone(UTC) if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)
    if isinstance(timestamp, (int, float)):
        try:
            return datetime.fromtimestamp(float(timestamp), tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(timestamp, str):
        ts_str = timestamp.strip()
        if not ts_str:
            return None
        if ts_str.endswith("Z"):
            ts_str = ts_str[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(ts_str)
        except ValueError:
            return None
        return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return None


class ReplayAndRateGuard:
    """
    Thread-safe replay protection, timestamp skew check, and per-sender
    sliding-window rate limiter with strictly bounded memory.
    """

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_cache_size: int = DEFAULT_MAX_CACHE_SIZE,
        max_skew_seconds: float | None = None,
        max_messages_per_window: int | None = None,
        window_seconds: float | None = None,
        max_rate_trackers: int = DEFAULT_MAX_CACHE_SIZE,
    ) -> None:
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.max_cache_size = max(1, int(max_cache_size))
        self.max_skew_seconds = (
            max(0.0, _read_env_float("P2P_MAX_CLOCK_SKEW_SEC", DEFAULT_MAX_CLOCK_SKEW_SECONDS))
            if max_skew_seconds is None
            else max(0.0, float(max_skew_seconds))
        )
        self.max_messages_per_window = (
            max(0, _read_env_int("P2P_RATE_LIMIT_MAX", DEFAULT_RATE_LIMIT_MAX))
            if max_messages_per_window is None
            else max(0, int(max_messages_per_window))
        )
        self.window_seconds = (
            max(0.001, _read_env_float("P2P_RATE_LIMIT_WINDOW_SEC", DEFAULT_RATE_LIMIT_WINDOW_SECONDS))
            if window_seconds is None
            else max(0.001, float(window_seconds))
        )
        self.max_rate_trackers = max(1, int(max_rate_trackers))

        self._lock = threading.RLock()
        self._seen_message_ids: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._seen_nonces: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._rate_buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def _prune_cache(self, cache: OrderedDict[tuple[str, str], float], now_mono: float) -> None:
        """Evict expired entries from the front of the ordered cache."""
        while cache:
            _, expires_at = next(iter(cache.items()))
            if expires_at <= now_mono:
                cache.popitem(last=False)
            else:
                break

    def _record_cache_key(
        self, cache: OrderedDict[tuple[str, str], float], key: tuple[str, str], now_mono: float
    ) -> None:
        """Insert a key with bounded eviction (oldest entries dropped first)."""
        self._prune_cache(cache, now_mono)
        while len(cache) >= self.max_cache_size:
            cache.popitem(last=False)
        cache[key] = now_mono + self.ttl_seconds
        cache.move_to_end(key)

    def _prune_rate_bucket(self, sender_key: str, now_mono: float) -> deque[float]:
        cutoff = now_mono - self.window_seconds
        bucket = self._rate_buckets.get(sender_key)
        if bucket is None:
            while len(self._rate_buckets) >= self.max_rate_trackers:
                self._rate_buckets.popitem(last=False)
            bucket = deque()
            self._rate_buckets[sender_key] = bucket
        else:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            self._rate_buckets.move_to_end(sender_key)
        return bucket

    def check_message(
        self,
        sender_id: str | None,
        message_id: str | None,
        nonce: str | None,
        timestamp: datetime | str | int | float | None = None,
        msg_type: str | None = None,
        exempt_rate_limit: bool = False,
    ) -> tuple[bool, str]:
        """
        Validate an inbound P2P message against rate limit, clock skew, and replay caches.

        Returns:
            (allowed, reason) where reason is one of:
            "ok", "duplicate_message_id", "duplicate_nonce", "timestamp_skew", "rate_limited".
        """
        sender_key = str(sender_id).strip() if sender_id else ""
        msg_id_key = str(message_id).strip() if message_id else ""
        nonce_key = str(nonce).strip() if nonce else ""
        apply_rate_limit = bool(sender_key) and not exempt_rate_limit

        now_mono = time.monotonic()
        now_utc = datetime.now(UTC)

        with self._lock:
            bucket: deque[float] | None = None
            if apply_rate_limit:
                bucket = self._prune_rate_bucket(sender_key, now_mono)
                if len(bucket) >= self.max_messages_per_window:
                    logger.warning(
                        f"[Security] Rate-limited sender {sender_key[:8]} "
                        f"(msg_type={msg_type}, limit={self.max_messages_per_window}/{self.window_seconds}s)"
                    )
                    return False, "rate_limited"

            if timestamp is not None:
                parsed_ts = _parse_timestamp_utc(timestamp)
                if parsed_ts is None:
                    if bucket is not None:
                        bucket.append(now_mono)
                    logger.warning(
                        f"[Security] Rejected unparseable timestamp from {sender_key[:8]} "
                        f"(msg_type={msg_type}, ts={timestamp!r})"
                    )
                    return False, "timestamp_skew"
                skew = abs((now_utc - parsed_ts).total_seconds())
                if skew > self.max_skew_seconds:
                    if bucket is not None:
                        bucket.append(now_mono)
                    logger.warning(
                        f"[Security] Rejected timestamp skew ({skew:.1f}s > {self.max_skew_seconds:.1f}s) "
                        f"from {sender_key[:8]} (msg_type={msg_type})"
                    )
                    return False, "timestamp_skew"

            self._prune_cache(self._seen_message_ids, now_mono)
            self._prune_cache(self._seen_nonces, now_mono)

            if msg_id_key:
                mid_pair = (sender_key, msg_id_key)
                if mid_pair in self._seen_message_ids:
                    if bucket is not None:
                        bucket.append(now_mono)
                    logger.warning(
                        f"[Security] Dropped duplicate message_id={msg_id_key[:16]} "
                        f"from {sender_key[:8]} (msg_type={msg_type})"
                    )
                    return False, "duplicate_message_id"

            if nonce_key:
                nonce_pair = (sender_key, nonce_key)
                if nonce_pair in self._seen_nonces:
                    if bucket is not None:
                        bucket.append(now_mono)
                    logger.warning(
                        f"[Security] Dropped duplicate nonce={nonce_key[:16]} "
                        f"from {sender_key[:8]} (msg_type={msg_type})"
                    )
                    return False, "duplicate_nonce"

            if bucket is not None:
                bucket.append(now_mono)

            if msg_id_key:
                self._record_cache_key(self._seen_message_ids, (sender_key, msg_id_key), now_mono)
            if nonce_key:
                self._record_cache_key(self._seen_nonces, (sender_key, nonce_key), now_mono)

            return True, "ok"

    def reset(self) -> None:
        """Clear all replay caches and rate-limit windows (intended for tests)."""
        with self._lock:
            self._seen_message_ids.clear()
            self._seen_nonces.clear()
            self._rate_buckets.clear()
