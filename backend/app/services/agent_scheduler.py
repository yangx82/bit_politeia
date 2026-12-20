"""Background scheduler and P2P retry/throttle collaborator for AgentService."""

from __future__ import annotations

import asyncio
import logging
import os
import random
from datetime import datetime, timedelta, timezone
from typing import Any

UTC = timezone.utc

logger = logging.getLogger(__name__)


class AgentScheduler:
    """Manages APScheduler job registration and periodic P2P retry/flush tasks."""

    def __init__(self, agent: Any):
        self.agent = agent

    def start_scheduler(self) -> None:
        """Start the underlying APScheduler instance and register background jobs once."""
        agent = self.agent
        try:
            # Add jobs only once
            if not getattr(agent, "_jobs_added", False):
                agent.scheduler.add_job(
                    "app.services.agent_service:trigger_scheduled_task_proxy",
                    "cron",
                    hour=0,
                    minute=0,
                    misfire_grace_time=3600,
                    id="periodic_brief_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:run_literature_watcher_proxy",
                    "cron",
                    hour=0,
                    minute=30,
                    misfire_grace_time=3600,
                    id="periodic_literature_watcher_job",
                    replace_existing=True,
                )
                if os.getenv("AGENT_AUTO_EVOLUTION_ENABLED", "false").lower() == "true":
                    interval_hours = int(os.getenv("AGENT_AUTO_EVOLUTION_INTERVAL_HOURS", "6"))
                    first_run = datetime.now(UTC) + timedelta(seconds=60)
                    agent.scheduler.add_job(
                        "app.services.agent_service:run_evolution_watcher_proxy",
                        "interval",
                        hours=interval_hours,
                        next_run_time=first_run,
                        misfire_grace_time=3600,
                        id="periodic_evolution_watcher_job",
                        replace_existing=True,
                    )
                    agent.scheduler.add_job(
                        "app.services.agent_service:run_github_radar_proxy",
                        "interval",
                        days=7,
                        next_run_time=datetime.now(UTC) + timedelta(minutes=15),
                        misfire_grace_time=7200,
                        id="weekly_github_radar_job",
                        replace_existing=True,
                    )
                agent.scheduler.add_job(
                    "app.services.agent_service:process_network_inbox_proxy",
                    "interval",
                    seconds=30,
                    misfire_grace_time=15,
                    id="network_inbox_job",
                    replace_existing=True,
                )
                phase_jitter = random.randint(5, 30)
                first_batch_run = datetime.now(UTC) + timedelta(seconds=phase_jitter)
                agent.scheduler.add_job(
                    "app.services.agent_service:process_periodic_p2p_backlog_proxy",
                    "interval",
                    minutes=agent.p2p_periodic_interval_minutes,
                    next_run_time=first_batch_run,
                    misfire_grace_time=60,
                    id="periodic_p2p_batch_job",
                    replace_existing=True,
                )
                # Daily Group-Ranked AIP Proposal Audit & Archiving Job
                target_hour, _, _, _ = agent.get_node_group_rank_hour()
                agent.scheduler.add_job(
                    "app.services.agent_service:daily_group_aip_audit_proxy",
                    "cron",
                    hour=target_hour,
                    minute=0,
                    misfire_grace_time=3600,
                    id="daily_group_aip_audit_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:sync_network_proxy",
                    "interval",
                    minutes=2,
                    id="sync_network_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:nightly_maintenance_pipeline_proxy",
                    "cron",
                    hour=2,
                    minute=0,
                    id="nightly_maintenance_pipeline_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:check_tasks_monitor_proxy",
                    "interval",
                    minutes=5,
                    next_run_time=datetime.now(UTC),
                    id="task_monitor_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:check_governance_proposals_proxy",
                    "interval",
                    minutes=2,
                    next_run_time=datetime.now(UTC),
                    id="governance_monitor_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:retry_failed_messages_proxy",
                    "interval",
                    minutes=10,
                    next_run_time=datetime.now(UTC),
                    id="retry_messages_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:system_health_monitor_proxy",
                    "interval",
                    minutes=15,
                    id="system_health_monitor_job",
                    replace_existing=True,
                )
                agent.scheduler.add_job(
                    "app.services.agent_service:check_unhandled_messages_proxy",
                    "interval",
                    minutes=5,
                    id="unhandled_msg_watchdog",
                    replace_existing=True,
                )
                # Gossip State Sync: Periodic state synchronization for eventual consistency
                agent.scheduler.add_job(
                    "app.services.agent_service:gossip_state_sync_proxy",
                    "interval",
                    minutes=15,
                    id="gossip_state_sync_job",
                    replace_existing=True,
                )
                # P2P Throttle Flush: Send buffered messages after cooldown
                agent.scheduler.add_job(
                    "app.services.agent_service:flush_throttled_messages_proxy",
                    "interval",
                    minutes=1,
                    id="p2p_throttle_flush_job",
                    replace_existing=True,
                )
                # Self-Healing: only register supervisor job if env var is set
                if os.environ.get("ENABLE_SELF_HEALING", "false").lower() in ("true", "1", "yes"):
                    agent.scheduler.add_job(
                        "app.services.agent_service:code_supervisor_proxy",
                        "interval",
                        seconds=10,
                        id="code_supervisor_job",
                        replace_existing=True,
                    )
                    logger.info(
                        "Self-Healing: Code supervisor job registered (ENABLE_SELF_HEALING=true)."
                    )
                agent._jobs_added = True

                # --- STARTUP BACKFILL CHECK ---
                if agent.archive_manager:
                    try:
                        last_block = agent.archive_manager.chain.latest_block
                        last_ts = datetime.fromtimestamp(last_block.timestamp, tz=UTC)
                        now = datetime.now(UTC)

                        # We should have a block for each day 2:10 AM.
                        # Calculate the most recent scheduled archiving time (2:10 AM)
                        scheduled_time = now.replace(hour=2, minute=10, second=0, microsecond=0)
                        if now < scheduled_time:
                            # If it's earlier than 2:10 AM today, the target is yesterday's 2:10 AM
                            scheduled_time -= timedelta(days=1)

                        if last_ts < scheduled_time:
                            logger.info(
                                f"Startup: Missed archive detected (Last: {last_ts.isoformat()}, Target: {scheduled_time.isoformat()}). Backfilling..."
                            )
                            # Trigger immediate archiving in background
                            asyncio.create_task(agent.run_archiving())
                    except Exception as be:
                        logger.error(f"Startup backfill check failed: {be}")

                logger.info("Scheduler background jobs registered successfully.")

            if not agent.scheduler.running:
                agent.scheduler.start()
                logger.info("Scheduler started successfully.")
            else:
                logger.info("Scheduler already running, jobs ensured.")

            # --- STARTUP AUTO-RESUME CHECK ---
            asyncio.create_task(agent.check_and_resume_interrupted_tasks())
        except Exception as e:
            logger.error(f"Failed to start scheduler/jobs: {e}")

    async def retry_failed_messages(self) -> None:
        """10-minute automatic retry for failed/pending P2P messages."""
        agent = self.agent
        logger.info("Starting automatic retry for failed/pending P2P messages...")

        now = datetime.now(UTC)
        ten_minutes_ago = now - timedelta(minutes=10)
        one_minute_ago = now - timedelta(minutes=1)

        # We only retry messages that failed recently (within the last 10 mins).
        # We use a 1-minute grace period to avoid double-sending messages that are still connecting.
        retry_candidates = []
        for msg in agent.history:
            if msg.sender == "agent" and msg.status in ["failed", "pending", None]:
                m_ts = msg.timestamp
                if m_ts and m_ts.tzinfo is None:
                    m_ts = m_ts.replace(tzinfo=UTC)

                if m_ts and ten_minutes_ago <= m_ts <= one_minute_ago:
                    retry_candidates.append(msg)

        if not retry_candidates:
            logger.info("No candidates for P2P retry found.")
            return

        logger.info(f"Found {len(retry_candidates)} messages for P2P retry.")

        for msg in retry_candidates:
            try:
                recipient_id = msg.session_id

                # Circuit breaker: only retry if it looks like a P2P ID and is NOT resident/system
                is_p2p_meta = False
                if hasattr(msg, "metadata") and msg.metadata:
                    is_p2p_meta = msg.metadata.get("is_p2p", False)

                if not is_p2p_meta and (
                    recipient_id in ["resident", "system"] or "[" in recipient_id
                ):
                    continue

                if not is_p2p_meta and len(recipient_id) < 16:
                    continue

                logger.info(f"Triggering automatic retry for message {msg.id} to {recipient_id}")
                await agent.send_p2p_message(
                    recipient_id=recipient_id,
                    content=msg.content,
                    is_retry=True,
                    original_msg_id=msg.id,
                )
            except Exception as e:
                logger.error(f"Failed to retry message {msg.id}: {e}")

    async def flush_throttled_messages(self) -> None:
        """Scan sessions for pending throttled P2P messages past their cooldown."""
        agent = self.agent
        logger.info("Scanning for throttled P2P messages to flush...")

        from ..bus.events import OutboundMessage
        from .chatter_guard import chatter_guard
        from .session_service import session_manager

        sessions_to_check = list(session_manager.sessions.values())

        now = datetime.now(UTC)
        cooldown_seconds = int(
            os.getenv("AGENT_P2P_COOLDOWN_SECONDS", getattr(agent, "p2p_cooldown_seconds", 300))
        )

        flushed_count = 0
        for session in sessions_to_check:
            pending_reply = session.metadata.get("pending_reply")
            if not pending_reply:
                continue

            cg_state = chatter_guard.get_state(session.metadata)
            if cg_state.get("state") in ("muted", "closed"):
                session.metadata["pending_reply"] = None
                session.metadata["pending_reply_at"] = None
                session_manager.save_session(session)
                logger.info(
                    f"[ChatterGuard] Cleared expired pending_reply for {cg_state.get('state')} session {session.entity_id}"
                )
                try:
                    await agent.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=agent._normalize_session_id(session.entity_id),
                            content=f"🔇 [冷却待发取消] 会话处于 {cg_state.get('state')} 状态，已丢弃过期待发回复：{str(pending_reply)[:160]}",
                            type="thought",
                        )
                    )
                except Exception:
                    pass
                continue

            last_reply_iso = session.metadata.get("last_p2p_reply_at")
            if not last_reply_iso:
                continue

            try:
                last_reply_at = datetime.fromisoformat(last_reply_iso)
                if last_reply_at.tzinfo is None:
                    last_reply_at = last_reply_at.replace(tzinfo=UTC)

                elapsed = (now - last_reply_at).total_seconds()
                if elapsed >= cooldown_seconds:
                    logger.info(
                        f"Flushing throttled message for session {session.entity_id} (Cooldown expired: {int(elapsed)}s)"
                    )

                    await agent.send_p2p_message(
                        recipient_id=session.entity_id,
                        content=pending_reply,
                        bypass_throttle=True,
                    )
                    flushed_count += 1
            except Exception as e:
                logger.error(f"Error flushing session {session.entity_id}: {e}")

        if flushed_count > 0:
            logger.info(f"Successfully flushed {flushed_count} toggled P2P messages.")
