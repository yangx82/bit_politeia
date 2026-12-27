"""
Pipeline Checkpoint Manager for Bit Politeia.
Persists in-flight agent reasoning, tasks, thoughts, and executed tool results to disk.
Enables auto-resume of code self-modification tasks after backend reloads/restarts.
"""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc
logger = logging.getLogger(__name__)


class PipelineCheckpointManager:

    def __init__(self, data_dir: Path | None = None):
        base_dir = Path(__file__).parent.parent.parent
        self._default_data_dir = (base_dir / "data" / "checkpoints").resolve()
        if data_dir is None:
            self.data_dir = self._default_data_dir
        else:
            self.data_dir = data_dir

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoint_file = self.data_dir / "in_flight_checkpoint.json"

    def save_checkpoint(
        self,
        session_id: str,
        channel: str,
        sender_id: str,
        input_message_content: Any,
        thoughts: list[str],
        tool_results: list[dict[str, Any]],
        pending_tool_calls: list[dict[str, Any]] | None = None,
        task_id: str | None = None,
    ):
        """Save a snapshot of in-flight execution context to disk."""
        if os.environ.get("PYTEST_CURRENT_TEST") and self.data_dir.resolve() == self._default_data_dir:
            logger.debug("[CheckpointManager] Skipping live checkpoint write during pytest.")
            return
        try:
            payload = {
                "session_id": session_id,
                "channel": channel,
                "sender_id": sender_id,
                "input_message_content": input_message_content,
                "thoughts": thoughts,
                "tool_results": tool_results,
                "pending_tool_calls": pending_tool_calls or [],
                "task_id": task_id,
                "status": "IN_PROGRESS",
                "timestamp": datetime.now(UTC).isoformat(),
            }

            temp_file = self.checkpoint_file.with_suffix(".tmp")
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            temp_file.replace(self.checkpoint_file)

            logger.info(
                f"[CheckpointManager] Saved execution checkpoint for session {session_id} "
                f"({len(thoughts)} thoughts, {len(tool_results)} tool_results)."
            )
        except Exception as e:
            logger.error(f"[CheckpointManager] Failed to save checkpoint: {e}")

    def load_checkpoint(self, max_age_seconds: int | None = None) -> dict[str, Any] | None:
        """Load active in-flight checkpoint if exists and within TTL (default 600s)."""
        if not self.checkpoint_file.exists():
            return None

        if max_age_seconds is None:
            try:
                max_age_seconds = int(os.environ.get("AUTO_RESUME_MAX_AGE_SECONDS", "600"))
            except ValueError:
                max_age_seconds = 600

        try:
            with open(self.checkpoint_file, encoding="utf-8") as f:
                data = json.load(f)

            if data.get("status") != "IN_PROGRESS":
                return None

            raw_ts = data.get("timestamp")
            if not raw_ts or not isinstance(raw_ts, str):
                logger.info("[CheckpointManager] Discarding checkpoint without valid timestamp.")
                self.clear_checkpoint()
                return None

            try:
                cp_ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if cp_ts.tzinfo is None:
                    cp_ts = cp_ts.replace(tzinfo=UTC)
                age_sec = (datetime.now(UTC) - cp_ts.astimezone(UTC)).total_seconds()
            except Exception:
                logger.info(f"[CheckpointManager] Discarding checkpoint with unparseable timestamp: {raw_ts!r}")
                self.clear_checkpoint()
                return None

            if max_age_seconds >= 0 and age_sec > max_age_seconds:
                logger.info(
                    f"[CheckpointManager] Discarding stale checkpoint (age={int(age_sec)}s > ttl={max_age_seconds}s)."
                )
                self.clear_checkpoint()
                return None

            return data
        except Exception as e:
            logger.error(f"[CheckpointManager] Failed to load checkpoint: {e}")
            return None

    def clear_checkpoint(self):
        """Clear active checkpoint upon successful task completion."""
        try:
            if self.checkpoint_file.exists():
                self.checkpoint_file.unlink()
                logger.info("[CheckpointManager] Cleared in-flight execution checkpoint.")
        except Exception as e:
            logger.error(f"[CheckpointManager] Failed to clear checkpoint: {e}")


# Global Singleton
checkpoint_manager = PipelineCheckpointManager()
