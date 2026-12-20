"""
Multi-Dimensional Signed Reputation Module (Bit Politeia v1.1 §6)

INVARIANT — STRICT DECOUPLING FROM STATER / WEALTH:
    Reputation is strictly decoupled from Stater balance, token holdings,
    and financial stake. Neither `Evaluation` nor `ReputationManager` accepts,
    stores, or weights scores by Stater balance or any economic metric.
    Optional peer-weighted aggregation uses only bounded peer reputation
    scores (`1.0 + 0.5 * clamp(rater_rep / 100.0, 0.0, 1.0)`), ensuring
    brand-new honest peers retain a baseline voice and wealth can never buy
    reputation influence.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .security_guard import canonical_json, is_valid_pem

UTC = timezone.utc

logger = logging.getLogger(__name__)

# Canonical Bit Politeia v1.1 §6 reputation dimensions
REPUTATION_DIMENSIONS: tuple[str, ...] = (
    "expertise",
    "review_reliability",
    "community_contribution",
    "research_impact",
)

DEFAULT_DIMENSION_WEIGHTS: dict[str, float] = {
    "expertise": 0.25,
    "review_reliability": 0.25,
    "community_contribution": 0.25,
    "research_impact": 0.25,
}

_CANONICAL_DIMENSION_SET: frozenset[str] = frozenset(REPUTATION_DIMENSIONS)
_EVALUATION_FIELDS: frozenset[str] = frozenset(
    {
        "evaluation_id",
        "rater_id",
        "target_id",
        "scores",
        "timestamp",
        "signature",
        "group_id",
        "rater_public_key",
    }
)


def is_canonical_dimensions(scores: dict[str, Any]) -> bool:
    """Return True if `scores` is a non-empty dict with exact v1.1 §6 canonical dimensions."""
    return (
        isinstance(scores, dict)
        and bool(scores)
        and set(scores.keys()) == _CANONICAL_DIMENSION_SET
    )


def _normalize_utc(ts: datetime) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _validate_scores(scores: Any) -> tuple[bool, str]:
    """Validate that scores is a non-empty mapping of dimension -> finite number in [0, 100]."""
    if not isinstance(scores, dict) or not scores:
        return False, "empty_or_invalid_scores"

    for dim, score in scores.items():
        if not isinstance(dim, str) or not dim.strip():
            return False, "invalid_dimension_name"
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            return False, f"invalid_score_type:{dim}"
        if not math.isfinite(score):
            return False, f"non_finite_score:{dim}"
        if not (0.0 <= float(score) <= 100.0):
            return False, f"score_out_of_range:{dim}"

    return True, "ok"


_is_pem_public_key = is_valid_pem


def compute_lyapunov_bounded_mean(
    values: list[float],
    baseline: float = 50.0,
    max_step: float = 15.0,
    damping: float = 0.5,
) -> float:
    """
    Deterministic Lyapunov-bounded aggregation in chronological input order.

    Starts from `baseline` (clamped to `[0.0, 100.0]`) and iteratively applies
    a damped, step-clamped update toward each finite value in `values`
    (clamped to `[0.0, 100.0]`):
        state <- clamp(state + damping * clamp(v - state, -max_step, max_step), 0, 100)

    Because each step contracts toward `v` within `[-damping * max_step, +damping * max_step]`,
    single-round collusion spikes or smear attacks cannot cause unbounded jumps.
    Strictly decoupled from Stater balance / token holdings. Returns `0.0` if no
    valid finite values are provided.
    """
    if not values:
        return 0.0

    clean = [
        max(0.0, min(100.0, float(v)))
        for v in values
        if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
    ]
    if not clean:
        return 0.0

    state = (
        max(0.0, min(100.0, float(baseline)))
        if not isinstance(baseline, bool) and isinstance(baseline, (int, float)) and math.isfinite(baseline)
        else 50.0
    )
    step_limit = (
        max(0.0, float(max_step))
        if not isinstance(max_step, bool) and isinstance(max_step, (int, float)) and math.isfinite(max_step)
        else 15.0
    )
    damp = (
        max(0.0, min(1.0, float(damping)))
        if not isinstance(damping, bool) and isinstance(damping, (int, float)) and math.isfinite(damping)
        else 0.5
    )

    for v in clean:
        delta = max(-step_limit, min(step_limit, v - state))
        state = max(0.0, min(100.0, state + damp * delta))
    return state


def compute_spectral_entropy_monitor(scores_by_rater: dict[str, float]) -> dict[str, Any]:
    """
    Pure read-only Shannon entropy monitor over per-rater score distribution.

    Normalizes Shannon entropy by `log(n)` into `[0.0, 1.0]` (`0.0` for 0/1 raters
    or maximally skewed / zero-mass inputs; `1.0` for uniform positive scores).
    Per Bit Politeia v1.4 §4.1.1, this metric is strictly monitor-only and NEVER
    triggers automatic quarantine.
    """
    if not isinstance(scores_by_rater, dict) or not scores_by_rater:
        return {
            "normalized_entropy": 0.0,
            "rater_count": 0,
            "spread": 0.0,
            "status": "monitor_only",
            "auto_quarantine": False,
        }

    clean = [
        max(0.0, min(100.0, float(v)))
        for v in scores_by_rater.values()
        if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
    ]
    n = len(clean)
    if n == 0:
        return {
            "normalized_entropy": 0.0,
            "rater_count": 0,
            "spread": 0.0,
            "status": "monitor_only",
            "auto_quarantine": False,
        }

    spread = max(clean) - min(clean)
    if n == 1:
        return {
            "normalized_entropy": 0.0,
            "rater_count": 1,
            "spread": 0.0,
            "status": "monitor_only",
            "auto_quarantine": False,
        }

    total = sum(clean)
    if total <= 0.0:
        normalized_entropy = 0.0
    else:
        entropy = -sum((v / total) * math.log(v / total) for v in clean if v > 0.0)
        normalized_entropy = max(0.0, min(1.0, entropy / math.log(n)))

    return {
        "normalized_entropy": normalized_entropy,
        "rater_count": n,
        "spread": spread,
        "status": "monitor_only",
        "auto_quarantine": False,
    }


@dataclass
class Evaluation:
    evaluation_id: str
    rater_id: str
    target_id: str
    scores: dict[str, int | float]  # Canonical: REPUTATION_DIMENSIONS (custom dims allowed)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    signature: str = ""
    group_id: str = ""
    rater_public_key: str = ""

    def get_signable_content(self) -> str:
        """
        Return canonical JSON string excluding `signature` for signing/verification.
        """
        payload = {
            "evaluation_id": self.evaluation_id,
            "rater_id": self.rater_id,
            "target_id": self.target_id,
            "group_id": self.group_id,
            "scores": self.scores,
            "timestamp": _normalize_utc(self.timestamp).isoformat(),
            "rater_public_key": self.rater_public_key,
        }
        return canonical_json(payload)

    def sign(self, crypto_service: Any, rater_public_key: str = "") -> str:
        """Sign this evaluation using `crypto_service` and store `signature`."""
        if rater_public_key:
            self.rater_public_key = rater_public_key
        elif not self.rater_public_key and hasattr(crypto_service, "get_public_key_string"):
            self.rater_public_key = crypto_service.get_public_key_string()

        signable = self.get_signable_content()
        self.signature = crypto_service.sign_message(signable)
        return self.signature

    def verify_signature(
        self, crypto_service: Any, expected_public_key: str | None = None
    ) -> tuple[bool, str]:
        """
        Fail-closed cryptographic signature verification.

        Requires non-empty signature, valid PEM `rater_public_key`, optional exact
        match against `expected_public_key`, and `crypto_service.verify_signature(...) == True`.
        """
        if not isinstance(self.signature, str) or not self.signature.strip():
            return False, "missing_signature"

        if not _is_pem_public_key(self.rater_public_key):
            return False, "invalid_public_key"

        if expected_public_key is not None:
            if not _is_pem_public_key(expected_public_key):
                return False, "invalid_expected_public_key"
            if self.rater_public_key.strip() != expected_public_key.strip():
                return False, "public_key_mismatch"

        if crypto_service is None or not hasattr(crypto_service, "verify_signature"):
            return False, "crypto_service_unavailable"

        try:
            valid = bool(
                crypto_service.verify_signature(
                    self.get_signable_content(),
                    self.signature,
                    self.rater_public_key,
                )
            )
        except Exception as exc:
            logger.debug(f"[Reputation] Signature verification exception for {self.evaluation_id}: {exc}")
            return False, "invalid_signature"

        if not valid:
            return False, "invalid_signature"

        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["scores"] = dict(self.scores)
        if isinstance(d["timestamp"], datetime):
            d["timestamp"] = _normalize_utc(d["timestamp"]).isoformat()
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Evaluation:
        """
        Deserialize an Evaluation without mutating caller's dict.
        Backward-compatible with legacy records lacking `group_id` or `rater_public_key`.
        """
        if not isinstance(data, dict):
            raise ValueError("Evaluation payload must be a dict")

        kwargs: dict[str, Any] = {k: v for k, v in data.items() if k in _EVALUATION_FIELDS}

        if "scores" in kwargs and isinstance(kwargs["scores"], dict):
            kwargs["scores"] = dict(kwargs["scores"])

        if "timestamp" in kwargs:
            raw_ts = kwargs["timestamp"]
            if isinstance(raw_ts, str):
                kwargs["timestamp"] = _normalize_utc(
                    datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                )
            elif isinstance(raw_ts, datetime):
                kwargs["timestamp"] = _normalize_utc(raw_ts)
            else:
                raise ValueError("Evaluation timestamp must be an ISO string or datetime")

        kwargs.setdefault("signature", "")
        kwargs.setdefault("group_id", "")
        kwargs.setdefault("rater_public_key", "")
        return cls(**kwargs)


class ReputationManager:
    """
    Thread-safe manager for signed, multi-dimensional peer reputation.

    Reputation is strictly decoupled from Stater balance / token holdings:
    no method accepts, stores, or weights evaluations by balance or wealth.
    """

    def __init__(
        self,
        node_id: str,
        storage_path: str | None = None,
        crypto_service: Any = None,
        require_signatures: bool = False,
    ):
        self.node_id = node_id
        self.evaluations: list[Evaluation] = []
        self.storage_path = storage_path
        self.crypto_service = crypto_service
        self.require_signatures = require_signatures
        self._lock = threading.RLock()

        if self.storage_path:
            self.load_state()

    def submit_evaluation(
        self,
        rater_id: str,
        target_id: str,
        scores: dict[str, int | float],
        group_id: str = "",
        rater_public_key: str = "",
        crypto_service: Any = None,
        require_signature: bool | None = None,
    ) -> Evaluation | None:
        """
        Validate, optionally sign, and record a local peer evaluation.
        Self-ratings and invalid scores are rejected.
        """
        if not isinstance(rater_id, str) or not rater_id.strip():
            logger.warning("[Reputation] Rejected evaluation: empty rater_id")
            return None
        if not isinstance(target_id, str) or not target_id.strip():
            logger.warning("[Reputation] Rejected evaluation: empty target_id")
            return None
        if rater_id == target_id:
            logger.warning(f"[Reputation] Self-rating blocked for node {rater_id}")
            return None

        scores_ok, reason = _validate_scores(scores)
        if not scores_ok:
            logger.warning(f"[Reputation] Invalid scores for {rater_id} -> {target_id}: {reason}")
            return None

        eval_obj = Evaluation(
            evaluation_id=str(uuid.uuid4()),
            rater_id=rater_id,
            target_id=target_id,
            scores=dict(scores),
            group_id=group_id or "",
            rater_public_key=rater_public_key or "",
        )

        effective_crypto = crypto_service if crypto_service is not None else self.crypto_service
        effective_require_sig = (
            self.require_signatures if require_signature is None else require_signature
        )

        if effective_crypto is not None and rater_public_key:
            try:
                eval_obj.sign(effective_crypto, rater_public_key=rater_public_key)
            except Exception as exc:
                logger.warning(f"[Reputation] Failed to sign evaluation {eval_obj.evaluation_id}: {exc}")
                if effective_require_sig:
                    return None

        if effective_require_sig:
            sig_ok, sig_reason = eval_obj.verify_signature(
                effective_crypto, expected_public_key=rater_public_key or None
            )
            if not sig_ok:
                logger.warning(
                    f"[Security] Rejected unsigned/invalid evaluation {rater_id} -> {target_id}: {sig_reason}"
                )
                return None

        with self._lock:
            self.evaluations.append(eval_obj)
            logger.info(f"Evaluation submitted: {rater_id} -> {target_id}: {eval_obj.scores}")
            self.save_state()

        return eval_obj

    def ingest_signed_evaluation(
        self,
        eval_data: dict[str, Any] | Evaluation,
        crypto_service: Any,
        expected_public_key: str | None = None,
        allowed_group_members: set[str] | list[str] | None = None,
    ) -> tuple[bool, str]:
        """
        Strictly fail-closed ingestion for P2P `REPUTATION_EVAL` synchronization.
        """
        try:
            if isinstance(eval_data, Evaluation):
                eval_obj = Evaluation(
                    evaluation_id=eval_data.evaluation_id,
                    rater_id=eval_data.rater_id,
                    target_id=eval_data.target_id,
                    scores=dict(eval_data.scores) if isinstance(eval_data.scores, dict) else eval_data.scores,
                    timestamp=_normalize_utc(eval_data.timestamp),
                    signature=eval_data.signature,
                    group_id=eval_data.group_id,
                    rater_public_key=eval_data.rater_public_key,
                )
            elif isinstance(eval_data, dict):
                if "timestamp" not in eval_data:
                    return False, "missing_timestamp"
                eval_obj = Evaluation.from_dict(eval_data)
            else:
                return False, "invalid_evaluation_payload"
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning(f"[Security] Rejected malformed evaluation payload: {exc}")
            return False, "invalid_evaluation_payload"

        if not isinstance(eval_obj.evaluation_id, str) or not eval_obj.evaluation_id.strip():
            return False, "missing_evaluation_id"
        if not isinstance(eval_obj.rater_id, str) or not eval_obj.rater_id.strip():
            return False, "missing_rater_id"
        if not isinstance(eval_obj.target_id, str) or not eval_obj.target_id.strip():
            return False, "missing_target_id"
        if not isinstance(eval_obj.group_id, str):
            return False, "invalid_group_id"

        if eval_obj.rater_id == eval_obj.target_id:
            return False, "self_rating_not_allowed"

        if allowed_group_members is not None and eval_obj.rater_id not in allowed_group_members:
            return False, "unauthorized_rater"

        scores_ok, scores_reason = _validate_scores(eval_obj.scores)
        if not scores_ok:
            return False, scores_reason

        sig_ok, sig_reason = eval_obj.verify_signature(
            crypto_service, expected_public_key=expected_public_key
        )
        if not sig_ok:
            return False, sig_reason

        with self._lock:
            if any(e.evaluation_id == eval_obj.evaluation_id for e in self.evaluations):
                return False, "duplicate_evaluation_id"

            self.evaluations.append(eval_obj)
            self.save_state()

        return True, "ok"

    def _select_evaluations_unlocked(
        self,
        target_id: str,
        group_id: str | None = None,
        latest_per_rater: bool = True,
    ) -> list[Evaluation]:
        target_evals = [
            e
            for e in self.evaluations
            if e.target_id == target_id
            and e.rater_id != e.target_id
            and (group_id is None or e.group_id == group_id)
        ]
        if not target_evals or not latest_per_rater:
            return target_evals

        latest: dict[tuple[str, str, str], Evaluation] = {}
        for e in target_evals:
            key = (e.rater_id, e.target_id, e.group_id)
            existing = latest.get(key)
            if existing is None or _normalize_utc(e.timestamp) >= _normalize_utc(existing.timestamp):
                latest[key] = e
        return list(latest.values())

    def _get_reputation_unlocked(
        self,
        target_id: str,
        group_id: str | None = None,
        latest_per_rater: bool = True,
        weighted: bool = False,
        use_lyapunov_bounded: bool = False,
    ) -> dict[str, float]:
        target_evals = self._select_evaluations_unlocked(
            target_id=target_id,
            group_id=group_id,
            latest_per_rater=latest_per_rater,
        )
        if not target_evals:
            return {}

        if use_lyapunov_bounded:
            # Deterministic chronological ordering per dimension; decoupled from Stater balance
            ordered_evals = sorted(
                target_evals,
                key=lambda e: (_normalize_utc(e.timestamp), e.evaluation_id),
            )
            by_dim: dict[str, list[float]] = {}
            for e in ordered_evals:
                for dim, score in e.scores.items():
                    if (
                        isinstance(score, bool)
                        or not isinstance(score, (int, float))
                        or not math.isfinite(score)
                    ):
                        continue
                    by_dim.setdefault(dim, []).append(float(score))
            return {
                dim: max(0.0, min(100.0, compute_lyapunov_bounded_mean(vals)))
                for dim, vals in by_dim.items()
                if vals
            }

        totals: dict[str, float] = {}
        weight_sums: dict[str, float] = {}

        for e in target_evals:
            if weighted:
                # Non-recursive base peer reputation weight strictly decoupled from Stater balance
                rater_rep = self._get_overall_score_unlocked(
                    e.rater_id,
                    group_id=group_id,
                    latest_per_rater=True,
                    weighted=False,
                )
                clamped = max(0.0, min(100.0, rater_rep))
                w = 1.0 + 0.5 * (clamped / 100.0)
            else:
                w = 1.0

            for dim, score in e.scores.items():
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                    continue
                totals[dim] = totals.get(dim, 0.0) + float(score) * w
                weight_sums[dim] = weight_sums.get(dim, 0.0) + w

        return {dim: totals[dim] / weight_sums[dim] for dim in totals if weight_sums[dim] > 0.0}

    def _get_overall_score_unlocked(
        self,
        target_id: str,
        group_id: str | None = None,
        latest_per_rater: bool = True,
        weighted: bool = False,
        dimension_weights: dict[str, float] | None = None,
        use_lyapunov_bounded: bool = False,
    ) -> float:
        averages = self._get_reputation_unlocked(
            target_id=target_id,
            group_id=group_id,
            latest_per_rater=latest_per_rater,
            weighted=weighted,
            use_lyapunov_bounded=use_lyapunov_bounded,
        )
        if not averages:
            return 0.0

        if dimension_weights:
            w_sum = 0.0
            total = 0.0
            for dim, avg in averages.items():
                w = dimension_weights.get(dim, 0.0)
                if not isinstance(w, bool) and isinstance(w, (int, float)) and math.isfinite(w) and w > 0.0:
                    total += avg * float(w)
                    w_sum += float(w)
            if w_sum > 0.0:
                return total / w_sum

        return sum(averages.values()) / len(averages)

    def get_reputation(
        self,
        target_id: str,
        group_id: str | None = None,
        latest_per_rater: bool = True,
        weighted: bool = False,
        use_lyapunov_bounded: bool = False,
    ) -> dict[str, float]:
        """
        Calculate per-dimension reputation scores for a target node.

        When `latest_per_rater=True` (default), deduplicates by the newest
        evaluation per `(rater_id, target_id, group_id)` to prevent spam flooding.
        When `weighted=True`, applies a bounded peer-reputation factor in `[1.0, 1.5]`
        that is strictly independent of Stater balance.
        When `use_lyapunov_bounded=True`, aggregates each dimension chronologically
        via `compute_lyapunov_bounded_mean(...)` to bound single-round spikes/smears.
        """
        with self._lock:
            return self._get_reputation_unlocked(
                target_id=target_id,
                group_id=group_id,
                latest_per_rater=latest_per_rater,
                weighted=weighted,
                use_lyapunov_bounded=use_lyapunov_bounded,
            )

    def get_overall_score(
        self,
        target_id: str,
        group_id: str | None = None,
        latest_per_rater: bool = True,
        weighted: bool = False,
        dimension_weights: dict[str, float] | None = None,
        use_lyapunov_bounded: bool = False,
    ) -> float:
        """
        Calculate a single overall reputation score (0-100), optionally weighted
        by `dimension_weights` (e.g. `DEFAULT_DIMENSION_WEIGHTS`).
        """
        with self._lock:
            return self._get_overall_score_unlocked(
                target_id=target_id,
                group_id=group_id,
                latest_per_rater=latest_per_rater,
                weighted=weighted,
                dimension_weights=dimension_weights,
                use_lyapunov_bounded=use_lyapunov_bounded,
            )

    def get_group_rankings(
        self,
        node_ids: list[str],
        group_id: str | None = None,
        latest_per_rater: bool = True,
        weighted: bool = False,
        use_lyapunov_bounded: bool = False,
    ) -> list[tuple[str, float]]:
        """
        Rank a list of nodes by overall reputation score descending.
        Strictly decoupled from Stater balance / token holdings.
        """
        with self._lock:
            scores = [
                (
                    nid,
                    self._get_overall_score_unlocked(
                        nid,
                        group_id=group_id,
                        latest_per_rater=latest_per_rater,
                        weighted=weighted,
                        use_lyapunov_bounded=use_lyapunov_bounded,
                    ),
                )
                for nid in node_ids
            ]
        return sorted(scores, key=lambda x: x[1], reverse=True)

    def get_sync_snapshot(self, group_id: str | None = None) -> list[dict[str, Any]]:
        """Return serialized evaluations for group broadcast or reconciliation."""
        with self._lock:
            return [
                e.to_dict()
                for e in self.evaluations
                if group_id is None or e.group_id == group_id
            ]

    def merge_evaluations(
        self,
        eval_list: list[dict[str, Any] | Evaluation],
        crypto_service: Any,
        public_key_resolver: Callable[[str], str | None] | None = None,
        allowed_group_members: set[str] | list[str] | None = None,
    ) -> dict[str, int]:
        """
        Merge a batch of signed evaluations using fail-closed verification.

        Returns counts: `{"accepted": int, "rejected": int, "duplicates": int}`.
        """
        accepted = 0
        rejected = 0
        duplicates = 0

        for item in eval_list:
            expected_pk: str | None = None
            if public_key_resolver is not None:
                if isinstance(item, Evaluation):
                    rater_id = item.rater_id
                elif isinstance(item, dict):
                    rater_id = item.get("rater_id", "")
                else:
                    rejected += 1
                    continue

                if not isinstance(rater_id, str) or not rater_id.strip():
                    rejected += 1
                    continue

                resolved_pk = public_key_resolver(rater_id)
                if not _is_pem_public_key(resolved_pk):
                    rejected += 1
                    continue
                expected_pk = resolved_pk

            ok, reason = self.ingest_signed_evaluation(
                item,
                crypto_service=crypto_service,
                expected_public_key=expected_pk,
                allowed_group_members=allowed_group_members,
            )
            if ok:
                accepted += 1
            elif reason == "duplicate_evaluation_id":
                duplicates += 1
            else:
                rejected += 1

        return {"accepted": accepted, "rejected": rejected, "duplicates": duplicates}

    def save_state(self) -> None:
        if not self.storage_path:
            return

        with self._lock:
            try:
                parent = os.path.dirname(self.storage_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                data = [e.to_dict() for e in self.evaluations]
                with open(self.storage_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.error(f"Failed to save reputation: {e}")

    def load_state(self) -> None:
        if not self.storage_path or not os.path.exists(self.storage_path):
            return

        with self._lock:
            try:
                with open(self.storage_path, encoding="utf-8") as f:
                    data = json.load(f)
                self.evaluations = [Evaluation.from_dict(e) for e in data]
                logger.info(f"Reputation loaded: {len(self.evaluations)} evaluations.")
            except Exception as e:
                logger.error(f"Failed to load reputation: {e}")
