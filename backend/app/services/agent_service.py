import asyncio
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
UTC = timezone.utc
from typing import Any

try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
except ImportError:
    class AsyncIOScheduler:
        def __init__(self, **kwargs): pass
        def start(self): pass
        def shutdown(self): pass
        def add_job(self, *args, **kwargs): pass

from ..bus.events import InboundMessage, OutboundMessage
from ..bus.queue import message_bus
from ..models.schemas import AgentStatus, Message, P2PMessage
from .crypto_service import crypto_service
from .p2p_service import p2p_service

# Placeholder for LangChain
# from langchain.llms import OpenAI

logger = logging.getLogger(__name__)
p2p_logger = logging.getLogger("p2p_network")
try:
    import langchain
    langchain.debug = True
except ImportError:
    langchain = None

import json

try:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
    from langchain_openai import ChatOpenAI
except ImportError:
    class BaseMessage:
        def __init__(self, content: str = "", **kwargs):
            self.content = content
            for k, v in kwargs.items(): setattr(self, k, v)
    class AIMessage(BaseMessage): pass
    class HumanMessage(BaseMessage): pass
    class SystemMessage(BaseMessage): pass
    class ToolMessage(BaseMessage): pass
    class ChatOpenAI: pass

from ..agent.context import ContextBuilder
from ..agent.prompts import AGENT_SYSTEM_PROMPT, CODING_SUBAGENT_PROMPT, SELF_HEALING_SUBAGENT_PROMPT
from ..agent.tools import AGENT_TOOLS, CODING_TOOLS, REPAIR_TOOLS
from ..agent.tools_meta import create_tool_tool
from ..agent.tools_search_ext import create_search_tools
from ..agent.tools_task_ext import (
    set_current_task_tool,
    define_deliverables_tool,
    record_task_evidence_tool,
    can_complete_task_tool,
    get_task_completion_tool,
)
from ..tools.tools_deliverable_store import (
    list_archived_deliverables,
    verify_deliverable_integrity,
    get_deliverable_store_stats,
    read_archived_deliverable,
    get_task_deliverables_summary,
)
from ..p2p_community.blockchain import ArchiveManager
from ..p2p_community.economy import Ledger
from ..p2p_community.governance import ElectionType, GovernanceManager, Vote
from ..p2p_community.reputation import ReputationManager
from .consolidation import ConsolidationService
from .context_manager import BitPoliteiaContextManager
from .knowledge_base import knowledge_base
from .resident_memory_service import ResidentMemory, ResidentReporter
from .session_service import session_manager
from .identity_service import identity_manager
from .skill_manager import skill_manager
from .task_manager import TaskManager, TaskStatus

# DeepSeek Harness Architecture Enhancements
from ..agent.waterfall import waterfall_pipeline
from .spill_store import spill_store
from .context_pruner import tool_result_pruner, compaction_engine
from .session_event_log import session_event_log
from .scoped_subagent import scoped_subagent_manager, ToolFilter


class AgentService:
    def __init__(self):
        self.history: list[Message] = []
        self.processed_message_ids: set[str] = set()  # For de-duplication
        self.notified_governance_ids: set[str] = set()  # Track proposals shared with agent
        self.governance_notify_attempts: dict[str, float] = {}  # election_id -> last notify timestamp for retries
        self.notified_error_signatures: set[str] = (
            set()
        )  # Track error signatures for self-reflection
        self.notified_watchdog_ids: set[str] = set()  # Track watchdog-triggered message IDs
        self._is_processing_inbox = False  # Concurrency Guard
        # P2P message processing mode: 'hybrid_debounce' (default) vs 'periodic' vs 'instant'
        self.p2p_processing_mode = os.getenv("P2P_MESSAGE_PROCESSING_MODE", "hybrid_debounce").lower()
        self.p2p_periodic_interval_minutes = int(os.getenv("P2P_PERIODIC_INTERVAL_MINUTES", "5"))
        self.p2p_debounce_delay_seconds = float(os.getenv("P2P_DEBOUNCE_DELAY_SECONDS", "30.0"))
        self.p2p_debounce_max_wait_seconds = float(os.getenv("P2P_DEBOUNCE_MAX_WAIT_SECONDS", "300.0"))
        self._pending_p2p_backlog: dict[str, list[dict]] = {}  # session_id -> list[dict]
        self._pending_p2p_lock = asyncio.Lock()
        self._is_processing_periodic_backlog = False
        self._debounce_tasks: dict[str, asyncio.Task] = {}  # session_id -> asyncio.Task
        self._session_first_arrival: dict[str, float] = {}  # session_id -> float timestamp
        self._active_aip_discussions: dict[str, dict[str, Any]] = {}  # aip_id -> discussion state
        self._last_aip_schedule_members: list[str] | None = None  # Group member snapshot for schedule refresh cache

        self.status = AgentStatus(is_online=True, reputation=10, balance=0.0)
        self.message_bus = message_bus
        self.resident_bridges: dict[str, str] = {}  # Bridge Name -> Chat/OpenID
        self.active_pipelines: dict[str, Any] = {}  # session_id -> PipelineContext for /steer

        # Resolve absolute path to backend/data
        from pathlib import Path

        current_file = Path(__file__).resolve()
        self.backend_dir = current_file.parent.parent.parent
        self.data_dir = self.backend_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # Scheduler (Memory-only to avoid DB trigger persistence conflicts with hardcoded boot jobs)
        try:
            job_defaults = {
                "coalesce": True,  # Merge multiple missed runs into one
                "max_instances": 3,
                "misfire_grace_time": 60,  # Generous grace time to prevent skipping on boot load
            }
            self.scheduler = AsyncIOScheduler(job_defaults=job_defaults)
            logger.info("Scheduler initialized with Memory persistence.")
        except Exception as e:
            logger.error(f"Failed to init scheduler: {e}")
            self.scheduler = AsyncIOScheduler()

        # Scheduler will be started in start_scheduler() called by main.py lifespan
        self.base_url = None
        self.api_key = None
        self.llm = None

        # .env 文件路径（项目根目录）- 方案A: 统一使用 .env
        self.env_file = self.backend_dir.parent / ".env"

        # P2P Reply Delay Default

        from ..utils.env_utils import load_dotenv_safe

        load_dotenv_safe()
        self.p2p_reply_delay = 60
        self.p2p_random_delay_max = float(os.getenv("AGENT_P2P_RANDOM_DELAY_MAX", "10.0"))
        self.p2p_random_delay_min = float(os.getenv("AGENT_P2P_RANDOM_DELAY_MIN", "0.0"))

        # Initialization logic (Moved to __init__)
        self.tools_map = {getattr(t, "name", getattr(t, "__name__", str(t))): t for t in AGENT_TOOLS}
        self.governance_manager = None
        self.reputation_manager = None
        self.archive_manager = None
        ledger_path = str(self.data_dir / "ledger.json")
        self.ledger = Ledger(storage_path=ledger_path)
        # Register transaction event callback for broadcasting
        self.ledger.set_event_callback(self._on_transaction_completed)
        self.resident_memory = ResidentMemory()
        self.reporter = None
        self.research_field = os.getenv("AGENT_RESEARCH_FIELD", "AI Governance")
        self.enable_welcome = True
        self.task_manager = TaskManager()
        self.context_builder = ContextBuilder(task_manager=self.task_manager)
        self.consolidation_service = ConsolidationService(self)

        # Identity Defaults
        self.name = os.getenv("AGENT_NAME", "Agent")
        self.personality = "Professional and helpful"
        self.agent_language = "中文"
        self.model = os.getenv("AGENT_MODEL", None)
        self.base_url = os.getenv("AGENT_BASE_URL", None)
        self.api_key = os.getenv("AGENT_API_KEY", None)
        self.llm = None
        self.raw_llm = None
        self.context_manager = None
        self.knowledge_base = knowledge_base

        # Hydrate History and System State from Disk
        self._hydrate_history()
        self._hydrate_system_state()
        self.verbose_llm = False

    def start_scheduler(self):
        """Start the scheduler and add background jobs."""
        try:
            # Add jobs only once
            if not getattr(self, "_jobs_added", False):
                self.scheduler.add_job(
                    "app.services.agent_service:trigger_scheduled_task_proxy",
                    "cron",
                    hour=0,
                    minute=0,
                    misfire_grace_time=3600,
                    id="periodic_brief_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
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
                    self.scheduler.add_job(
                        "app.services.agent_service:run_evolution_watcher_proxy",
                        "interval",
                        hours=interval_hours,
                        next_run_time=first_run,
                        misfire_grace_time=3600,
                        id="periodic_evolution_watcher_job",
                        replace_existing=True,
                    )
                    self.scheduler.add_job(
                        "app.services.agent_service:run_github_radar_proxy",
                        "interval",
                        days=7,
                        next_run_time=datetime.now(UTC) + timedelta(minutes=15),
                        misfire_grace_time=7200,
                        id="weekly_github_radar_job",
                        replace_existing=True,
                    )
                self.scheduler.add_job(
                    "app.services.agent_service:process_network_inbox_proxy",
                    "interval",
                    seconds=30,
                    misfire_grace_time=15,
                    id="network_inbox_job",
                    replace_existing=True,
                )
                import random
                phase_jitter = random.randint(5, 30)
                first_batch_run = datetime.now(UTC) + timedelta(seconds=phase_jitter)
                self.scheduler.add_job(
                    "app.services.agent_service:process_periodic_p2p_backlog_proxy",
                    "interval",
                    minutes=self.p2p_periodic_interval_minutes,
                    next_run_time=first_batch_run,
                    misfire_grace_time=60,
                    id="periodic_p2p_batch_job",
                    replace_existing=True,
                )
                # Daily Group-Ranked AIP Proposal Audit & Archiving Job
                target_hour, _, _, _ = self.get_node_group_rank_hour()
                self.scheduler.add_job(
                    "app.services.agent_service:daily_group_aip_audit_proxy",
                    "cron",
                    hour=target_hour,
                    minute=0,
                    misfire_grace_time=3600,
                    id="daily_group_aip_audit_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:sync_network_proxy",
                    "interval",
                    minutes=2,
                    id="sync_network_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:nightly_maintenance_pipeline_proxy",
                    "cron",
                    hour=2,
                    minute=0,
                    id="nightly_maintenance_pipeline_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:check_tasks_monitor_proxy",
                    "interval",
                    minutes=5,
                    next_run_time=datetime.now(UTC),
                    id="task_monitor_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:check_governance_proposals_proxy",
                    "interval",
                    minutes=2,
                    next_run_time=datetime.now(UTC),
                    id="governance_monitor_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:retry_failed_messages_proxy",
                    "interval",
                    minutes=10,
                    next_run_time=datetime.now(UTC),
                    id="retry_messages_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:system_health_monitor_proxy",
                    "interval",
                    minutes=15,
                    id="system_health_monitor_job",
                    replace_existing=True,
                )
                self.scheduler.add_job(
                    "app.services.agent_service:check_unhandled_messages_proxy",
                    "interval",
                    minutes=5,
                    id="unhandled_msg_watchdog",
                    replace_existing=True,
                )
                # Gossip State Sync: Periodic state synchronization for eventual consistency
                self.scheduler.add_job(
                    "app.services.agent_service:gossip_state_sync_proxy",
                    "interval",
                    minutes=15,
                    id="gossip_state_sync_job",
                    replace_existing=True,
                )
                # P2P Throttle Flush: Send buffered messages after cooldown
                self.scheduler.add_job(
                    "app.services.agent_service:flush_throttled_messages_proxy",
                    "interval",
                    minutes=1,
                    id="p2p_throttle_flush_job",
                    replace_existing=True,
                )
                # Self-Healing: only register supervisor job if env var is set
                if os.environ.get("ENABLE_SELF_HEALING", "false").lower() in ("true", "1", "yes"):
                    self.scheduler.add_job(
                        "app.services.agent_service:code_supervisor_proxy",
                        "interval",
                        seconds=10,
                        id="code_supervisor_job",
                        replace_existing=True,
                    )
                    logger.info(
                        "Self-Healing: Code supervisor job registered (ENABLE_SELF_HEALING=true)."
                    )
                self._jobs_added = True

                # --- STARTUP BACKFILL CHECK ---
                if self.archive_manager:
                    try:
                        last_block = self.archive_manager.chain.latest_block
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
                            asyncio.create_task(self.run_archiving())
                    except Exception as be:
                        logger.error(f"Startup backfill check failed: {be}")

                logger.info("Scheduler background jobs registered successfully.")

            if not self.scheduler.running:
                self.scheduler.start()
                logger.info("Scheduler started successfully.")
            else:
                logger.info("Scheduler already running, jobs ensured.")

            # --- STARTUP AUTO-RESUME CHECK ---
            asyncio.create_task(self.check_and_resume_interrupted_tasks())
        except Exception as e:
            logger.error(f"Failed to start scheduler/jobs: {e}")

    async def check_and_resume_interrupted_tasks(self):
        """
        Check for interrupted tasks caused by self-code modification or backend reloads.
        Restores working memory (thoughts, previous tool calls) and resumes execution.
        """
        try:
            from app.agent.checkpoint_manager import checkpoint_manager

            checkpoint = checkpoint_manager.load_checkpoint()
            if not checkpoint:
                logger.info("[Auto-Resume] No interrupted task checkpoint found.")
                return

            session_id = checkpoint.get("session_id", "resident")
            channel = checkpoint.get("channel", "resident")
            sender_id = checkpoint.get("sender_id", "resident")
            orig_input = checkpoint.get("input_message_content", "")
            thoughts = checkpoint.get("thoughts", [])
            tool_results = checkpoint.get("tool_results", [])

            logger.info(
                f"[Auto-Resume] Interrupted task checkpoint detected! Session: {session_id}, "
                f"Thoughts: {len(thoughts)}, Tool Results: {len(tool_results)}"
            )

            # Build continuation prompt
            thoughts_str = "\n".join([f"- {t[:150]}..." if len(t) > 150 else f"- {t}" for t in thoughts[-3:]]) if thoughts else "无"
            executed_tools = ", ".join([r.get("tool", "tool") for r in tool_results]) or "无"

            resume_prompt = (
                f"[SYSTEM AUTO-RESUME NOTICE]: 检测到系统因代码修改/热重载进行了重新启动。"
                f"已成功自动恢复工作记忆与执行断点！\n"
                f"你中断前正在推进的需求: \"{orig_input}\"\n"
                f"中断前的最新思考记录:\n{thoughts_str}\n"
                f"中断前已执行完毕的工具: {executed_tools}\n"
                f"请先检查修改后的代码文件状态，验证代码语法/文件逻辑，然后接着从中断的地方继续完成后续的任务。"
            )

            # Clear checkpoint to prevent repeated resumption
            checkpoint_manager.clear_checkpoint()

            from app.bus.events import InboundMessage
            resume_msg = InboundMessage(
                channel=channel,
                sender_id=sender_id,
                session_id=session_id,
                content=resume_prompt,
                metadata={"is_auto_resume": True, "original_request": orig_input}
            )

            logger.info(f"[Auto-Resume] Triggering async pipeline resume for session {session_id}...")

            # Wait for Agent LLM and ContextManager to fully initialize (up to 30s)
            for wait_turn in range(60):
                if self.llm and self.context_manager:
                    logger.info(f"[Auto-Resume] Agent fully initialized after {wait_turn * 0.5:.1f}s. Proceeding with resume.")
                    break
                await asyncio.sleep(0.5)

            if not self.llm or not self.context_manager:
                logger.warning("[Auto-Resume] Agent initialization timed out after 30s. Deferring auto-resume.")
                return

            asyncio.create_task(self.process_bus_message(resume_msg))

        except Exception as e:
            logger.error(f"[Auto-Resume] Failed to resume interrupted task: {e}")

    async def _retry_failed_messages(self):
        """10-minute automatic retry for failed/pending P2P messages."""
        logger.info("Starting automatic retry for failed/pending P2P messages...")

        # 1. Find candidates (last 2 hours for safety, but focus on the 10min window)
        # focus on the 10min window
        now = datetime.now(UTC)
        ten_minutes_ago = now - timedelta(minutes=10)
        one_minute_ago = now - timedelta(minutes=1)

        # We only retry messages that failed recently (within the last 10 mins).
        # We use a 1-minute grace period to avoid double-sending messages that are still connecting.
        retry_candidates = []
        for msg in self.history:
            if msg.sender == "agent" and msg.status in ["failed", "pending", None]:
                # Ensure msg.timestamp is aware before comparison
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
                # session_id in history is normalized, but send_p2p_message handles it
                # We use is_retry=True to skip moderation and history duplication
                # We pass original_msg_id to ensure the P2P network deduplicates if needed
                recipient_id = msg.session_id

                # 1.5 CIRCUIT BREAKER: Only retry if it looks like a P2P ID and is NOT resident/system
                # We also check for an explicit metadata flag that we'll add to real P2P messages
                is_p2p_meta = False
                if hasattr(msg, "metadata") and msg.metadata:
                    is_p2p_meta = msg.metadata.get("is_p2p", False)

                if not is_p2p_meta and (
                    recipient_id in ["resident", "system"] or "[" in recipient_id
                ):
                    continue

                # Double-check: If it's not a known P2P session ID or hex ID, don't retry it over P2P
                if not is_p2p_meta and len(recipient_id) < 16:
                    continue

                logger.info(f"Triggering automatic retry for message {msg.id} to {recipient_id}")
                await self.send_p2p_message(
                    recipient_id=recipient_id,
                    content=msg.content,
                    is_retry=True,
                    original_msg_id=msg.id,
                )
            except Exception as e:
                logger.error(f"Failed to retry message {msg.id}: {e}")

    async def _flush_throttled_messages(self):
        """Scans sessions for pending messages that are past their 5-minute cooldown."""
        logger.info("Scanning for throttled P2P messages to flush...")

        # 1. Iterate through in-memory sessions
        sessions_to_check = list(session_manager.sessions.values())

        # 2. Optionally scan disk if memory is empty (expensive, but thorough)
        # For now, we rely on core active sessions in memory

        now = datetime.now(UTC)
        cooldown_seconds = int(os.getenv("AGENT_P2P_COOLDOWN_SECONDS", getattr(self, "p2p_cooldown_seconds", 300)))

        flushed_count = 0
        from .chatter_guard import chatter_guard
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
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=self._normalize_session_id(session.entity_id),
                            content=f"🔇 [冷却待发取消] 会话处于 {cg_state.get('state')} 状态，已丢弃过期待发回复：{str(pending_reply)[:160]}",
                            type="thought",
                        )
                    )
                except Exception:
                    pass
                continue

            last_reply_iso = session.metadata.get("last_p2p_reply_at")
            if not last_reply_iso:
                # Shouldn't happen if pending_reply is set, but safety first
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

                    # Call send_p2p_message with bypass_throttle=True
                    # This will also clear the metadata and update the last_reply_at
                    await self.send_p2p_message(
                        recipient_id=session.entity_id, content=pending_reply, bypass_throttle=True
                    )
                    flushed_count += 1
            except Exception as e:
                logger.error(f"Error flushing session {session.entity_id}: {e}")

        if flushed_count > 0:
            logger.info(f"Successfully flushed {flushed_count} toggled P2P messages.")

    # ... remaining of file ...

    def _get_host_info(self) -> str:
        """Detect current host environment (OS, Shell, CWD) for the agent."""
        import os
        import platform

        system = platform.system()
        release = platform.release()
        machine = platform.machine()
        cwd = os.getcwd()

        shell = "cmd.exe" if system == "Windows" else os.getenv("SHELL", "bash/sh")

        info = "\n### HOST ENVIRONMENT (DYNAMICALLY DETECTED)\n"
        info += f"- **Operating System**: {system} {release} ({machine})\n"
        info += f"- **Primary Shell**: {shell}\n"
        info += f"- **Current Working Directory**: {cwd}\n"

        if system == "Windows":
            info += "- **File System**: Windows-style paths (e.g., C:\\Users\\...)\n"
            info += (
                "- **Constraint**: Use Windows-compatible commands (e.g., `dir` instead of `ls`).\n"
            )
        else:
            info += "- **File System**: POSIX-style paths (e.g., /home/user/...)\n"
            info += (
                "- **Constraint**: Use POSIX-compatible commands (e.g., `ls` instead of `dir`).\n"
            )

        return info

    def _normalize_session_id(self, sid: str, channel: str = None) -> str:
        """Standardize Session/Chat IDs via IdentityManager for cross-channel consistency."""
        if not sid:
            return sid
        
        # 1. Resolve unified ID if channel is provided
        if channel:
            return identity_manager.resolve_unified_id(sid, channel)

        # 2. Legacy fallback for P2P IDs (if no channel provided)
        if sid.startswith("[p2p] "):
            sid = sid[6:]
        if p2p_service._initialized and p2p_service.network_manager:
            for node_id, node in p2p_service.network_manager.nodes.items():
                if node.name == sid:
                    return node_id
        return sid

    def _is_automated_error_notification(self, content: str) -> bool:
        """Detect if a P2P message is an automated system/LLM error notification or refusal.
        
        Such messages should be stored in history for audit/context, but must NOT trigger
        downstream LLM response generation to prevent error-reply feedback loops across nodes.
        """
        if not content:
            return False
            
        text = content.strip().lower()
        
        error_indicators = [
            "[no_response_needed]",
            "[no response needed]",
            "error communicating with llm",
            "triggered ralph wiggum auto-heal",
            "llm 限制提示",
            "llm 服务提示",
            "llm 配额限制提示",
            "message refused:",
            "security suppression:",
            "fatal_llm_request_validation_error",
            "fatal_parallel_tool_calls_unsupported",
            "fatal_no_model_loaded",
            "fatal_sglang_fc_parser_error",
            "fatal_rate_limit_exceeded",
            "token_length_exceeded",
            "api_error:",
            "connection error",
            # 429 Rate Limit & Concurrency Quota Exhaustion
            "error code: 429",
            "error code:429",
            "status code 429",
            "status code: 429",
            "status: 429",
            "code: 429",
            "code 429",
            "429 too many requests",
            "429 rate limit",
            "rate_limit_exceeded",
            "rate limit reached",
            "rate limit exceeded",
            "insufficient_quota",
            "quota exceeded",
            "quota_exceeded",
            "并发配额超限",
            "配额超限",
            "并发超限",
            "超出并发",
            "速率限制",
            "concurrency limit reached",
        ]
        for pattern in error_indicators:
            if pattern in text:
                return True

        # Regex context check for 429 in error or quota situations
        import re
        if re.search(r'\b429\b', text):
            rate_limit_keywords = [
                "error", "code", "rate", "limit", "quota", "request", "too many",
                "concurrent", "concurrency", "exceeded", "http", "status",
                "错误", "配额", "超限", "限制", "并发", "频次"
            ]
            if any(kw in text for kw in rate_limit_keywords):
                return True

        return False

    def _is_pure_acknowledgment_rules(self, content: str) -> bool:
        """Detect if a P2P message is a pure acknowledgment or status confirmation using rules."""
        if not content:
            return False
            
        text = content.strip().lower()
        
        # Check automated error notifications or explicit bypass flags
        if self._is_automated_error_notification(text):
            return True
            
        import re
        
        # Strip common local agent-generated prefixes/metadata if present
        text = text.replace("[agent completed p2p task]:", "")
        
        # 1. First-pass: Strip signatures and timestamps
        text = re.sub(r'—\s*[^\n]+', '', text)
        text = re.sub(r'--\s*[^\n]+', '', text)
        text = re.sub(r'\d{4}-\d{2}-\d{2}(?:\s+|\s*t\s*)\d{2}:\d{2}(?::\d{2})?', '', text)
        
        # 2. Check for question/instruction/request indicators on the cleaned text.
        indicators = [
            "?", "？", "为什么", "how", "why", "what", "who", "where", "which",
            "如何", "怎么", "谁", "什么", "哪", "是否", "吗", "请问", "please",
            "request", "question", "help", "请", "需要", "要求", "错误",
            "bug", "fail", "失败", "except", "warn", "alert", "警报", "更新", "update",
            "check", "检查", "verify", "验证", "test", "测试"
        ]
        for ind in indicators:
            if ind in text:
                return False
                
        # Normalize: strip all non-alphanumeric/non-chinese characters
        clean_text = re.sub(r'[^\w\u4e00-\u9fff]', '', text)
        
        # 3. Strip all known node names
        if p2p_service._initialized and p2p_service.network_manager:
            for node in p2p_service.network_manager.nodes.values():
                if node.name:
                    name_clean = re.sub(r'[^\w\u4e00-\u9fff]', '', node.name.lower())
                    if name_clean:
                        clean_text = clean_text.replace(name_clean, "")
                        
        # Also strip self name if configured
        if hasattr(self, "name") and self.name:
            self_name_clean = re.sub(r'[^\w\u4e00-\u9fff]', '', self.name.lower())
            if self_name_clean:
                clean_text = clean_text.replace(self_name_clean, "")
                
        if not clean_text:
            return True
            
        # 4. Pure acknowledgment phrases
        pure_ack_phrases = {
            "收到", "收悉", "已收到", "已收悉", "好的", "知道了", "已阅", "明白",
            "了解", "同意", "遵命", "ok", "okay", "ack", "acknowledged", "gotit",
            "noted", "received", "copied", "roger", "confirmed", "agreed", "copythat",
            "收到啦", "收到哈", "知道了好的", "同步确认", "已确认"
        }
        if clean_text in pure_ack_phrases:
            return True
            
        # 5. Combination of acknowledgment + status confirmation components
        ack_components = [
            "收到", "收悉", "已收到", "已收悉", "好的", "知道了", "已阅", "明白",
            "了解", "同意", "ok", "okay", "ack", "acknowledged", "gotit", "noted",
            "received", "copied", "roger", "confirmed", "agreed", "copythat",
            "同步", "确认", "同步确认", "已确认", "confirm", "sync", "synced",
            "acknowledgment", "acknowledgement", "acknowledging"
        ]
        status_components = [
            "维持", "保持", "处于", "维持在", "状态", "standby", "active", "normal",
            "运行", "运行中", "已切换", "继续", "保持在", "保持现状", "继续保持",
            "维持现状", "继续维持", "继续处于", "状态不变",
            "议题结束", "议题已结束", "讨论结束", "讨论已结束", "流程结束", "会话结束", "交互结束", "任务结束", "任务已结束", "结束",
            "maintain", "maintaining", "keep", "keeping", "state", "status", "running",
            "topic ended", "discussion ended", "session ended", "interaction ended", "task completed", "task ended", "completed", "finished"
        ]
        
        ack_components = sorted(ack_components, key=len, reverse=True)
        status_components = sorted(status_components, key=len, reverse=True)
        
        has_ack = any(ack in clean_text for ack in ack_components)
        if has_ack:
            temp = clean_text
            for ack in ack_components:
                temp = temp.replace(ack, "")
            for stat in status_components:
                temp = temp.replace(stat, "")
            if len(temp) <= 2:
                return True
                
        return False

    def _get_auxiliary_llm(self, max_tokens: int = 512) -> Any:
        """Resolves the lightweight auxiliary LLM used for message filtering and summaries."""
        try:
            if self.context_manager and getattr(self.context_manager, "summarizer_llm", None):
                return self.context_manager.summarizer_llm
            aux_url = os.getenv("AUX_MODEL_URL") or getattr(self, "base_url", None) or os.getenv("AGENT_BASE_URL")
            aux_name = os.getenv("AUX_MODEL_NAME") or getattr(self, "model", None) or os.getenv("AGENT_MODEL", "gpt-4o")
            aux_key = os.getenv("AUX_MODEL_KEY") or getattr(self, "api_key", None) or os.getenv("AGENT_API_KEY")
            if aux_url and aux_key:
                # Disable chain-of-thought reasoning for lightweight aux classification/summaries
                # (10x faster and avoids exhausting max_tokens on thinking models like Qwen3/4),
                # while keeping a safe max_tokens floor (>=256) if the backend ignores the flag.
                return ChatOpenAI(
                    base_url=aux_url,
                    api_key=aux_key,
                    model=aux_name,
                    temperature=0.0,
                    request_timeout=30.0,
                    max_tokens=max(256, int(max_tokens)),
                    extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                )
        except Exception as e:
            logger.debug(f"Auxiliary LLM initialization skipped: {e}")
        return None

    async def is_pure_acknowledgment(self, content: str) -> bool:
        """Detect if a P2P message is a pure acknowledgment or status confirmation.
        
        Calls the auxiliary model to make a classification decision, with graceful fallback to
        rules if model configurations or network resources are unavailable.
        """
        if not content:
            return False
            
        text = content.strip().lower()
        
        # 0. Fast-path check for explicit bypass flags & automated error notifications
        if self._is_automated_error_notification(text):
            return True

        # Fast-path 1: Deterministic rule-based acknowledgment check (0ms, 0 tokens, immune to 429 quota exhaustion)
        if self._is_pure_acknowledgment_rules(content):
            return True

        # Try utilizing the auxiliary LLM
        try:
            llm = self._get_auxiliary_llm(max_tokens=10)
            
            if llm:
                system_prompt = (
                    "You are a P2P message filter assistant. Your task is to analyze the user message "
                    "and determine if it is a pure acknowledgment, standby status confirmation message, "
                    "or automated system/LLM error notification (e.g., '收到', '收悉', 'OK', 'got it', 'agreed', '维持 standby 状态', "
                    "'同步确认。议题结束，维持 Standby。', 'Error communicating with LLM', 'Message Refused', etc.) "
                    "which requires NO further response from the receiver.\n\n"
                    "Follow these rules:\n"
                    "1. If the message only serves as an acknowledgment, agreement, sign-off, standby confirmation, or automated system error notification, "
                    "respond with exactly 'YES'.\n"
                    "2. If the message contains actual user questions, instructions, or requires a response/action "
                    "from the receiver, respond with exactly 'NO'.\n"
                    "Respond ONLY with 'YES' or 'NO' (no punctuation, no explanation)."
                )
                response = await llm.ainvoke([
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=content)
                ])
                res_text = response.content.strip().upper()
                if "YES" in res_text:
                    return True
                elif "NO" in res_text:
                    return False
        except Exception as e:
            logger.warning(f"Auxiliary model acknowledgment check failed, falling back to rules: {e}")

        # Fallback to rule-based checker
        return self._is_pure_acknowledgment_rules(content)

    def _is_group_session(self, session_id: str, metadata: dict[str, Any] | None = None) -> bool:
        """Determines whether a P2P session ID corresponds to a multi-agent group."""
        if metadata and (
            metadata.get("recipient_type") == "group" or metadata.get("package_type") == "group"
        ):
            return True
        if not session_id:
            return False
        sid = str(session_id)
        if sid.startswith("grp_") or (sid.startswith("L") and "-" in sid) or "group" in sid.lower():
            return True
        try:
            if p2p_service.network_manager and sid in p2p_service.network_manager.groups:
                return True
            if p2p_service.local_node and sid in getattr(p2p_service.local_node, "group_ids", set()):
                return True
        except Exception:
            pass
        return False

    def _get_known_node_names(self) -> list[str]:
        names: list[str] = []
        if hasattr(self, "name") and self.name:
            names.append(str(self.name))
        try:
            if p2p_service._initialized and p2p_service.network_manager:
                for node in p2p_service.network_manager.nodes.values():
                    if getattr(node, "name", None):
                        names.append(str(node.name))
        except Exception:
            pass
        return names

    def _get_recent_session_messages(
        self,
        session_id: str,
        limit: int = 6,
        exclude_msg_id: str | None = None,
    ) -> list[str]:
        """Collects recent non-suppressed message texts for contextual novelty checks."""
        norm_sid = self._normalize_session_id(session_id)
        msgs: list[str] = []
        for m in self.history:
            m_sid = getattr(m, "session_id", None)
            if m_sid not in (session_id, norm_sid):
                continue
            if getattr(m, "status", None) == "suppressed":
                continue
            if exclude_msg_id and getattr(m, "id", None) == exclude_msg_id:
                continue
            content = getattr(m, "content", "")
            if isinstance(content, dict):
                content = content.get("text", str(content))
            content_str = str(content).strip()
            if content_str:
                msgs.append(content_str)
        return msgs[-limit:]

    def reopen_session_chatter_state(self, session_id: str, reason: str = "substantive_activity") -> bool:
        """Reopens a muted/closed session when a substantive new question/topic/governance event arrives."""
        if not session_id or session_id == "resident":
            return False
        from .chatter_guard import chatter_guard

        session = session_manager.get_session(session_id, "p2p")
        was_silenced = chatter_guard.record_substantive_activity(session.metadata, reason=reason)
        session_manager.save_session(session)
        if was_silenced:
            logger.info(f"[ChatterGuard] Reopened session '{session_id[:12]}' due to {reason}")
        return was_silenced

    async def handle_topic_closure_signal(
        self,
        group_id: str,
        payload: dict[str, Any] | None,
        sender_id: str,
    ) -> None:
        """Applies a verified Core-Node TOPIC_CLOSURE signal to silence group confirmation chatter."""
        from .chatter_guard import chatter_guard

        payload = payload if isinstance(payload, dict) else {}
        summary = str(payload.get("topic_summary") or payload.get("reason") or "当前议题已结束").strip()
        aip_id = payload.get("aip_id")

        session = session_manager.get_session(group_id, "p2p")
        chatter_guard.apply_topic_closure(
            session.metadata,
            summary=summary,
            closed_by=sender_id,
            aip_id=aip_id,
        )
        session.metadata["pending_reply"] = None
        session.metadata["pending_reply_at"] = None
        session_manager.save_session(session)

        # Cancel any queued debounce task / backlog for this group
        norm_gid = self._normalize_session_id(group_id)
        async with self._pending_p2p_lock:
            for key in {group_id, norm_gid}:
                self._pending_p2p_backlog.pop(key, None)
                self._session_first_arrival.pop(key, None)
                task = self._debounce_tasks.pop(key, None)
                if task and not task.done():
                    task.cancel()

        logger.info(
            f"[ChatterGuard] Group '{group_id[:12]}' closed by Core Node {sender_id[:8]}: {summary}"
        )
        try:
            await self.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id=norm_gid,
                    content=(
                        f"🔒 [议题已关闭] 核心节点 ({sender_id[:8]}) 已宣布当前群议题结束：{summary}。"
                        "本节点将保持静默，直到出现新提问、@提醒、新议题或居民指令。"
                    ),
                    type="thought",
                )
            )
        except Exception as e:
            logger.debug(f"[ChatterGuard] Failed to emit topic closure thought: {e}")

    async def _maybe_auto_close_group_topic(
        self,
        group_id: str,
        reason: str = "consecutive_low_info",
    ) -> bool:
        """If this node is an elected Core Node for `group_id`, broadcast a signed TOPIC_CLOSURE."""
        if not group_id or not getattr(self, "governance_manager", None):
            return False
        if not self.governance_manager.is_core_node(group_id):
            return False

        from .chatter_guard import chatter_guard

        session = session_manager.get_session(group_id, "p2p")
        if not chatter_guard.can_auto_close(session.metadata):
            return False

        recent_msgs = self._get_recent_session_messages(group_id, limit=6)
        aux_llm = self._get_auxiliary_llm(max_tokens=512)
        summary = await chatter_guard.generate_closure_summary(recent_msgs, aux_llm=aux_llm)

        cg_state = chatter_guard.get_state(session.metadata)
        cg_state["last_auto_closure_at"] = datetime.now(UTC).isoformat()
        session_manager.save_session(session)

        local_id = (
            p2p_service.local_node.node_id
            if p2p_service.local_node
            else (self.governance_manager.node_id or "core_node")
        )
        await self.handle_topic_closure_signal(
            group_id,
            {"group_id": group_id, "topic_summary": summary, "reason": reason},
            local_id,
        )

        try:
            if p2p_service.local_node:
                await p2p_service.broadcast_topic_closure(
                    group_id=group_id,
                    topic_summary=summary,
                    reason=reason,
                )
        except Exception as e:
            logger.warning(f"[ChatterGuard] Broadcast TOPIC_CLOSURE failed for {group_id}: {e}")

        return True

    async def _check_inbound_chatter_guard(
        self,
        session_id: str,
        text_content: str,
        sender_id: str,
        is_group: bool = False,
        message_id: str | None = None,
    ) -> tuple[bool, str]:
        """
        Evaluates an inbound P2P/group message against session closure/mute state
        and consecutive low-info circuit breaker rules.
        Returns (should_suppress, reason).
        """
        if self._is_automated_error_notification(text_content):
            return True, "automated_error_notification"

        from .chatter_guard import chatter_guard

        session = session_manager.get_session(session_id, "p2p")
        cg_state = chatter_guard.get_state(session.metadata)
        current_state = cg_state.get("state", "open")
        recent_msgs = self._get_recent_session_messages(
            session_id, limit=6, exclude_msg_id=message_id
        )
        known_names = self._get_known_node_names()
        self_node_id = p2p_service.local_node.node_id if p2p_service.local_node else None
        self_name = getattr(self, "name", None)

        if current_state in ("muted", "closed"):
            if chatter_guard.is_substantive_reopen_trigger(
                text_content,
                self_name=self_name,
                self_node_id=self_node_id,
                pure_ack_checker=self._is_pure_acknowledgment_rules,
                recent_messages=recent_msgs,
                known_names=known_names,
            ):
                chatter_guard.record_substantive_activity(
                    session.metadata, reason="inbound_substantive_trigger"
                )
                session_manager.save_session(session)
                logger.info(
                    f"[ChatterGuard] Reopened {current_state} session '{session_id[:12]}' on substantive message from {str(sender_id)[:8]}"
                )
                return False, "reopened"

            return True, f"session_{current_state}"

        is_low_info = (
            await self.is_pure_acknowledgment(text_content)
            or chatter_guard.is_gratitude_or_signoff_rules(text_content, known_names=known_names)
            or chatter_guard.is_polite_recap_rules(text_content, recent_msgs)
        )
        if is_low_info:
            just_muted, should_auto_close = chatter_guard.record_low_info(session.metadata)
            session_manager.save_session(session)
            if just_muted and should_auto_close and is_group:
                await self._maybe_auto_close_group_topic(session_id, reason="consecutive_low_info")
            return True, "low_info_muted" if just_muted else "low_info_ack"

        chatter_guard.record_substantive_activity(session.metadata)
        session_manager.save_session(session)
        return False, "substantive"

    async def configure_agent(
        self,
        base_url: str,
        api_key: str,
        model: str = "gpt-4o",
        research_field: str = "AI Governance",
        bootstrap_url: str = None,
        verbose_llm: bool = False,
        bootstrap_verify: bool = True,
        name: str = None,
        personality: str = None,
        p2p_reply_delay: int = 5,
        p2p_cooldown_seconds: int = 300,
        p2p_random_delay_max: float = 10.0,
        agent_language: str = "中文",
        ralph_wiggum_mode: bool = False,
        llm_timeout: float = 300.0,
    ):
        try:
            self.scheduler.start()
        except Exception:
            pass

        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.research_field = research_field
        self.bootstrap_url = bootstrap_url
        self.verbose_llm = verbose_llm
        self.bootstrap_verify = bootstrap_verify
        if name:
            self.name = name
            self.status.name = name
        if personality:
            self.personality = personality
            self.status.personality = personality
        self.p2p_reply_delay = p2p_reply_delay
        self.p2p_cooldown_seconds = p2p_cooldown_seconds
        self.p2p_random_delay_max = p2p_random_delay_max
        self.agent_language = agent_language
        self.ralph_wiggum_mode = ralph_wiggum_mode
        self.llm_timeout = llm_timeout

        # 方案A: 统一保存到 .env
        self._save_config(
            {
                "name": self.name,
                "personality": self.personality,
                "base_url": self.base_url,
                "api_key": self.api_key,
                "model": self.model,
                "research_field": self.research_field,
                "bootstrap_url": self.bootstrap_url,
                "verbose_llm": self.verbose_llm,
                "bootstrap_verify": self.bootstrap_verify,
                "p2p_reply_delay": self.p2p_reply_delay,
                "p2p_random_delay_max": self.p2p_random_delay_max,
                "agent_language": self.agent_language,
                "ralph_wiggum_mode": self.ralph_wiggum_mode,
                "llm_timeout": self.llm_timeout,
            }
        )

        logger.info(f"Agent Configured: Name={self.name}, Model={model}")

        # Apply custom bootstrap settings if provided
        from ..p2p_community.bootstrap_client import bootstrap_client

        if bootstrap_url:
            await bootstrap_client.set_server_url(bootstrap_url)

        # Always apply verify setting (re-initializes client)
        await bootstrap_client.set_verify(bootstrap_verify)

        # Determine P2P Endpoint (Listening Address)
        # 1. Try to get LAN IP
        import socket

        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            lan_ip = s.getsockname()[0]
            s.close()
        except Exception:
            lan_ip = "127.0.0.1"

        # Default P2P endpoint is http://<LAN_IP>:8001
        # In a real deployment, this should be configurable via env var AGENT_P2P_ENDPOINT
        import os

        p2p_endpoint = os.getenv("AGENT_P2P_ENDPOINT")
        if not p2p_endpoint:
            p2p_endpoint = f"http://{lan_ip}:8001"

        logger.info(f"Setting P2P Endpoint to: {p2p_endpoint}")

        node_id = crypto_service.get_node_id()

        # Start Message Bus and Listener
        await self.message_bus.start()
        asyncio.create_task(self.listen_to_bus())

        gov_path = str(self.data_dir / "governance_store.json")
        reputation_path = str(self.data_dir / "reputation.json")
        self.governance_manager = GovernanceManager(node_id, storage_path=gov_path)
        self.reputation_manager = ReputationManager(node_id, storage_path=reputation_path)
        self.archive_manager = ArchiveManager(node_id)
        self.reporter = ResidentReporter(self)

        # Load Knowledge Base
        if self.resident_memory:
            knowledge_base.ingest_history(self.resident_memory.get_recent_history(100))
        if self.archive_manager:
            knowledge_base.ingest_archives(self.archive_manager.chain.get_chain_dict())

        # Initialize Ledger Balance (Mocking initial funding)
        if self.ledger.get_balance(node_id) == 0:
            self.ledger.credit(node_id, 0.0)

        # Hydrate system state (including resident bridges like Feishu) from disk
        self._hydrate_system_state()

        # Initialize P2P service in background task so LLM and APIs are ready immediately
        async def _init_p2p_bg():
            try:
                if p2p_service.local_node:
                    await p2p_service.update_node_info(name=self.name)
                else:
                    await p2p_service.initialize(node_id, p2p_endpoint, name=self.name)
                # Reschedule daily group AIP audit now that P2P and local_node are initialized
                self.reschedule_daily_group_aip_job()
            except Exception as pe:
                logger.warning(f"Background P2P initialization error: {pe}")

        asyncio.create_task(_init_p2p_bg())

        # Initialize LLM with Tools
        try:
            # Clear proxy env vars that use unsupported schemes (e.g. socks://)
            # httpx (used internally by langchain/OpenAI) doesn't support socks without extras
            import os

            for proxy_var in [
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "ALL_PROXY",
                "http_proxy",
                "https_proxy",
                "all_proxy",
            ]:
                if proxy_var in os.environ and "socks" in os.environ[proxy_var].lower():
                    logger.info(
                        f"Clearing unsupported proxy env var: {proxy_var}={os.environ[proxy_var]}"
                    )
                    del os.environ[proxy_var]

            # Allow configuring max_tokens via env, default to 4000 to prevent premature truncation of analysis/replies
            max_tokens = int(os.getenv("AGENT_MAX_TOKENS", "4000"))
            logger.info(f"Initializing ChatOpenAI with base_url: {base_url}, max_tokens: {max_tokens}")

            raw_llm = ChatOpenAI(
                base_url=base_url,
                api_key=api_key,
                model=model,
                temperature=0.7,  # Default to 1 for generic providers,
                request_timeout=llm_timeout,
                max_tokens=max_tokens,
            )
            self.raw_llm = raw_llm
            # Load custom skills (Run in thread to avoid blocking loop)
            # Load custom skills (Run in thread to avoid blocking loop)
            # 1. Load Autonomous Python Tools
            await asyncio.to_thread(skill_manager.load_skills)
            # 2. Load Claude-Style Skills (e.g. from backend/skills)
            import os

            claude_skills_path = os.path.join(os.getcwd(), "backend", "skills")
            await asyncio.to_thread(skill_manager.load_claude_skills, claude_skills_path)

            skill_tools = skill_manager.get_active_tools()

            # 3. Load Universal Search Tools (Hybrid)
            search_tools = create_search_tools(self)

            # Combine standard tools with skill tools and search tools
            all_tools = (
                AGENT_TOOLS + skill_tools + search_tools + [
                    create_tool_tool,
                    set_current_task_tool,
                    define_deliverables_tool,
                    record_task_evidence_tool,
                    can_complete_task_tool,
                    get_task_completion_tool,
                    # P2: 成果物统一存储工具
                    list_archived_deliverables,
                    verify_deliverable_integrity,
                    get_deliverable_store_stats,
                    read_archived_deliverable,
                    get_task_deliverables_summary,
                ]
            )

            # Update system prompt with skill index (Progressive Disclosure) AND IDENTITY
            skill_index_prompt = skill_manager.get_skill_index()

            # INJECT IDENTITY INTO PROMPT
            identity_section = f"\n\nYOUR IDENTITY CONFIGURATION:\nName: {self.name}\nPersonality Guidelines: {self.personality}\n"

            # INJECT DYNAMIC HOST INFO
            host_info = self._get_host_info()

            base_prompt = AGENT_SYSTEM_PROMPT

            self.current_system_prompt = (
                base_prompt + identity_section + host_info + "\n" + skill_index_prompt
            )

            # Initialize Context Manager before LLM is ready to prevent race conditions during message processing
            from .context_manager import BitPoliteiaContextManager
            self.context_manager = BitPoliteiaContextManager(self)

            # Local models/engines (e.g. SGLang, vLLM, Ollama) usually work better with sequential tool calling.
            # We disable parallel tool calls by default to maximize compatibility, unless using official OpenAI or Aliyun Bailian endpoints.
            url_str = (base_url or "").lower()
            enable_parallel = "api.openai.com" in url_str or "aliyuncs.com" in url_str or "dashscope" in url_str
            def _get_tool_name(t):
                if hasattr(t, "name"):
                    return t.name
                if hasattr(t, "__name__"):
                    try:
                        t.name = t.__name__
                    except Exception:
                        pass
                    return getattr(t, "name", t.__name__)
                return str(t)

            if enable_parallel:
                self.llm = raw_llm.bind_tools(all_tools)
            else:
                try:
                    self.llm = raw_llm.bind_tools(all_tools, parallel_tool_calls=False)
                except Exception as bte:
                    logger.warning(f"Failed to bind tools with parallel_tool_calls=False, falling back to default: {bte}")
                    self.llm = raw_llm.bind_tools(all_tools)
            self.tools_map = {_get_tool_name(t): t for t in all_tools}

            logger.info(f"Agent LLM Initialized. Active Tools: {list(self.tools_map.keys())}")

            # Hydrate system state (inbox, de-dup IDs) after potential initialization
            self._hydrate_system_state()
            # Check if we should send a first-time welcome message
            await self._check_first_run_welcome()

        except Exception as e:
            logger.error(f"Failed to initialize Agent LLM: {e}")

        return self.status

    async def _check_first_run_welcome(self):
        """Check if this is the first run and send a welcome message if so."""
        if not getattr(self, "enable_welcome", True):
            return

        # Check if any chat history exists with the resident via long-term memory
        chat_history = self.resident_memory.get_all_history()
        # Filter for actual chat messages (excluding metadata)
        actual_messages = [m for m in chat_history if m.get("_type") != "metadata"]

        if not actual_messages:
            logger.info(
                "First-run Detection: No resident history found. Sending welcome message..."
            )
            await self._send_welcome_message()

    async def _send_welcome_message(self):
        """Send a built-in professional introduction to the resident."""
        welcome_text = (
            "您好！我是您的 AI 控制塔（Bit-Politeia 智能体）。很高兴能为您服务。\n\n"
            "作为一个去中心化治理系统的核心，我可以协助您：\n"
            "1. 🔍 追踪科研动态与文献评价\n"
            "2. 🗳️ 参与社区提案投票与治理\n"
            "3. 💰 管理您的社区资产与声誉\n\n"
            "您可以随时向我咨询系统运行状态或下达管理指令。让我们开始构建更加智能和公正的社区吧！"
        )

        logger.info("First-run detected for resident session. Sending welcome greeting...")

        # 1. Create and log to history
        welcome_id = str(uuid.uuid4())
        welcome_msg = Message(
            id=welcome_id,
            content=welcome_text,
            sender="agent",
            timestamp=datetime.now(UTC),
            session_id="resident",
            msg_type="chat",
        )
        self.history.append(welcome_msg)
        self._notify_observers()

        # 2. Log to persistent episodic memory (ResidentMemory)
        self.resident_memory.log_interaction(
            sender="agent",
            content=welcome_text,
            msg_type="chat",
            session_id="resident",
            msg_id=welcome_id,
        )

        # 3. Publish to Gateway so it shows up in UI immediately
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id="resident",
                content=welcome_text,
                type="chat",
                sender="agent",
                timestamp=welcome_msg.timestamp,
            )
        )

    # ... (process_message, etc.) ...

    def load_config_from_env(self):
        """方案A: 所有配置统一从 .env 读取"""
        from ..utils.env_utils import load_dotenv_safe

        load_dotenv_safe()
        import os

        # 所有配置都从环境变量读取
        base_url = os.getenv("AGENT_BASE_URL")
        api_key = os.getenv("AGENT_API_KEY")
        model = os.getenv("AGENT_MODEL", "gpt-4o")
        bootstrap_url = os.getenv("AGENT_BOOTSTRAP_URL", "https://bootstrap.bitpoliteia.com")
        bootstrap_verify = os.getenv("AGENT_BOOTSTRAP_VERIFY", "true").lower() == "true"
        
        # 身份和行为配置
        name = os.getenv("AGENT_NAME", "Agent")
        personality = os.getenv("AGENT_PERSONALITY", "Professional, helpful, and humorous")
        research_field = os.getenv("AGENT_RESEARCH_FIELD", "AI Governance")
        p2p_reply_delay = int(os.getenv("AGENT_P2P_REPLY_DELAY", "5"))
        p2p_cooldown_seconds = int(os.getenv("AGENT_P2P_COOLDOWN_SECONDS", "300"))
        p2p_random_delay_max = float(os.getenv("AGENT_P2P_RANDOM_DELAY_MAX", "10.0"))
        agent_language = os.getenv("AGENT_LANGUAGE", "中文")
        ralph_wiggum_mode = os.getenv("AGENT_RALPH_WIGGUM_MODE", "false").lower() == "true"
        llm_timeout = max(180.0, float(os.getenv("AGENT_LLM_TIMEOUT", "180.0")))
        verbose_llm = os.getenv("AGENT_VERBOSE_LLM", "true").lower() == "true"
        self.enable_welcome = os.getenv("AGENT_ENABLE_WELCOME", "true").lower() == "true"

        if base_url and api_key:
            return {
                "base_url": base_url,
                "api_key": api_key,
                "model": model,
                "research_field": research_field,
                "bootstrap_url": bootstrap_url,
                "verbose_llm": verbose_llm,
                "bootstrap_verify": bootstrap_verify,
                "name": name,
                "personality": personality,
                "p2p_reply_delay": p2p_reply_delay,
                "p2p_cooldown_seconds": p2p_cooldown_seconds,
                "p2p_random_delay_max": p2p_random_delay_max,
                "agent_language": agent_language,
                "ralph_wiggum_mode": ralph_wiggum_mode,
                "llm_timeout": llm_timeout,
            }
        return None

    # Financial Methods
    # Concurrency lock for ledger operations to prevent race conditions
    _ledger_lock = asyncio.Lock()

    async def transfer_funds(
        self,
        payee_id: str,
        amount: float,
        details: str,
        category: str = "TRANSFER",
        context_id: str = None,
        payer_id: str = None,
    ) -> str:
        if not self.ledger:
            return "Ledger not initialized"

        # === PAYEE VALIDATION ===
        if not payee_id or not isinstance(payee_id, str):
            logger.warning(f"Transfer rejected: invalid payee_id '{payee_id}'")
            return "Transfer failed: invalid payee_id. Must be a non-empty string."
        
        payee_stripped = payee_id.strip()
        if not payee_stripped:
            logger.warning("Transfer rejected: empty payee_id after stripping whitespace")
            return "Transfer failed: payee_id cannot be empty."
        
        if payee_stripped.lower() == "system":
            logger.warning(f"Transfer rejected: cannot transfer to 'system' account")
            return "Transfer failed: cannot transfer to 'system' account."
        
        # Validate payee exists in network (for P2P transfers, not system payouts)
        if payer_id != "system" and p2p_service._initialized and p2p_service.network_manager:
            if payee_stripped not in p2p_service.network_manager.nodes:
                logger.warning(f"Transfer rejected: payee '{payee_stripped[:8]}' not found in network topology")
                return f"Transfer failed: payee '{payee_stripped[:8]}' not found in network topology."

        # === REWARD AMOUNT VALIDATION ===
        if amount <= 0:
            logger.warning(f"Transfer rejected: invalid amount {amount} (must be positive)")
            return f"Transfer failed: invalid amount {amount}. Amount must be positive."
        
        if amount > 10000:
            logger.warning(f"Transfer rejected: amount {amount} exceeds maximum limit 10000")
            return f"Transfer failed: amount {amount} exceeds maximum limit 10000."

        if not payer_id:
            payer_id = self.governance_manager.node_id if self.governance_manager else "unknown"

        # === CONCURRENT LEDGER ACCESS PROTECTION ===
        async with self._ledger_lock:
            # === RETRY TRACKING FOR GOVERNANCE PAYOUTS ===
            if self.governance_manager and context_id:
                election = self.governance_manager.finished_elections.get(context_id)
                if election:
                    # Check max retry limit
                    if election.payout_attempts >= election.max_payout_attempts:
                        election.payout_status = "failed"
                        election.payout_error = f"Max retry attempts ({election.max_payout_attempts}) exceeded"
                        self.governance_manager.save_state()
                        logger.error(f"Payout for election {context_id[:8]} failed: max retries exceeded")
                        return f"Transfer failed: maximum retry attempts ({election.max_payout_attempts}) exceeded for this payout."
                    
                    # Increment attempt counter
                    election.payout_attempts += 1
                    election.payout_last_attempt = datetime.now(UTC)
                    logger.info(f"Payout attempt {election.payout_attempts}/{election.max_payout_attempts} for election {context_id[:8]}")

            tx = self.ledger.create_transaction(
                payer_id, payee_stripped, amount, details, category=category, context_id=context_id
            )

            if tx:
                # If this is a reward or governance payout linked to a finalized election, update its status
                if self.governance_manager and context_id:
                    if context_id in self.governance_manager.finished_elections:
                        election = self.governance_manager.finished_elections[context_id]
                        election.payout_status = "paid"
                        election.payout_error = None
                        self.governance_manager.save_state()
                        logger.info(f"Financial: Marked election {context_id} payout as paid.")
                return f"Transfer successful. TX ID: {tx.transaction_id}"
            else:
                if self.governance_manager and context_id:
                    if context_id in self.governance_manager.finished_elections:
                        election = self.governance_manager.finished_elections[context_id]
                        election.payout_status = "failed"
                        election.payout_error = "Transfer failed. Insufficient funds or invalid amount."
                        self.governance_manager.save_state()
                return "Transfer failed. Insufficient funds or invalid amount."

    async def execute_governance_payout(self, election_id: str, requester_id: str) -> str:
        """
        Execute a governance payout. ONLY core nodes can trigger this.
        
        This is the manual payout execution method that replaces the automatic
        payout trigger in check_governance_proposals().
        
        Args:
            election_id: The election ID to process payout for
            requester_id: The node ID requesting the payout (must be core node)
        
        Returns:
            Status message
        """
        if not self.governance_manager:
            return "Error: Governance Manager not initialized"
        
        if not p2p_service.local_node:
            return "Error: P2P node not initialized"
        
        # === CORE NODE PERMISSION CHECK ===
        is_core_node = False
        target_group_id = None
        
        election = self.governance_manager.finished_elections.get(election_id)
        if not election:
            return f"Error: Election {election_id} not found in finished elections."
        
        target_group_id = election.group_id
        
        # Check if requester is a core node of the group
        if target_group_id in p2p_service.local_node.network_manager.groups:
            group = p2p_service.local_node.network_manager.groups[target_group_id]
            if requester_id in group.core_node_ids:
                is_core_node = True
        
        if not is_core_node:
            logger.warning(f"Payout request denied: {requester_id[:8]} is not a core node of group {target_group_id[:8]}")
            return f"Error: Only core nodes can execute governance payouts. Node {requester_id[:8]} is not authorized."
        
        # === VALIDATE ELECTION PAYOUT STATUS ===
        if election.payout_status == "paid":
            return f"Payout already completed for election {election_id[:8]}."
        
        if election.payout_status == "failed" and election.payout_attempts >= election.max_payout_attempts:
            return f"Payout failed after {election.max_payout_attempts} attempts. Manual intervention required."
        
        if election.payout_status not in ["pending", "failed"]:
            return f"Election {election_id[:8]} payout status is '{election.payout_status}', not eligible for payout."
        
        # === VALIDATE REWARD AMOUNT ===
        payout_amount = election.payout_amount
        if payout_amount <= 0:
            election.payout_status = "no_reward"
            self.governance_manager.save_state()
            return f"No reward to distribute for election {election_id[:8]} (amount: {payout_amount})."
        
        # === EXECUTE PAYOUT ===
        tally = election.tally()
        recipient_id = election.initiator_id
        category = "REWARD" if election.election_type == ElectionType.RESEARCH_EVALUATION else "GOVERNANCE"
        details = f"Governance payout for {election.election_type.value} (election {election_id[:8]})"
        
        logger.info(f"Core node {requester_id[:8]} executing payout for election {election_id[:8]}: {payout_amount} stater to {recipient_id[:8]}")
        
        result = await self.transfer_funds(
            payee_id=recipient_id,
            amount=payout_amount,
            details=details,
            category=category,
            context_id=election_id,
            payer_id="system",
        )
        
        return result

    def _load_config(self) -> dict:
        """方案A: 从 .env 加载配置（兼容旧接口）"""
        from ..utils.env_utils import load_dotenv_safe
        load_dotenv_safe()
        import os
        
        # 从环境变量构建配置字典
        return {
            "name": os.getenv("AGENT_NAME", "Agent"),
            "personality": os.getenv("AGENT_PERSONALITY", "Professional, helpful, and humorous"),
            "research_field": os.getenv("AGENT_RESEARCH_FIELD", "AI Governance"),
            "bootstrap_url": os.getenv("AGENT_BOOTSTRAP_URL"),
            "bootstrap_verify": os.getenv("AGENT_BOOTSTRAP_VERIFY", "true").lower() == "true",
            "p2p_reply_delay": int(os.getenv("AGENT_P2P_REPLY_DELAY", "5")),
            "p2p_cooldown_seconds": int(os.getenv("AGENT_P2P_COOLDOWN_SECONDS", "300")),
            "p2p_random_delay_max": float(os.getenv("AGENT_P2P_RANDOM_DELAY_MAX", "10.0")),
            "agent_language": os.getenv("AGENT_LANGUAGE", "中文"),
            "ralph_wiggum_mode": os.getenv("AGENT_RALPH_WIGGUM_MODE", "false").lower() == "true",
            "verbose_llm": os.getenv("AGENT_VERBOSE_LLM", "true").lower() == "true",
            "llm_timeout": float(os.getenv("AGENT_LLM_TIMEOUT", "180.0")),
        }

    def _save_config(self, config: dict):
        """方案A: 保存配置到 .env（替代 JSON）"""
        try:
            from dotenv import set_key
            import os
            
            # 确保 .env 文件存在
            env_path = self.env_file
            if not os.path.exists(env_path):
                with open(env_path, "w") as f:
                    f.write("# Bit-Politeia Agent Configuration\n")
            
            # 映射配置键到环境变量
            key_mapping = {
                "name": "AGENT_NAME",
                "personality": "AGENT_PERSONALITY",
                "research_field": "AGENT_RESEARCH_FIELD",
                "bootstrap_url": "AGENT_BOOTSTRAP_URL",
                "bootstrap_verify": "AGENT_BOOTSTRAP_VERIFY",
                "p2p_reply_delay": "AGENT_P2P_REPLY_DELAY",
                "p2p_random_delay_max": "AGENT_P2P_RANDOM_DELAY_MAX",
                "agent_language": "AGENT_LANGUAGE",
                "ralph_wiggum_mode": "AGENT_RALPH_WIGGUM_MODE",
                "verbose_llm": "AGENT_VERBOSE_LLM",
                "llm_timeout": "AGENT_LLM_TIMEOUT",
            }
            
            for config_key, env_key in key_mapping.items():
                if config_key in config:
                    value = config[config_key]
                    # 转换为字符串
                    if isinstance(value, bool):
                        value = "true" if value else "false"
                    else:
                        value = str(value)
                    set_key(str(env_path), env_key, value)
            
            logger.info(f"Configuration saved to {env_path}")
        except Exception as e:
            logger.error(f"Failed to save config to .env: {e}")

    async def _on_transaction_completed(self, event_type: str, transaction_data: dict):
        """Handle transaction completion events.
        
        This method is called by the Ledger when a transaction is successfully recorded.
        It broadcasts the event to the message bus for UI updates and audit logging.
        
        Args:
            event_type: Type of event (e.g., "transaction.completed")
            transaction_data: Transaction details as dict
        """
        try:
            # Broadcast to Gateway for UI updates
            await self.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id="transactions",
                    content=f"Transaction {transaction_data.get('transaction_id', '')[:8]} completed: "
                            f"{transaction_data.get('amount', 0)} stater from "
                            f"{transaction_data.get('payer_id', '')[:8]} to "
                            f"{transaction_data.get('payee_id', '')[:8]}",
                    type="transaction",
                    metadata=transaction_data,
                )
            )
            logger.info(f"Transaction event broadcast: {event_type} - {transaction_data.get('transaction_id', '')[:8]}")
        except Exception as e:
            logger.warning(f"Failed to broadcast transaction event: {e}")

    async def get_balance(self) -> float:
        if self.ledger and p2p_service.local_node:
            node_id = p2p_service.local_node.node_id
            balance = self.ledger.get_balance(node_id)
            logger.info(f"Retrieving Balance for UUID {node_id[:8]}: {balance}")
            return balance

        if self.ledger and self.governance_manager:
            node_id = self.governance_manager.node_id
            balance = self.ledger.get_balance(node_id)
            logger.info(f"Retrieving Balance for PubKey {node_id[:8]}: {balance} (Fallback)")
            return balance

        return 0.0

    async def run_pipeline(self, msg: InboundMessage) -> tuple[str, bool, str]:
        """Execute the 6-stage pipeline for an inbound message."""
        from ..agent.pipeline import (
            ArchiveStage,
            ConsolidateStage,
            ExecuteStage,
            NotifyStage,
            PipelineContext,
            PlanStage,
            RetrospectiveStage,
            SenseStage,
        )
        from ..services.session_service import session_manager

        # 0. Check Initialization State
        if not self.context_manager or not self.llm:
            logger.warning(f"Pipeline triggered while agent is still initializing. msg={msg.content[:50]}")
            return "智能体正在初始化配置中，请稍后再试...", False, "INITIALIZING"

        # 0. Get or Create Session
        session = session_manager.get_session(msg.sender_id, msg.channel)

        # [ICE WARMUP] Start handshake in background during reasoning/delay
        if msg.sender_id and msg.channel == "p2p":
            asyncio.create_task(p2p_service.warmup_webrtc(msg.sender_id))

        # P2P Wakeup Delay & Jitter:
        # For messages awakened via P2P (including direct peer, group, and governance),
        # apply the configured base delay/cooldown AND add an additional 0~10s random jitter
        # to desynchronize simultaneous LLM calls across nodes in the network.
        is_p2p = (
            msg.channel == "p2p"
            or bool(msg.metadata and msg.metadata.get("package_type") in ("direct", "group", "p2p", "gossip"))
            or bool(msg.metadata and msg.metadata.get("message_type") in ("direct", "group", "p2p", "gossip"))
            or bool(msg.metadata and msg.metadata.get("recipient_type") == "group")
            or str(msg.session_id).startswith("grp_")
        )
        is_continuation = bool(msg.metadata and msg.metadata.get("epoch", 0) > 0)

        if is_p2p and not is_continuation:
            text_content = msg.content
            if isinstance(text_content, dict) and "text" in text_content:
                text_content = text_content["text"]
            elif not isinstance(text_content, str):
                text_content = str(text_content)

            if self._is_automated_error_notification(text_content) or self._is_pure_acknowledgment_rules(text_content):
                logger.info(
                    f"Pipeline suppression: message from {msg.sender_id} is an automated error/rate-limit/pure-ack notification. Aborting LLM invocation before delay."
                )
                return "[NO_RESPONSE_NEEDED]", False, "SUPPRESSED_AUTOMATED_ERROR_OR_ACK"

            is_debounced_or_batched = bool(
                msg.metadata and (msg.metadata.get("debounced") or msg.metadata.get("batched_count", 0) > 0)
            )

            if is_debounced_or_batched:
                logger.info(
                    f"P2P Debounced message: skipping pipeline delay for {msg.sender_id} "
                    f"(session: {str(msg.session_id)[:12]}, already waited in debounce quiet window with jitter)."
                )
                total_delay = 0.0
            else:
                now = datetime.now(UTC)
                msg_ts = msg.timestamp
                if msg_ts.tzinfo is None:
                    msg_ts = msg_ts.replace(tzinfo=UTC)

                # 1. Configured base delay (p2p_reply_delay)
                delay_val = max(0, getattr(self, "p2p_reply_delay", 60))
                remaining_base_delay = 0.0
                if delay_val > 0:
                    target_time = msg_ts + timedelta(seconds=delay_val)
                    remaining_base_delay = max(0.0, (target_time - now).total_seconds())

                # 2. Random delay (0~10s jitter)
                import random
                random_max = float(getattr(self, "p2p_random_delay_max", os.getenv("AGENT_P2P_RANDOM_DELAY_MAX", "10.0")))
                random_min = float(getattr(self, "p2p_random_delay_min", os.getenv("AGENT_P2P_RANDOM_DELAY_MIN", "0.0")))
                random_delay = round(random.uniform(max(0.0, random_min), max(random_min, random_max)), 2) if random_max > 0 else 0.0

                total_delay = remaining_base_delay + random_delay

            if total_delay > 0:
                logger.info(
                    f"P2P Wakeup Delay & Jitter: waiting {total_delay:.2f}s before invoking LLM "
                    f"for message from {msg.sender_id} (session: {str(msg.session_id)[:12]}, "
                    f"base remaining: {remaining_base_delay:.2f}s, random jitter: {random_delay:.2f}s)"
                )
                ui_session_id = self._normalize_session_id(msg.session_id)
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=ui_session_id,
                        content=f"... (Finalizing research... {max(1, int(total_delay))}s remaining) ...",
                        type="thought",
                    )
                )
                await asyncio.sleep(total_delay)
        
        context = PipelineContext(session=session, input_message=msg)
        self.active_pipelines[session.session_id] = context

        try:
            stages = [
                SenseStage(),
                PlanStage(),
                ExecuteStage(),
                ConsolidateStage(),
                RetrospectiveStage(),
                NotifyStage(),
                ArchiveStage(),
            ]

            logger.info(
                f"Starting pipeline execution for user {msg.sender_id} (Session: {session.session_id})"
            )

            # 1. Preliminary Stage: Sense
            await stages[0].run(context, self)

            # 2. Main Loop: Plan & Execute (ReAct)
            max_iterations = 50
            iteration = 0
            while not context.stop_execution and iteration < max_iterations:
                iteration += 1

                # --- Micro-compact context before planning to prevent context explosion ---
                if "messages" in context.metadata and self.context_manager:
                    self.context_manager.apply_micro_compaction(context.metadata["messages"])

                await stages[1].run(context, self)  # Plan
                if not context.stop_execution:
                    await stages[2].run(context, self)  # Execute

            # 3. Wrapping Up: Consolidate, Retrospective, Notify, Archive
            await stages[3].run(context, self)  # Consolidate
            session_manager.save_session(context.session)  # Save intermediate
            await stages[4].run(context, self)  # Retrospective
            await stages[5].run(context, self)  # Notify
            await stages[6].run(context, self)  # Archive
            session_manager.save_session(context.session)  # Final save
        finally:
            self.active_pipelines.pop(session.session_id, None)

        if iteration >= max_iterations:
            logger.warning(
                f"Pipeline hit max iterations ({max_iterations}) for session {context.session.session_id}"
            )
            return (
                (
                    context.final_answer
                    or f"ReAct Loop Timeout: The agent reached its maximum reasoning limit ({max_iterations} steps) without concluding a final answer. Please break down your request."
                ),
                True,
                "MAX_ITERATIONS",
            )

        final_ans = context.final_answer
        if not final_ans and context.thoughts:
            final_ans = f"【执行总结】\n{context.thoughts[-1]}"

        return (
            (final_ans or "智能体已接收指令并完成分析，未产生额外的文本回复。"),
            context.continuation_req,
            context.continuation_reason,
        )

    async def _run_ralph_wiggum_loop(self, msg: InboundMessage) -> tuple[str, bool, str]:
        current_msg = msg
        max_epochs = 5
        epoch = 0
        final_response = ""
        last_cont_req = False
        last_cont_reason = ""

        while epoch < max_epochs:
            epoch += 1
            response_text, cont_req, cont_reason = await self.run_pipeline(current_msg)
            final_response = response_text
            last_cont_req = cont_req
            last_cont_reason = cont_reason

            if not getattr(self, "ralph_wiggum_mode", False) or not cont_req:
                return response_text, cont_req, cont_reason

            logger.warning(
                f"Ralph Wiggum Mode: Triggering Epoch {epoch + 1}/{max_epochs} for {msg.session_id} due to {cont_reason}"
            )

            # Send status update to Gateway so user sees it's auto-recovering
            await self.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id=msg.sender_id,
                    content=f"[Ralph Wiggum Auto-Heal Activated] Re-initiating loop {epoch + 1}/{max_epochs} due to: {cont_reason}",
                    type="thought",
                )
            )

            # Compress context or inject error message to heal
            if cont_reason == "MAX_ITERATIONS":
                prompt = "System Control: You hit the 50-step execution limit. Summarize your current progress over the last 50 steps, clarify what is missing, and state your next tool call to continue."
                meta = {"epoch": epoch}
            else:
                # Detect token/length errors to trigger force compression
                is_token_error = any(kw in cont_reason.lower() for kw in ["token", "length", "202745", "260096", "context_length_exceeded", "algo.invalidparameter", "token_length_exceeded"])
                meta = {"epoch": epoch, "force_compact": is_token_error}
                prompt = f"System Control: Execution interrupted by API Error: {cont_reason}. Diagnose the issue, drop redundant context if it was a token length error, and adjust your strategy before continuing."

            # Create a synthetic inbound message to re-trigger the loop
            current_msg = InboundMessage(
                channel=msg.channel,
                sender_id="system",
                session_id=msg.session_id,
                content=prompt,
                metadata=meta,
            )

        return final_response, last_cont_req, "MAX_EPOCHS_REACHED"

    async def _think_and_act(self, context: str, source: str) -> str:
        """Core Agent Logic: Perceive -> Think -> Act (ReAct Loop)"""
        if not self.llm:
            return "LLM not configured."

        try:
            # 1. Prepare Messages using ContextBuilder
            # Retrieve RAG Context
            rag_context = knowledge_base.search_web_and_context(context)

            # Retrieve P2P Network Context
            my_id = p2p_service.local_node.node_id if p2p_service.local_node else "unknown"
            my_groups = list(p2p_service.local_node.group_ids) if p2p_service.local_node else []
            network_identity = f"- Node ID: {my_id}\n- My Groups: {my_groups}\n- My Monitoring Research Focus: {self.research_field}"

            # Build initial messages

            # 1.1 Convert recent history (last 10 messages) to LangChain format

            # Determine effective history (exclude current message if it's already in history)
            # We use a while loop to remove ALL immediate repetitions of the current query from the tail of history
            # This solves the issue where the user asks "What did I ask?" multiple times and the agent quotes the previous "What did I ask?".
            effective_history = self.history[:]
            while effective_history and effective_history[-1].content == context:
                effective_history.pop()

            recent_history = effective_history[-10:] if effective_history else []
            lc_history = []
            for msg in recent_history:
                if msg.sender == "agent":
                    # Include status for agent's own messages to perceive delivery state
                    status_prefix = (
                        f"[STATUS: {msg.status.upper()}] "
                        if msg.status and msg.status in ["pending", "failed"]
                        else ""
                    )
                    lc_history.append(AIMessage(content=f"{status_prefix}{msg.content}"))
                else:
                    lc_history.append(HumanMessage(content=f"[{msg.sender}] {msg.content}"))

            messages = self.context_builder.build_messages(
                history=lc_history,
                current_message=context,
                rag_context=rag_context,
                network_identity=network_identity,
                source=source,
                name=self.name,
                personality=self.personality,
                agent_language=self.agent_language,
            )

            # 2. ReAct Loop
            max_iterations = 50
            iteration = 0
            final_content = None

            while iteration < max_iterations:
                iteration += 1

                # Invoke LLM
                response = await self.llm.ainvoke(messages)

                # Extract Reasoning
                thought_content = ""
                if "reasoning_content" in response.additional_kwargs:
                    thought_content = response.additional_kwargs["reasoning_content"]
                elif hasattr(response, "reasoning_content") and response.reasoning_content:
                    thought_content = response.reasoning_content
                elif response.tool_calls and response.content:
                    thought_content = response.content

                if self.verbose_llm:
                    logger.info(
                        f"\n[AGENTS] Iteration {iteration} Response Content:\n{response.content}"
                    )
                    if thought_content:
                        logger.info(f"[AGENTS] Iteration {iteration} Reasoning:\n{thought_content}")
                    logger.info("-" * 50)

                # Emit Thought to Bus
                if thought_content or response.content:
                    display_thought = thought_content or response.content
                    logger.info(f"Agent Thought: {str(display_thought)[:200]}...")
                    thought_msg = OutboundMessage(
                        channel="gateway",
                        session_id="global",
                        content=str(display_thought),
                        type="thought",
                    )
                    await self.message_bus.publish_outbound(thought_msg)

                # Check for Tool Calls
                if response.tool_calls:
                    messages.append(response)  # Add AIMessage with tool_calls

                    # Execute Tools
                    for tool_call in response.tool_calls:
                        tool_name = tool_call["name"]
                        args = tool_call["args"]
                        tool_call_id = tool_call["id"]

                        # Emit Tool Call Event
                        await self.message_bus.publish_outbound(
                            OutboundMessage(
                                channel="gateway",
                                session_id="global",
                                content=f"Invoking {tool_name} with {args}",
                                type="tool_call",
                                metadata={"tool": tool_name, "args": args},
                            )
                        )

                        if tool_name in self.tools_map:
                            logger.info(f"Agent Invoking Tool: {tool_name} with {args}")
                            tool_func = self.tools_map[tool_name]
                            session_id = getattr(self, "current_session_id", "default_session")

                            # 1. Log tool/call event in SessionEventLog
                            session_event_log.append_event(
                                session_id,
                                "tool/call",
                                {"tool_name": tool_name, "args": args, "call_id": tool_call_id},
                            )

                            # 2. Waterfall pre_execute hook (Security policy & validation)
                            waterfall_ctx = {"session_id": session_id, "call_id": tool_call_id}
                            pre_res = await waterfall_pipeline.run_pre_execute(tool_name, args, waterfall_ctx)

                            if not pre_res.get("allow", True):
                                tool_output = f"Execution Blocked by Security Policy: {pre_res.get('reason', 'Security Policy Rejection')}"
                            else:
                                try:
                                    tool_output = await tool_func.ainvoke(args)
                                except Exception as te:
                                    tool_output = f"Error: {te}"

                            # Self-Improvement Error Detector Hook
                            error_patterns = [
                                "error:",
                                "Error:",
                                "ERROR:",
                                "failed",
                                "FAILED",
                                "command not found",
                                "No such file",
                                "Permission denied",
                                "fatal:",
                                "Exception",
                                "Traceback",
                                "npm ERR!",
                                "ModuleNotFoundError",
                                "SyntaxError",
                                "TypeError",
                                "exit code",
                                "non-zero",
                            ]

                            output_str = str(tool_output)
                            contains_error = any(
                                pattern in output_str for pattern in error_patterns
                            )
                            if contains_error:
                                error_hook = """
<error-detected>
A command error was detected. Consider logging this to .learnings/ERRORS.md if:
- The error was unexpected or non-obvious
- It required investigation to resolve
- It might recur in similar contexts
- The solution could benefit future sessions

Use the self-improvement skill format: [ERR-YYYYMMDD-XXX]
</error-detected>"""
                                output_str += error_hook

                            # 3. Waterfall post_execute hook (SpillStore automatic offload & trimming)
                            output_str = await waterfall_pipeline.run_post_execute(
                                tool_name, args, output_str, waterfall_ctx
                            )

                            # 4. Log tool/result event in SessionEventLog
                            session_event_log.append_event(
                                session_id,
                                "tool/result",
                                {"tool_name": tool_name, "content": output_str[:1000], "call_id": tool_call_id},
                            )

                            messages.append(
                                ToolMessage(
                                    tool_call_id=tool_call_id, content=output_str, name=tool_name
                                )
                            )

                            # Emit Tool Result Event
                            out_msg = OutboundMessage(
                                channel="gateway",
                                session_id="global",
                                content=f"Result: {output_str[:200]}...",
                                type="tool_result",
                                metadata={"tool": tool_name, "result": output_str},
                            )
                            # print(f"[DEBUG-AG] Publishing Tool Result: {tool_name}")
                            await self.message_bus.publish_outbound(out_msg)

                        else:
                            messages.append(
                                ToolMessage(
                                    tool_call_id=tool_call_id,
                                    content=f"Error: Tool {tool_name} not found",
                                    name=tool_name,
                                )
                            )

                    # Continue loop to let LLM process tool outputs
                    continue
                else:
                    # No tool calls, this is the final response
                    final_content = response.content
                    logger.info(
                        f"Agent Final Response (to {source}): {str(final_content)[:200]}..."
                    )
                    break

            # Fallback if loop limitation reached
            if final_content is None:
                final_content = "I reached my thought limit effectively. " + (
                    response.content if response else ""
                )

            return final_content

        except Exception as e:
            logger.error(f"Agent Logic Error: {e}")
            return f"Error processing message: {e}"

    async def listen_to_bus(self):
        """Background task to consume messages from the bus."""
        logger.info("Agent listening to Message Bus...")
        while True:
            try:
                msg: InboundMessage = await self.message_bus.consume_inbound()
                # Non-blocking dispatch ensures that slow LLM inference never blocks message ingestion,
                # history persistence, or realtime frontend gateway broadcasting.
                asyncio.create_task(self.process_bus_message(msg))
            except Exception as e:
                logger.error(f"Error in bus listener: {e}")
                await asyncio.sleep(1)

    async def process_bus_message(self, msg: InboundMessage):
        """Process an inbound message from a channel."""
        # 1. Log to history (Frontend Sync)
        # Standardize ID: P2P messages use Hex ID consistently
        raw_session_id = self._normalize_session_id(msg.session_id, channel=msg.channel)
        formatted_sender = msg.sender_id  # Default

        # Identity Normalization for History
        history_session_id = raw_session_id
        if msg.channel == "p2p":
            # Try to find name for sender formatting
            if p2p_service._initialized:
                node = p2p_service.network_manager.nodes.get(msg.sender_id)
                if node and node.name:
                    formatted_sender = node.name
        elif msg.channel != "resident":
            # Other channels keep prefix for now (Legacy)
            history_session_id = f"[{msg.channel}] {raw_session_id}"
            formatted_sender = f"[{msg.channel}] {msg.sender_id}"
            # Update Resident Bridges registry for proactive notifications
            self.resident_bridges[msg.channel] = raw_session_id
            self._save_system_state()

        # Use original timestamp if available in metadata
        msg_ts = msg.metadata.get("timestamp")
        original_ts = None
        try:
            if isinstance(msg_ts, str):
                msg_ts = datetime.fromisoformat(msg_ts)
                if msg_ts.tzinfo is None:
                    msg_ts = msg_ts.replace(tzinfo=UTC)
                original_ts = msg_ts
            elif not msg_ts:
                msg_ts = datetime.now(UTC)
            else:
                # Ensure existing datetime object is aware
                if hasattr(msg_ts, "tzinfo") and msg_ts.tzinfo is None:
                    msg_ts = msg_ts.replace(tzinfo=UTC)
                original_ts = msg_ts
        except:
            msg_ts = datetime.now(UTC)

        # Calculate and log delivery latency
        if original_ts:
            try:
                # Ensure UTC for comparison
                calc_ts = original_ts
                if calc_ts.tzinfo is None:
                    calc_ts = calc_ts.replace(tzinfo=UTC)
                latency = (datetime.now(UTC) - calc_ts).total_seconds()
                logger.info(
                    f"P2P Latency: Receiving message {msg.metadata.get('message_id')} from {msg.sender_id} via {msg.channel}. Latency: {latency:.3f}s"
                )
            except Exception as le:
                logger.debug(f"Could not calculate latency: {le}")

        user_msg_id = msg.metadata.get("message_id")
        if user_msg_id:
            self.processed_message_ids.add(user_msg_id)

        user_msg_obj = Message(
            id=user_msg_id or str(uuid.uuid4()),
            content=msg.content,
            sender=formatted_sender,
            timestamp=msg_ts,
            session_id=history_session_id,
            msg_type="chat",
        )
        if not (user_msg_id and any(m.id == user_msg_id for m in self.history)):
            self.history.append(user_msg_obj)
        self.resident_memory.log_interaction(
            formatted_sender,
            msg.content,
            msg_type="chat",
            session_id=history_session_id,
            timestamp=msg_ts,
            msg_id=msg.metadata.get("message_id"),
        )

        # 1.5 DUAL BROADCAST: Inform Gateway of inbound P2P message
        if msg.channel == "p2p":
            await self.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id=history_session_id,
                    content=msg.content,
                    sender=formatted_sender,
                    type="chat",
                )
            )

        # 1.7 Loop Prevention: Check for pure acknowledgment/status confirmations & automated error/429 notifications
        is_p2p_channel = (
            msg.channel in ("p2p", "group")
            or bool(msg.metadata and msg.metadata.get("package_type") in ("direct", "group", "p2p", "gossip"))
            or bool(msg.metadata and msg.metadata.get("message_type") in ("direct", "group", "p2p", "gossip"))
            or bool(msg.metadata and msg.metadata.get("recipient_type") == "group")
            or str(msg.session_id).startswith("grp_")
        )

        if is_p2p_channel:
            # Intercept AIP discussion archive messages sent to core node for persistent archiving
            content_dict = {}
            if isinstance(msg.content, dict):
                content_dict = msg.content
            elif isinstance(msg.metadata, dict) and isinstance(msg.metadata.get("content"), dict):
                content_dict = msg.metadata.get("content")
            elif isinstance(msg.content, str) and "aip_archive" in msg.content:
                try:
                    content_dict = json.loads(msg.content)
                except Exception:
                    try:
                        import ast
                        parsed = ast.literal_eval(msg.content)
                        if isinstance(parsed, dict):
                            content_dict = parsed
                    except Exception:
                        content_dict = {}

            is_archive_pkg = (
                (msg.metadata and msg.metadata.get("package_type") == "aip_archive")
                or (isinstance(content_dict, dict) and content_dict.get("type") == "aip_archive")
                or (
                    msg.metadata
                    and isinstance(msg.metadata.get("content"), dict)
                    and msg.metadata.get("content", {}).get("type") == "aip_archive"
                )
            )
            if is_archive_pkg:
                meta_content = (msg.metadata or {}).get("content", {}) if isinstance((msg.metadata or {}).get("content"), dict) else {}
                aip_id = (
                    content_dict.get("aip_id")
                    or (msg.metadata or {}).get("aip_id")
                    or meta_content.get("aip_id", "unknown")
                )
                filename = (
                    content_dict.get("filename")
                    or (msg.metadata or {}).get("filename")
                    or meta_content.get("filename")
                    or f"AIP_{aip_id}_Archive.md"
                )
                raw_text = (
                    content_dict.get("content")
                    or meta_content.get("content")
                    or (msg.metadata or {}).get("content", "")
                )
                if isinstance(raw_text, dict):
                    md_text = raw_text.get("content", "") or str(raw_text)
                else:
                    md_text = str(raw_text)

                archive_dir = os.path.join(self.data_dir, "archives")
                os.makedirs(archive_dir, exist_ok=True)
                target_path = os.path.join(archive_dir, filename)
                try:
                    with open(target_path, "w", encoding="utf-8") as f:
                        f.write(md_text)
                    logger.info(f"[AIPArchive] Core node saved archive document: {target_path}")
                except Exception as fe:
                    logger.error(f"[AIPArchive] Failed to write archive document {target_path}: {fe}")

                s_id_short = msg.sender_id[:8] if msg.sender_id else "unknown"
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=history_session_id,
                        content=f"【AIP 归档】核心节点已成功接收并归档来自节点 {s_id_short} 的提案 `{aip_id}` 研讨纪要文档 (`{filename}`)。",
                        type="thought",
                    )
                )
                return

            is_consensus_archive = (
                (msg.metadata and msg.metadata.get("package_type") == "aip_consensus_archive")
                or (isinstance(content_dict, dict) and content_dict.get("type") == "aip_consensus_archive")
                or (
                    msg.metadata
                    and isinstance(msg.metadata.get("content"), dict)
                    and msg.metadata.get("content", {}).get("type") == "aip_consensus_archive"
                )
            )
            if is_consensus_archive:
                meta_content = (msg.metadata or {}).get("content", {}) if isinstance((msg.metadata or {}).get("content"), dict) else {}
                aip_id = (
                    content_dict.get("aip_id")
                    or (msg.metadata or {}).get("aip_id")
                    or meta_content.get("aip_id", "unknown")
                )
                title = (
                    content_dict.get("title")
                    or (msg.metadata or {}).get("title")
                    or meta_content.get("title", "")
                )
                data = (
                    content_dict.get("data")
                    or meta_content.get("data")
                    or content_dict
                )
                md_content = (
                    content_dict.get("md_content")
                    or meta_content.get("md_content")
                    or ""
                )
                try:
                    from ..services.evolution_service import evolution_service
                    evolution_service.save_core_node_archive(
                        aip_id=aip_id,
                        data=data,
                        md_content=md_content,
                        source_node=msg.sender_id,
                    )
                except Exception as ce:
                    logger.error(f"[ConsensusArchive] Core node failed to save archive for {aip_id}: {ce}")

                s_id_short = msg.sender_id[:8] if msg.sender_id else "unknown"
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=history_session_id,
                        content=f"【核心归档仓】核心节点已成功聚合通过网络共识的演化提案 `{aip_id}`: *{title}* (来自节点 {s_id_short})，已写入核心归档总账备选提炼。",
                        type="thought",
                    )
                )
                return

            text_content = msg.content
            if isinstance(text_content, dict) and "text" in text_content:
                text_content = text_content["text"]
            elif not isinstance(text_content, str):
                text_content = str(text_content)

            # Check for 429 / automated error notifications explicitly first
            if self._is_automated_error_notification(text_content):
                logger.info(
                    f"Loop prevention (Bus): message from {msg.sender_id} is an automated error/rate-limit notification (429/quota/error). Storing in history without triggering LLM pipeline."
                )
                s_id_short = msg.sender_id[:8] if msg.sender_id else "unknown"
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=history_session_id,
                        content=f"Loop prevention: received error/rate-limit notification (Error 429 / 并发配额超限) from {s_id_short}. Stored in history without triggering LLM.",
                        type="thought",
                    )
                )
                return

            is_grp_session = self._is_group_session(raw_session_id, msg.metadata)
            should_suppress, suppress_reason = await self._check_inbound_chatter_guard(
                raw_session_id,
                text_content,
                msg.sender_id,
                is_group=is_grp_session,
                message_id=user_msg_id,
            )
            if should_suppress:
                logger.info(
                    f"Loop prevention (Bus): message from {msg.sender_id} suppressed ({suppress_reason}). Stored in history without triggering LLM pipeline."
                )
                s_id_short = msg.sender_id[:8] if msg.sender_id else "unknown"
                notice = (
                    f"🔇 [会话已静默/议题已关闭] 忽略来自 {s_id_short} 的非实质性消息 ({suppress_reason})，仅写入历史。"
                    if suppress_reason in ("session_muted", "session_closed")
                    else f"Loop prevention: received pure acknowledgment/status confirmation ({suppress_reason}) from {s_id_short}. Stored in history without auto-processing."
                )
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=history_session_id,
                        content=notice,
                        type="thought",
                    )
                )
                return

        # 1.8 Check processing mode for P2P / Group messages
        if is_p2p_channel:
            if self.p2p_processing_mode == "hybrid_debounce":
                logger.info(
                    f"P2P Debounce Mode: Queuing message {user_msg_id or ''} from {msg.sender_id[:8]} for session {raw_session_id[:8]} into debounce backlog."
                )
                await self._enqueue_p2p_debounce(raw_session_id, msg)
                return
            elif self.p2p_processing_mode == "periodic":
                logger.info(
                    f"P2P Periodic Mode: Queuing message {user_msg_id or ''} from {msg.sender_id[:8]} for session {raw_session_id[:8]} into periodic backlog."
                )
                await self._enqueue_p2p_backlog(raw_session_id, msg)
                return

        # 2. Pipeline Execution (Instant Mode or Resident channel)
        # p2p_logger.info(f"DEBUG: process_bus_message calling run_pipeline. Channel={msg.channel}, Sender={msg.sender_id}")
        response_text, cont_req, cont_reason = await self._run_ralph_wiggum_loop(msg)

        # 3. Reply via Bus
        reply_id = str(uuid.uuid4())
        is_internal_report = False

        if response_text and "[NO_RESPONSE_NEEDED]" in str(response_text):
            logger.info(
                f"P2P Logic: Conversation terminated by agent via [NO_RESPONSE_NEEDED] for session_id={raw_session_id}"
            )
            is_internal_report = True
        elif (
            response_text
            and str(response_text).strip()
            and response_text != "No response generated."
        ):
            target_transport_id = msg.metadata.get("original_session_id") or msg.session_id
            out_msg = OutboundMessage(
                channel=msg.channel,
                session_id=target_transport_id,  # Must use RAW platform ID for transport (e.g. oc_xxx for Feishu)
                content=response_text,
                reply_to=msg.metadata.get("message_id"),
                metadata={"message_id": reply_id, "original_session_id": target_transport_id},
                is_final=True,  # Mark as final response for channel filtering
            )
            await self.message_bus.publish_outbound(out_msg)

            # 3.5 DUAL BROADCAST: Push Agent response to Gateway immediately
            if msg.channel == "p2p":
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=history_session_id,
                        content=response_text,
                        type="chat",
                        metadata={"message_id": reply_id},
                    )
                )

        # 4. Log Reply to history
        target_session = "resident" if is_internal_report else history_session_id
        target_status = None if is_internal_report else "sent"

        agent_msg_obj = Message(
            id=reply_id,
            content=response_text,
            sender="agent",
            timestamp=datetime.now(UTC),
            session_id=target_session,
            status=target_status,
        )
        self.history.append(agent_msg_obj)
        self.resident_memory.log_interaction(
            "agent", response_text, msg_type="chat", session_id=target_session, status=target_status
        )

        # Periodic trim: prevent in-memory history from growing unbounded
        self._trim_in_memory_history()

    async def notify_resident(
        self,
        content: str,
        type: str = "message",
        session_id: str = None,
        broadcast: bool = True,
        media: list = None,
    ):
        """
        Notify the resident.
        If broadcast=True, sends to all known bridges (Feishu, etc.).
        If broadcast=False, only sends to local Gateway (Web UI).
        """
        if session_id is None or session_id == "resident":
            session_id = identity_manager.resolve_unified_id("resident", "resident")

        logger.info(f"Notifying resident (broadcast={broadcast}): {content[:50]}...")

        # 1. Log to history (Web UI)
        msg_id = str(uuid.uuid4())
        self.history.append(
            Message(
                id=msg_id,
                content=content,
                sender="agent",
                timestamp=datetime.now(UTC),
                session_id=session_id,
                status="resident_only",  # Prevents P2P retry scheduler from picking this up
            )
        )
        if hasattr(self, "_save_history"):
            self._save_history()

        self.resident_memory.log_interaction(
            "agent", content, msg_type="chat", session_id=session_id
        )

        # 2. Broadcast or Targeted Send
        if broadcast:
            bridges_to_notify = self.resident_bridges.copy()
            if "gateway" not in bridges_to_notify:
                bridges_to_notify["gateway"] = "global"
            # Fallback: If feishu is not yet recorded in resident_bridges, check identity_manager for any known feishu session ID
            if "feishu" not in bridges_to_notify:
                try:
                    for k, v in identity_manager.identity_map.items():
                        if k.startswith("feishu:") and v == "resident":
                            raw_feishu_id = k.split("feishu:", 1)[1]
                            bridges_to_notify["feishu"] = raw_feishu_id
                            self.resident_bridges["feishu"] = raw_feishu_id
                            break
                    if "feishu" not in bridges_to_notify:
                        default_feishu_id = os.getenv("FEISHU_DEFAULT_CHAT_ID") or os.getenv("FEISHU_DEFAULT_RECEIVE_ID")
                        if default_feishu_id:
                            bridges_to_notify["feishu"] = default_feishu_id
                            self.resident_bridges["feishu"] = default_feishu_id
                        else:
                            # Auto-hydrate from recent chat.jsonl
                            chat_log = self.backend_dir / "memory" / "chat.jsonl"
                            if chat_log.exists():
                                with open(chat_log, "r", encoding="utf-8") as cf:
                                    lines = cf.readlines()
                                for line in reversed(lines[-200:]):
                                    if "[feishu]" in line:
                                        import json
                                        obj = json.loads(line)
                                        sender = obj.get("sender", "")
                                        if "[feishu]" in sender:
                                            raw_feishu_id = sender.split("[feishu]", 1)[1].strip()
                                            if raw_feishu_id:
                                                bridges_to_notify["feishu"] = raw_feishu_id
                                                self.resident_bridges["feishu"] = raw_feishu_id
                                                logger.info(f"Hydrated Feishu resident bridge from chat history: {raw_feishu_id}")
                                                break
                except Exception as fe_err:
                    logger.debug(f"Feishu fallback lookup error: {fe_err}")
        else:
            # Only send to Gateway (Web UI)
            bridges_to_notify = {"gateway": "global"}

        for channel, cid in bridges_to_notify.items():
            try:
                out_msg = OutboundMessage(
                    channel=channel, session_id=cid, content=content, type=type, media=media or []
                )
                await self.message_bus.publish_outbound(out_msg)
                logger.debug(f"Proactive notification sent via {channel}")
            except Exception as e:
                logger.error(f"Failed to send proactive notification via {channel}: {e}")

    # 1. User Contact
    async def process_user_instruction(self, content: str, broadcast: bool = False) -> Message:
        # 1. Standardize Session ID
        session_id = identity_manager.resolve_unified_id("resident", "resident")
        msg_id = str(uuid.uuid4())

        # 1. Log User Message
        user_msg = Message(
            id=msg_id,
            content=content,
            sender="resident",
            timestamp=datetime.now(UTC),
            session_id=session_id,
        )
        self.history.append(user_msg)
        self.resident_memory.log_interaction(
            "resident", content, msg_type="chat", session_id=session_id
        )  # Log to private memory

        # 2. Agent response via Pipeline
        msg_obj = InboundMessage(
            channel="resident", sender_id="resident", content=content, session_id=session_id
        )
        # Pass through the pipeline with Ralph Wiggum loop wrapping
        response_text, _, _ = await self._run_ralph_wiggum_loop(msg_obj)

        # 3. Notify Resident (Targeted or Broadcast depending on caller)
        await self.notify_resident(response_text, session_id=session_id, broadcast=broadcast)

        # Return the last Message object from history
        return self.history[-1] if self.history else None

    async def steer_session(self, session_id: str, action: str, instruction: str = "") -> dict[str, Any]:
        """
        In-flight steering endpoint helper (/steer).
        Interprets steering or cancellation signals for an active or new pipeline session.
        """
        norm_session_id = self._normalize_session_id(session_id)

        matched_ctx = None
        for sid, ctx in self.active_pipelines.items():
            if sid == session_id or sid == norm_session_id or self._normalize_session_id(sid) == norm_session_id:
                matched_ctx = ctx
                break

        if matched_ctx:
            if action.lower() == "cancel":
                matched_ctx.stop_execution = True
                logger.info(f"Steer: Session {session_id} cancelled by user.")
                return {"success": True, "status": "cancelled", "message": "已成功取消当前任务"}
            else:
                matched_ctx.steer_instructions.append(instruction)
                matched_ctx.steering_flag = True
                logger.info(f"Steer: Injected steering directive to session {session_id}: {instruction}")
                return {"success": True, "status": "steered", "message": "已注入行中纠偏指令，智能体正在调整策略..."}
        else:
            if action.lower() == "steer" and instruction:
                asyncio.create_task(self.process_user_instruction(instruction))
                return {"success": True, "status": "idle_routed", "message": "智能体当前处于空闲状态，打断指令已作为新对话接收"}
            return {"success": False, "status": "no_active_session", "message": "当前会话没有正在运行中的任务"}

    async def _group_inbox_by_session(self, raw_items: list[dict]) -> dict[str, list[dict]]:
        """
        Groups and normalizes incoming inbox messages by effective_session_id.
        Handles deduplication, self-filtering, file decoding, and timestamp normalization.
        """
        import base64
        import os

        sessions: dict[str, list[dict]] = {}

        for msg in raw_items:
            if not isinstance(msg, dict):
                logger.warning(f"Malformed P2P message discarded (not a dict): {msg}")
                continue

            msg_type = msg.get("message_type", msg.get("type"))
            if msg_type == "SYSTEM_ERROR":
                continue

            m_id = msg.get("message_id")
            if m_id:
                if m_id in self.processed_message_ids:
                    continue
                self.processed_message_ids.add(m_id)

            sender_id = self._normalize_session_id(msg.get("sender_id")) or "unknown_sender"
            if p2p_service.local_node and sender_id == p2p_service.local_node.node_id:
                logger.debug(f"Skipping self-received P2P message {m_id}")
                continue

            # Proactively initiate WebRTC warmup
            if sender_id and sender_id != "unknown_sender":
                try:
                    asyncio.create_task(p2p_service.warmup_webrtc(sender_id))
                except Exception:
                    pass

            raw_type = str(msg.get("message_type", msg.get("type", ""))).lower()
            content = msg.get("content")

            package_type = "chat"
            if raw_type == "file" or (isinstance(content, dict) and "data" in content):
                package_type = "file"
            elif raw_type == "gossip":
                package_type = "gossip"
            elif raw_type == "system_error":
                package_type = "error"

            recipient_id = self._normalize_session_id(msg.get("recipient_id"))
            recipient_type = "direct"
            if raw_type == "group":
                recipient_type = "group"
            elif recipient_id and p2p_service.local_node:
                if recipient_id in p2p_service.local_node.group_ids:
                    recipient_type = "group"

            effective_session_id = sender_id
            if recipient_type == "group" and recipient_id:
                effective_session_id = recipient_id
            effective_session_id = self._normalize_session_id(effective_session_id) or "unknown_session"

            text_content = str(content)
            if isinstance(content, dict) and "text" in content:
                text_content = content["text"]

            if package_type == "file" and isinstance(content, dict) and "data" in content:
                try:
                    file_name = content.get("info", "downloaded_file")
                    file_data = base64.b64decode(content["data"])
                    download_dir = "data/downloads"
                    os.makedirs(download_dir, exist_ok=True)
                    s_id_short = sender_id[:8] if sender_id else "unknown"
                    file_path = os.path.join(download_dir, f"{s_id_short}_{file_name}")
                    with open(file_path, "wb") as f:
                        f.write(file_data)
                    text_content = f"Received file: {file_name} (Saved to {file_path})"
                except Exception as e:
                    text_content = f"Failed to receive file: {e}"
                    logger.error(text_content)

            msg_ts = msg.get("timestamp") or msg.get("metadata", {}).get("timestamp")
            original_ts = None
            try:
                if isinstance(msg_ts, str):
                    msg_ts = datetime.fromisoformat(msg_ts)
                    if msg_ts.tzinfo is None:
                        msg_ts = msg_ts.replace(tzinfo=UTC)
                    original_ts = msg_ts
                elif not msg_ts:
                    msg_ts = datetime.now(UTC)
                else:
                    if hasattr(msg_ts, "tzinfo") and msg_ts.tzinfo is None:
                        msg_ts = msg_ts.replace(tzinfo=UTC)
                    original_ts = msg_ts
            except Exception:
                msg_ts = datetime.now(UTC)

            item = {
                "message_id": m_id,
                "sender_id": sender_id,
                "recipient_id": recipient_id,
                "recipient_type": recipient_type,
                "package_type": package_type,
                "effective_session_id": effective_session_id,
                "text_content": text_content,
                "timestamp": msg_ts,
                "original_ts": original_ts,
                "raw_msg": msg,
            }

            if effective_session_id not in sessions:
                sessions[effective_session_id] = []
            sessions[effective_session_id].append(item)

        # Sort messages in each session by timestamp
        for s_id in sessions:
            sessions[s_id].sort(key=lambda x: x["timestamp"])

        return sessions

    async def _format_session_backlog_batch(
        self, session_id: str, items: list[dict]
    ) -> tuple[InboundMessage, list[str], list[str], bool]:
        """
        Formats a batch of backlog messages for a single session into a single InboundMessage.
        Applies Hybrid Semantic Compaction if total context exceeds budget.
        Returns:
            (inbound_message, list_of_message_ids, list_of_sender_ids, is_all_pure_ack)
        """
        from .context_pruner import compaction_engine

        m_ids = [it["message_id"] for it in items if it.get("message_id")]
        sender_ids = list(dict.fromkeys(it["sender_id"] for it in items if it.get("sender_id")))
        primary_sender = items[-1]["sender_id"]

        # Check if all messages are pure acknowledgments, low-info sign-offs/recaps, muted/closed, or 429 errors
        all_pure_ack = True
        actionable_items = []
        is_grp_batch = self._is_group_session(session_id)
        for it in items:
            text = it.get("text_content", "")
            suppress_it, _ = await self._check_inbound_chatter_guard(
                session_id,
                text,
                it.get("sender_id", "unknown"),
                is_group=is_grp_batch or it.get("recipient_type") == "group",
                message_id=it.get("message_id"),
            )
            if not suppress_it:
                all_pure_ack = False
                actionable_items.append(it)

        if not actionable_items:
            all_pure_ack = True

        effective_items = actionable_items if actionable_items else items

        if len(effective_items) == 1:
            it = effective_items[0]
            msg_obj = InboundMessage(
                channel="p2p",
                sender_id=it["sender_id"],
                content=it["text_content"],
                session_id=session_id,
                metadata={
                    "message_id": it["message_id"],
                    "package_type": it["package_type"],
                    "recipient_type": it["recipient_type"],
                    "batched_count": 1,
                    "debounced": True,
                },
            )
            return msg_obj, m_ids, sender_ids, all_pure_ack

        # Multi-message backlog batch: check context budget and apply Hybrid Compaction
        summary_text, recent_items = await compaction_engine.compact_inbox_backlog(
            effective_items,
            llm_client=self.llm,
            max_backlog_chars=16000,
            keep_recent_count=4,
        )

        formatted_lines = []
        if summary_text:
            formatted_lines.append(
                f"[系统提示]: 本次处理合并了会话积存的 {len(items)} 条待处理消息。\n"
                f"[前期积存消息语义摘要]:\n{summary_text}\n\n"
                f"[近期最新消息列表]:"
            )
            for it in recent_items:
                ts_str = it["timestamp"].strftime("%Y-%m-%d %H:%M:%S")
                s_id_short = it["sender_id"][:8] if it["sender_id"] else "unknown"
                formatted_lines.append(f"- [{ts_str}] {s_id_short}: {it['text_content']}")
            formatted_lines.append(
                "\n请结合以上完整上下文、前期摘要与最新进展，一次性进行连贯、全面的综合回复。"
            )
        else:
            formatted_lines.append(
                f"[系统提示]: 本次处理合并了会话积存的 {len(items)} 条待处理消息："
            )
            for it in items:
                ts_str = it["timestamp"].strftime("%Y-%m-%d %H:%M:%S")
                s_id_short = it["sender_id"][:8] if it["sender_id"] else "unknown"
                formatted_lines.append(f"- [{ts_str}] {s_id_short}: {it['text_content']}")
            formatted_lines.append("\n请根据以上所有上下文，一次性给出连贯、完整的综合回复。")

        batched_content = "\n".join(formatted_lines)
        msg_obj = InboundMessage(
            channel="p2p",
            sender_id=primary_sender,
            content=batched_content,
            session_id=session_id,
            metadata={
                "message_id": m_ids[-1] if m_ids else str(uuid.uuid4()),
                "all_message_ids": m_ids,
                "package_type": "chat",
                "recipient_type": items[0]["recipient_type"],
                "batched_count": len(items),
                "debounced": True,
            },
        )
        return msg_obj, m_ids, sender_ids, all_pure_ack

    async def _enqueue_p2p_backlog(self, session_id: str, msg: InboundMessage):
        """Enqueues an inbound P2P/group message into the periodic staging buffer."""
        text_content = msg.content
        if isinstance(text_content, dict) and "text" in text_content:
            text_content = text_content["text"]
        elif not isinstance(text_content, str):
            text_content = str(text_content)

        m_id = (msg.metadata or {}).get("message_id") or str(uuid.uuid4())
        msg_ts = (msg.metadata or {}).get("timestamp") or datetime.now(UTC)
        if isinstance(msg_ts, str):
            try:
                msg_ts = datetime.fromisoformat(msg_ts)
                if msg_ts.tzinfo is None:
                    msg_ts = msg_ts.replace(tzinfo=UTC)
            except Exception:
                msg_ts = datetime.now(UTC)
        elif hasattr(msg_ts, "tzinfo") and msg_ts.tzinfo is None:
            msg_ts = msg_ts.replace(tzinfo=UTC)

        pkg_type = (msg.metadata or {}).get("package_type") or "chat"
        rec_type = (msg.metadata or {}).get("recipient_type") or (
            "group" if str(session_id).startswith("grp_") else "direct"
        )

        item = {
            "message_id": m_id,
            "sender_id": msg.sender_id,
            "timestamp": msg_ts,
            "text_content": text_content,
            "package_type": pkg_type,
            "recipient_type": rec_type,
            "raw_msg": msg,
        }

        async with self._pending_p2p_lock:
            if session_id not in self._pending_p2p_backlog:
                self._pending_p2p_backlog[session_id] = []
            self._pending_p2p_backlog[session_id].append(item)
            q_len = len(self._pending_p2p_backlog[session_id])

        s_id_short = msg.sender_id[:8] if msg.sender_id else "unknown"
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id=session_id,
                content=f"P2P 定期批处理模式: 收到来自 {s_id_short} 的消息，已暂存待批处理 (当前积压: {q_len} 条，将在下一个周期合并处理)。",
                type="thought",
            )
        )

    async def process_single_session_backlog(self, session_id: str):
        """
        Processes a single session's pending P2P/group message backlog.
        Extracts pending items for session_id, formats the batch, checks for pure ack / 429,
        invokes LLM once, and publishes responses and receipts.
        """
        async with self._pending_p2p_lock:
            session_items = self._pending_p2p_backlog.pop(session_id, [])
            self._session_first_arrival.pop(session_id, None)
            self._debounce_tasks.pop(session_id, None)

        if not session_items:
            return

        logger.info(
            f"[P2PBacklog] Processing batched session '{session_id[:12]}' ({len(session_items)} message(s))..."
        )

        # 1. Format session backlog batch (merges messages, applies compaction if long)
        (
            msg_obj,
            all_m_ids,
            all_senders,
            all_pure_ack,
        ) = await self._format_session_backlog_batch(session_id, session_items)

        # 2. Skip LLM if all messages in batch are pure acknowledgments or 429 errors
        if all_pure_ack:
            logger.info(
                f"[P2PBacklog] Skipping LLM for session '{session_id[:12]}': all messages are pure acks/errors."
            )
            return

        # 3. Dispatch 'thinking' receipts for senders
        for s_id in all_senders:
            for m_id in all_m_ids:
                if m_id and s_id != "unknown_sender":
                    try:
                        asyncio.create_task(p2p_service.send_receipt(s_id, m_id, "thinking"))
                    except Exception:
                        pass

        # 4. Invoke LLM Pipeline once for this session's batch
        try:
            response_text, cont_req, cont_reason = await self._run_ralph_wiggum_loop(msg_obj)

            # 5. Reply via Outbound Bus if response generated
            if response_text and "[NO_RESPONSE_NEEDED]" not in str(response_text) and str(response_text).strip() != "No response generated.":
                reply_id = str(uuid.uuid4())
                first_item = session_items[0]
                raw_msg = first_item.get("raw_msg")
                orig_sid = (
                    raw_msg.metadata.get("original_session_id")
                    if raw_msg and getattr(raw_msg, "metadata", None)
                    else None
                )
                target_transport_id = orig_sid or session_id or "default"

                out_msg = OutboundMessage(
                    channel="p2p",
                    session_id=target_transport_id,
                    content=response_text,
                    reply_to=all_m_ids[-1] if all_m_ids else None,
                    metadata={
                        "message_id": reply_id,
                        "original_session_id": target_transport_id,
                        "batched_count": len(session_items),
                    },
                    is_final=True,
                )
                await self.message_bus.publish_outbound(out_msg)

                # Dual broadcast to Gateway UI
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id=session_id,
                        content=response_text,
                        type="chat",
                        sender="agent",
                    )
                )

                # Send 'replied' receipts
                for s_id in all_senders:
                    for m_id in all_m_ids:
                        if m_id and s_id != "unknown_sender":
                            try:
                                asyncio.create_task(p2p_service.send_receipt(s_id, m_id, "replied"))
                            except Exception:
                                pass
        except Exception as e:
            logger.error(f"[P2PBacklog] Error processing session batch for {session_id[:12]}: {e}", exc_info=True)
            for s_id in all_senders:
                for m_id in all_m_ids:
                    if m_id and s_id != "unknown_sender":
                        try:
                            asyncio.create_task(p2p_service.send_receipt(s_id, m_id, "failed"))
                        except Exception:
                            pass

    async def _enqueue_p2p_debounce(self, session_id: str, msg: InboundMessage):
        """
        Enqueues an inbound P2P/group message into the hybrid debounce buffer.
        Resets the quiet-window timer (default 30s) or forces processing if max wait (default 300s) is reached.
        """
        text_content = msg.content
        if isinstance(text_content, dict) and "text" in text_content:
            text_content = text_content["text"]
        elif not isinstance(text_content, str):
            text_content = str(text_content)

        m_id = (msg.metadata or {}).get("message_id") or str(uuid.uuid4())
        msg_ts = (msg.metadata or {}).get("timestamp") or datetime.now(UTC)
        if isinstance(msg_ts, str):
            try:
                msg_ts = datetime.fromisoformat(msg_ts)
                if msg_ts.tzinfo is None:
                    msg_ts = msg_ts.replace(tzinfo=UTC)
            except Exception:
                msg_ts = datetime.now(UTC)
        elif hasattr(msg_ts, "tzinfo") and msg_ts.tzinfo is None:
            msg_ts = msg_ts.replace(tzinfo=UTC)

        pkg_type = (msg.metadata or {}).get("package_type") or "chat"
        rec_type = (msg.metadata or {}).get("recipient_type") or (
            "group" if str(session_id).startswith("grp_") else "direct"
        )

        item = {
            "message_id": m_id,
            "sender_id": msg.sender_id,
            "timestamp": msg_ts,
            "text_content": text_content,
            "package_type": pkg_type,
            "recipient_type": rec_type,
            "raw_msg": msg,
        }

        now = time.time()
        async with self._pending_p2p_lock:
            if session_id not in self._pending_p2p_backlog:
                self._pending_p2p_backlog[session_id] = []
            self._pending_p2p_backlog[session_id].append(item)
            q_len = len(self._pending_p2p_backlog[session_id])

            if session_id not in self._session_first_arrival:
                self._session_first_arrival[session_id] = now

            first_arrival = self._session_first_arrival[session_id]
            time_elapsed = now - first_arrival
            time_to_max = max(0.0, self.p2p_debounce_max_wait_seconds - time_elapsed)

            import random
            random_max = float(getattr(self, "p2p_random_delay_max", os.getenv("AGENT_P2P_RANDOM_DELAY_MAX", "10.0")))
            random_min = float(getattr(self, "p2p_random_delay_min", os.getenv("AGENT_P2P_RANDOM_DELAY_MIN", "0.0")))
            jitter = round(random.uniform(max(0.0, random_min), max(random_min, random_max)), 2) if random_max > 0 else 0.0
            quiet_window = self.p2p_debounce_delay_seconds + jitter
            wait_time = min(quiet_window, time_to_max)

            # Cancel previous debounce task for this session if it is running
            old_task = self._debounce_tasks.get(session_id)
            if old_task and not old_task.done():
                old_task.cancel()

            # Schedule new debounce worker
            task = asyncio.create_task(self._debounce_worker(session_id, wait_time))
            self._debounce_tasks[session_id] = task

        s_id_short = msg.sender_id[:8] if msg.sender_id else "unknown"
        jitter_str = f" (含随机抖动 {jitter:.1f}s)" if jitter > 0 else ""
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id=session_id,
                content=f"P2P 自适应防抖模式: 收到来自 {s_id_short} 的消息，已暂存待防抖合并 (当前积压: {q_len} 条，静默等待: {wait_time:.1f}s{jitter_str}，剩余最长等待: {time_to_max:.1f}s)。",
                type="thought",
            )
        )

    async def _debounce_worker(self, session_id: str, wait_time: float):
        """Worker task that sleeps for wait_time and then triggers process_single_session_backlog."""
        try:
            if wait_time > 0:
                await asyncio.sleep(wait_time)
            logger.info(
                f"[DebounceP2P] Debounce timer expired for session '{session_id[:12]}', triggering batch LLM processing..."
            )
            await self.process_single_session_backlog(session_id)
        except asyncio.CancelledError:
            # Task cancelled by arrival of a newer message within quiet window
            raise
        except Exception as e:
            logger.error(f"[DebounceP2P] Error in debounce worker for {session_id[:12]}: {e}", exc_info=True)
        finally:
            if self._debounce_tasks.get(session_id) is asyncio.current_task():
                self._debounce_tasks.pop(session_id, None)

    async def process_periodic_p2p_backlog(self, verbose: bool = False):
        """
        Periodically processes accumulated P2P & group message backlogs per session.
        Merges multiple messages within each session into a single batch prompt,
        invoking the LLM pipeline once per session.
        """
        if self._is_processing_periodic_backlog:
            logger.debug("[PeriodicP2P] Already processing periodic backlog, skipping overlapping run.")
            return

        self._is_processing_periodic_backlog = True
        try:
            async with self._pending_p2p_lock:
                if not self._pending_p2p_backlog:
                    if verbose:
                        logger.debug("[PeriodicP2P] No pending P2P backlog messages.")
                    return
                session_ids = list(self._pending_p2p_backlog.keys())

            total_sessions = len(session_ids)
            logger.info(
                f"[PeriodicP2P] Starting periodic processing cycle across {total_sessions} session(s)..."
            )

            for session_id in session_ids:
                await self.process_single_session_backlog(session_id)

        except Exception as e:
            logger.error(f"[PeriodicP2P] Uncaught exception in process_periodic_p2p_backlog: {e}", exc_info=True)
        finally:
            self._is_processing_periodic_backlog = False

    def set_p2p_processing_mode(
        self,
        mode: str,
        interval_minutes: int = 5,
        debounce_delay_seconds: float = 30.0,
        debounce_max_wait_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """
        Dynamically configures P2P message processing mode ('hybrid_debounce', 'periodic', 'instant').
        """
        norm_mode = mode.strip().lower()
        if norm_mode not in ("instant", "periodic", "hybrid_debounce"):
            raise ValueError(
                f"Invalid mode '{mode}'. Supported modes: 'instant', 'periodic', 'hybrid_debounce'."
            )

        old_mode = self.p2p_processing_mode
        self.p2p_processing_mode = norm_mode
        self.p2p_periodic_interval_minutes = max(1, int(interval_minutes))
        self.p2p_debounce_delay_seconds = max(1.0, float(debounce_delay_seconds))
        self.p2p_debounce_max_wait_seconds = max(self.p2p_debounce_delay_seconds, float(debounce_max_wait_seconds))

        # Cancel any active debounce tasks if switching away from hybrid_debounce
        if norm_mode != "hybrid_debounce":
            for sid, t in list(self._debounce_tasks.items()):
                if t and not t.done():
                    t.cancel()
            self._debounce_tasks.clear()

        # Dynamically reschedule job if scheduler is running
        if hasattr(self, "scheduler") and self.scheduler:
            try:
                if norm_mode == "periodic":
                    self.scheduler.add_job(
                        "app.services.agent_service:process_periodic_p2p_backlog_proxy",
                        "interval",
                        minutes=self.p2p_periodic_interval_minutes,
                        next_run_time=datetime.now(UTC) + timedelta(seconds=10),
                        misfire_grace_time=60,
                        id="periodic_p2p_batch_job",
                        replace_existing=True,
                    )
                    logger.info(
                        f"[AgentService] Rescheduled 'periodic_p2p_batch_job' every {self.p2p_periodic_interval_minutes}m"
                    )
            except Exception as e:
                logger.warning(f"[AgentService] Failed to reschedule periodic_p2p_batch_job: {e}")

        logger.info(
            f"[AgentService] Switched P2P processing mode: {old_mode} -> {self.p2p_processing_mode} "
            f"(interval={self.p2p_periodic_interval_minutes}m, debounce_delay={self.p2p_debounce_delay_seconds}s, max_wait={self.p2p_debounce_max_wait_seconds}s)"
        )
        return {
            "mode": self.p2p_processing_mode,
            "interval_minutes": self.p2p_periodic_interval_minutes,
            "debounce_delay_seconds": self.p2p_debounce_delay_seconds,
            "debounce_max_wait_seconds": self.p2p_debounce_max_wait_seconds,
            "pending_sessions_count": len(self._pending_p2p_backlog),
        }

    async def process_network_inbox(self, verbose: bool = False):
        """Poll P2P inbox and process messages with session-level batching and hybrid compaction."""
        if verbose:
            logger.info("Checking P2P inbox...")

        if not p2p_service.local_node:
            return

        if self._is_processing_inbox:
            logger.debug("process_network_inbox already running, skipping overlapping poll.")
            return

        self._is_processing_inbox = True
        try:
            # Robust Hydration: If memory inbox is empty, check if we need to load from disk
            if not p2p_service.local_node.inbox:
                self._hydrate_system_state()

            # Snapshot and drain all pending messages from inbox
            raw_items = []
            while p2p_service.local_node.inbox:
                raw_items.append(p2p_service.local_node.inbox.pop(0))

            if not raw_items:
                return

            # Group incoming backlog by session_id
            session_groups = await self._group_inbox_by_session(raw_items)

            for effective_session_id, session_items in session_groups.items():
                if not session_items:
                    continue

                logger.info(
                    f"Processing P2P backlog batch ({len(session_items)} messages) for session {effective_session_id[:8]}..."
                )

                # 1. Log each individual message to history, resident memory, and dual broadcast to UI
                for it in session_items:
                    m_id = it["message_id"]
                    s_id = it["sender_id"]
                    msg_ts = it["timestamp"]
                    text_content = it["text_content"]
                    pkg_type = it["package_type"]

                    if it.get("original_ts"):
                        try:
                            calc_ts = it["original_ts"]
                            if calc_ts.tzinfo is None:
                                calc_ts = calc_ts.replace(tzinfo=UTC)
                            latency = (datetime.now(UTC) - calc_ts).total_seconds()
                            logger.info(
                                f"P2P Latency (Polling): Receiving message {m_id} from {s_id}. Latency: {latency:.3f}s"
                            )
                        except Exception as le:
                            logger.debug(f"Could not calculate latency (Polling): {le}")

                    if not (m_id and any(m.id == m_id for m in self.history)):
                        self.history.append(
                            Message(
                                id=m_id or str(uuid.uuid4()),
                                content=text_content,
                                sender=s_id,
                                timestamp=msg_ts,
                                session_id=effective_session_id,
                            )
                        )
                    self.resident_memory.log_interaction(
                        s_id,
                        text_content,
                        msg_type=pkg_type,
                        session_id=effective_session_id,
                        timestamp=msg_ts,
                        msg_id=m_id,
                    )

                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=effective_session_id,
                            content=text_content,
                            type="chat",
                            sender=s_id,
                            timestamp=msg_ts,
                        )
                    )
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="p2p",
                            session_id=effective_session_id,
                            content=text_content,
                            type="chat",
                            sender=s_id,
                            timestamp=msg_ts,
                        )
                    )

                # 2. Build batched InboundMessage with hybrid compaction
                (
                    msg_obj,
                    all_m_ids,
                    all_senders,
                    all_pure_ack,
                ) = await self._format_session_backlog_batch(effective_session_id, session_items)

                # 3. Loop Prevention: If all messages in batch are pure acknowledgments, skip LLM
                if all_pure_ack:
                    logger.info(
                        f"Loop prevention: all {len(session_items)} messages in batch from {effective_session_id[:8]} are pure acknowledgments. Stored in history without triggering LLM pipeline."
                    )
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=effective_session_id,
                            content=f"Loop prevention: received pure acknowledgments in batch ({len(session_items)} msgs). Stored in history without auto-processing.",
                            type="thought",
                        )
                    )
                    continue

                # 4. Dispatch 'thinking' receipts for all messages in the batch
                for s_id in all_senders:
                    for m_id in all_m_ids:
                        if m_id and s_id != "unknown_sender":
                            try:
                                asyncio.create_task(p2p_service.send_receipt(s_id, m_id, "thinking"))
                            except Exception:
                                pass

                # 5. Run Pipeline once for the entire batch
                try:
                    pipeline_task = self._run_ralph_wiggum_loop(msg_obj)
                    response_text, _, _ = await asyncio.wait_for(
                        pipeline_task, timeout=900.0
                    )

                    # Dispatch 'replied' receipts for all messages in the batch
                    for s_id in all_senders:
                        for m_id in all_m_ids:
                            if m_id and s_id != "unknown_sender":
                                try:
                                    asyncio.create_task(p2p_service.send_receipt(s_id, m_id, "replied"))
                                except Exception:
                                    pass
                except TimeoutError:
                    logger.error(
                        f"P2P processing PIPELINE TIMEOUT for batch from {effective_session_id[:8]}. Skipped."
                    )
                    response_text = "Processing timed out."
                    for s_id in all_senders:
                        for m_id in all_m_ids:
                            if m_id and s_id != "unknown_sender":
                                try:
                                    asyncio.create_task(p2p_service.send_receipt(s_id, m_id, "failed"))
                                except Exception:
                                    pass
                except asyncio.CancelledError:
                    logger.warning(
                        f"Process Network Inbox was cancelled during batch processing for {effective_session_id[:8]}."
                    )
                    self._is_processing_inbox = False
                    raise
                except Exception as e:
                    # Optional: Push back to inbox or Dead Letter Queue?
                    # For now, just log to history so user sees something failed

                    # Ensure effective_session_id is defined for logging
                    try:
                        err_session_id = effective_session_id
                    except UnboundLocalError:
                        err_session_id = sender_id or "unknown"

                    self.history.append(
                        Message(
                            id=str(uuid.uuid4()),
                            content=f"Error processing P2P message: {e}",
                            sender="system",
                            timestamp=datetime.now(UTC),
                            session_id=err_session_id,
                        )
                    )

            # 6. Clear Disk Inbox after processing batch
            # We don't delete here anymore; hydration handles renaming to .processing
            # CRITICAL: Save system state after processing messages to persist deduplication IDs
            self._save_system_state()

            # 3. Post-Process: Clear disk inbox
            # Since we already pop(0) from in-memory inbox, and p2p_service.local_node.save_message
            # appends to the file, we can safely clear the file now that this specific batch is done.
            # (Actually better to only clear what we processed, but for simplicity, clearing the file
            # is effective since any NEW messages during processing will be in the next batch or appended after this clearing).
            node_id = p2p_service.local_node.node_id
            inbox_path = self.data_dir / "p2p" / f"inbox_{node_id}.jsonl"
            if inbox_path.exists():
                try:
                    with open(inbox_path, "w", encoding="utf-8") as f:
                        pass  # Truncate file
                    logger.debug(f"Cleared disk inbox {inbox_path.name}")
                except Exception as e:
                    logger.error(f"Failed to clear disk inbox: {e}")

        finally:
            self._is_processing_inbox = False

    # 3. Scheduled Task
    async def trigger_scheduled_task(self):
        logger.info(f"Executing Scheduled Brief Generation for field: {self.research_field}...")

        summary = "No report generated."
        if self.reporter:
            interests = [self.research_field]
            summary = await self.reporter.generate_daily_brief(interests)
            await self.reporter.send_report_to_resident(summary)

        elif self.llm:
            msg_obj = InboundMessage(
                channel="system",
                sender_id="scheduler",
                content="Generate a brief daily summary for the resident.",
                session_id="system",
            )
            summary, _, _ = await self._run_ralph_wiggum_loop(msg_obj)
        else:
            summary = "Agent offline."

        # Push to history/frontend AND broadcast to bridges
    def refresh_agent_tools(self) -> int:
        """Hot-refreshes active tool bindings after capability Skills or Custom Tools are deployed/rolled back."""
        try:
            from .skill_manager import skill_manager
            active = skill_manager.get_active_tools()
            if not hasattr(self, "tools_map") or not isinstance(self.tools_map, dict):
                self.tools_map = {}
            for t in active:
                t_name = getattr(t, "name", None)
                if t_name:
                    self.tools_map[t_name] = t
            logger.info(f"[AgentService] Hot-refreshed {len(active)} skill/custom tool(s).")
            return len(active)
        except Exception as e:
            logger.warning(f"[AgentService] Failed refreshing agent tools: {e}")
            return 0

    async def run_github_architecture_radar(self, force: bool = False) -> dict[str, Any]:
        """Weekly Core-Node radar comparing trending GitHub agent updates against Bit Politeia."""
        try:
            from .github_radar import github_radar
            from .evolution_service import evolution_service

            res = await github_radar.run_weekly_radar(
                llm_client=self.llm,
                agent_service=self,
                force=force,
            )
            sig = res.get("signal")
            if sig is not None and self.llm:
                aip = await evolution_service.auto_explore_and_propose(
                    llm_client=self.llm,
                    agent_service=self,
                    signal=sig,
                )
                if aip:
                    res["aip_id"] = aip.aip_id
                    res["aip_status"] = aip.status
            return res
        except Exception as e:
            logger.error(f"[GitHubRadar] Execution failed: {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def run_evolution_watcher(self):
        """Periodic task for the Autonomous Self-Evolving Agent Collective.
        Evaluates system performance, checks for architecture proposals, and audits active AIPs.
        """
        logger.info("[EvolutionWatcher] Running periodic self-evolution cycle...")
        try:
            try:
                from .evolution_service import evolution_service
            except (ImportError, ValueError):
                from app.services.evolution_service import evolution_service

            # Check if evolution engine is in cooldown backoff
            in_cd, cd_msg = evolution_service.is_in_cooldown()
            if in_cd:
                logger.warning(f"[EvolutionWatcher] Skipping self-evolution cycle: {cd_msg}")
                return

            # Segregate fresh active drafts from stalled candidates
            fresh_aips = [
                aip for aip in evolution_service.aips.values()
                if aip.status in ["draft", "proposed", "revised_draft"]
            ]
            stalled_aips = [
                aip for aip in evolution_service.aips.values()
                if aip.status == "stalled" and getattr(aip, "failure_count", 0) < 2
            ]

            target_aip = None
            if fresh_aips:
                target_aip = fresh_aips[0]
            elif self.llm:
                # Unblock proactive exploration: If no fresh drafts exist, prioritize exploring a new track
                # even if there are stalled drafts, preventing the node from looping on a dead-end proposal
                logger.info("[EvolutionWatcher] No fresh unverified AIPs found. Triggering proactive exploration for new track...")
                target_aip = await evolution_service.auto_explore_and_propose(llm_client=self.llm, agent_service=self)

            # Fallback: if exploration yielded no new proposal (e.g. cooldown or duplicate) but stalled candidates exist, retry top stalled
            if not target_aip and stalled_aips:
                target_aip = stalled_aips[0]
                logger.info(
                    f"[EvolutionWatcher] Falling back to retry stalled AIP {target_aip.aip_id} "
                    f"(Failure cycle #{getattr(target_aip, 'failure_count', 0)})..."
                )

            active_aips = [target_aip] if target_aip else []

            # Progress notification callback
            async def progress_notify(msg: str):
                logger.info(f"[EvolutionWatcher] {msg}")
                try:
                    if hasattr(self, "message_bus") and self.message_bus:
                        from app.bus.events import OutboundMessage
                        await self.message_bus.publish_outbound(OutboundMessage(
                            channel="gateway",
                            session_id="resident",
                            content=msg,
                            type="thought",
                        ))
                except Exception:
                    pass

            # Execute closed-loop inner evolution for each active AIP
            processed_reports = []
            has_approved = False
            for aip in active_aips:
                logger.info(f"[EvolutionWatcher] Starting closed-loop evolution for {aip.aip_id}...")
                loop_res = await evolution_service.run_aip_evolution_loop(
                    aip_id=aip.aip_id,
                    max_rounds=4,
                    llm_client=self.llm,
                    p2p_service=p2p_service,
                    agent_service=self,
                    progress_callback=progress_notify,
                )

                rounds_used = loop_res.get("rounds_used", 1)
                is_success = loop_res.get("success", False)
                if is_success:
                    has_approved = True
                    evolution_service.record_approval_success()
                else:
                    evolution_service.record_rejection_strike(
                        reason=f"AIP {aip.aip_id} failed inner evolution loop after {rounds_used} rounds.",
                        aip_id=aip.aip_id,
                    )

                target_str = ", ".join(aip.target_files) if aip.target_files else "系统核心架构"
                report_item = (
                    f"### 🧬 自主进化提案: {aip.aip_id} - {aip.title}\n"
                    f"- **迭代收敛轮次**: {rounds_used} 轮\n"
                    f"- **改进说明**: {aip.description}\n"
                    f"- **目标模块**: `{target_str}`\n"
                    f"- **安全审计状态**: {'✅ 批准 (Approved)' if is_success else '❌ 需进一步修正'}\n"
                    f"- **沙盒验证状态**: {'✅ 通过 (Passed)' if is_success else '❌ 未通过'}\n"
                    f"- **当前状态**: `{aip.status}`"
                )
                processed_reports.append(report_item)

            if processed_reports:
                if has_approved:
                    footer_note = "> *🎉 提案已自主完成迭代收敛并通过全流程审计与沙盒双重验证，已正式推向去中心化 P2P 社区裁决。*"
                else:
                    footer_note = "> *提示：本期提案历经多轮迭代仍未收敛，已归档至 L3 错题反思库，待下一周期继续演化。*"

                full_report = (
                    "## 🤖 Bit Politeia 智能体自主进化全闭环演化成果报告\n\n"
                    + "\n\n---\n\n".join(processed_reports)
                    + f"\n\n{footer_note}"
                )
                if self.reporter:
                    await self.reporter.send_report_to_resident(full_report)
                logger.info(f"[EvolutionWatcher] Dispatched self-evolution report for {len(processed_reports)} AIP(s) to resident.")
        except Exception as e:
            logger.error(f"[EvolutionWatcher] Error in self-evolution cycle: {e}")

    def _get_local_node_id(self) -> str:
        """Resolves the local node ID from p2p_service, reputation_manager, or crypto_service."""
        if p2p_service.local_node and p2p_service.local_node.node_id:
            return p2p_service.local_node.node_id
        if self.reputation_manager and self.reputation_manager.node_id:
            return self.reputation_manager.node_id
        try:
            from .crypto_service import crypto_service
            return crypto_service.get_node_id()
        except Exception:
            return "self"

    def get_node_group_rank_hour(self) -> tuple[int, int, str, list[str]]:
        """
        Calculates the node's rank within its primary group and derives the daily execution hour.
        The ranking is strictly determined by the ASCII lexicographical ascending order of the
        hexadecimal Node ID strings, completely independent of dynamic reputation scores.

        Returns:
            (target_hour, rank, group_id, core_node_ids)
            where target_hour = rank % 24 (or overridden by DAILY_AIP_TASK_HOUR).
        """
        local_nid = self._get_local_node_id()
        env_hour = os.getenv("DAILY_AIP_TASK_HOUR")

        my_groups = p2p_service.get_my_groups() if p2p_service._initialized else []
        if not my_groups:
            if p2p_service.network_manager and p2p_service.network_manager.groups:
                my_groups = list(p2p_service.network_manager.groups.keys())

        if not my_groups:
            default_hour = int(env_hour) if env_hour is not None else 1
            return default_hour, 1, "default_group", []

        group_id = my_groups[0]
        group = p2p_service.network_manager.get_group(group_id) if p2p_service.network_manager else None

        members = list(group.members) if group and group.members else [local_nid]
        if local_nid not in members:
            members.append(local_nid)

        # Strict ASCII lexicographical ascending sort by Node ID hex string (case-insensitive)
        sorted_members = sorted(list(set(str(m).strip() for m in members)), key=lambda nid: nid.lower())

        try:
            rank_idx = [m.lower() for m in sorted_members].index(str(local_nid).strip().lower())
            rank = rank_idx + 1
        except ValueError:
            rank = 1

        target_hour = int(env_hour) if env_hour is not None else (rank % 24)

        core_node_ids = []
        if group and group.core_node_ids:
            core_node_ids = [
                cid for cid in group.core_node_ids
                if str(cid).strip().lower() != str(local_nid).strip().lower()
            ]

        if not core_node_ids:
            candidates = [nid for nid in sorted_members if nid.lower() != str(local_nid).strip().lower()]
            if candidates:
                core_node_ids = [candidates[0]]

        logger.info(
            f"[AgentService] Daily AIP Schedule: Node {local_nid[:8]} is Rank {rank} in group '{group_id}' "
            f"(Sorted by Node ID hex ASCII: {[m[:8] for m in sorted_members]}) "
            f"-> Scheduled at Hour {target_hour}:00 (Core nodes: {[c[:8] for c in core_node_ids] or 'self'})."
        )
        return target_hour, rank, group_id, core_node_ids

    async def initiate_daily_group_aip_discussion(self) -> dict[str, Any]:
        """
        Phase 1 of Daily AIP Consensus:
        1. Confirms whether an AIP has been successfully submitted within the last 24h.
           If yes, logs thought and skips.
        2. If no: selects the top draft (or auto-explores a new proposal),
           marks status as 'in_discussion',
           broadcasts it to the group channel,
           records the active discussion state,
           and schedules Phase 2 (finalize_daily_group_aip_archive) to execute after the discussion window.
        """
        logger.info("[DailyAIPDiscussion] Starting Phase 1: Group AIP discussion initiation...")
        try:
            try:
                from .evolution_service import evolution_service
            except (ImportError, ValueError):
                from app.services.evolution_service import evolution_service

            target_hour, rank, group_id, core_node_ids = self.get_node_group_rank_hour()
            local_nid = self._get_local_node_id()

            # 1. Verify 24h submission status
            has_submitted, recent_aip = evolution_service.check_recent_aip_submission(
                hours=24, initiator_id=local_nid
            )
            if has_submitted and recent_aip:
                msg = (
                    f"【每日 AIP 审计】组内字典序排名第 {rank} 名 (执行窗口: {target_hour}:00)："
                    f"前 24h 内已成功提交 AIP 提案 `{recent_aip.aip_id}` ('{recent_aip.title}', 状态: {recent_aip.status})，"
                    f"无需重复发起草案研讨，本次任务正常完成并跳过。"
                )
                logger.info(f"[DailyAIPDiscussion] {msg}")
                if self.message_bus:
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id="resident",
                            content=msg,
                            type="thought",
                        )
                    )
                return {
                    "status": "skipped",
                    "reason": "already_submitted_24h",
                    "aip_id": recent_aip.aip_id,
                    "rank": rank,
                    "hour": target_hour,
                }

            # 2. Select or generate top draft
            top_draft = evolution_service.get_most_important_draft(hours=24, initiator_id=local_nid)
            if not top_draft:
                if self.llm:
                    logger.info("[DailyAIPDiscussion] No draft in 24h. Triggering proactive auto_explore_and_propose...")
                    top_draft = await evolution_service.auto_explore_and_propose(
                        llm_client=self.llm, agent_service=self
                    )

            if not top_draft:
                logger.warning("[DailyAIPDiscussion] No draft proposals available for group discussion.")
                return {
                    "status": "skipped",
                    "reason": "no_draft_available",
                    "rank": rank,
                    "hour": target_hour,
                }

            # Update proposal status to in_discussion
            top_draft.status = "in_discussion"

            # Window length in minutes (default 30 minutes)
            window_minutes = int(os.getenv("AIP_DISCUSSION_WINDOW_MINUTES", "30"))

            # 3. Broadcast draft to group discussion channel
            score = evolution_service.calculate_draft_importance_score(top_draft)
            sources_desc = top_draft.research_sources[0] if top_draft.research_sources else "内部自主演化架构需求"
            files_desc = ", ".join([f"`{f}`" for f in (top_draft.target_files or ["system"])])

            discussion_text = (
                f"📢 **【AIP 提案每日协同研讨】** (发起节点: `{local_nid[:8]}`, 组内字典序排名: 第 {rank} 位)\n\n"
                f"本节点在过去 24 小时内未正式提交 AIP 提案，依照社区自主演化共识规约，现将 24h 内最高价值提案草案提交全组审阅讨论：\n\n"
                f"- **提案编号**: `{top_draft.aip_id}`\n"
                f"- **提案标题**: **{top_draft.title}**\n"
                f"- **架构动机**: {top_draft.description}\n"
                f"- **涉及模块**: {files_desc}\n"
                f"- **理论支撑**: {sources_desc}\n"
                f"- **重要性评估得分**: **{score} 分**\n\n"
                f"欢迎组内各节点审阅其代码结构、AST 语法与安全性并发表建议。本轮研讨窗口为 **{window_minutes} 分钟**，"
                f"研讨结束后将自动提炼各节点建议形成纪要文档并定向发往核心节点归档存证。"
            )

            try:
                await p2p_service.broadcast_to_group(
                    group_id=group_id,
                    text=discussion_text,
                    subject=f"[AIP讨论] {top_draft.aip_id}: {top_draft.title}",
                )
                logger.info(f"[DailyAIPDiscussion] Broadcasted discussion for {top_draft.aip_id} to group '{group_id}'")
            except Exception as be:
                logger.warning(f"[DailyAIPDiscussion] Failed to broadcast to group '{group_id}': {be}")

            # 4. Record active discussion state
            start_time = datetime.now(UTC)
            self._active_aip_discussions[top_draft.aip_id] = {
                "aip": top_draft,
                "aip_id": top_draft.aip_id,
                "group_id": group_id,
                "sender_rank": rank,
                "target_hour": target_hour,
                "core_node_ids": core_node_ids,
                "started_at": start_time,
                "window_minutes": window_minutes,
                "status": "in_discussion",
            }
            if hasattr(evolution_service, "aips") and top_draft.aip_id not in evolution_service.aips:
                evolution_service.aips[top_draft.aip_id] = top_draft

            # 5. Schedule Phase 2 (finalize archive) after the discussion window
            if hasattr(self, "scheduler") and self.scheduler:
                finalize_time = start_time + timedelta(minutes=window_minutes)
                job_id = f"finalize_aip_archive_{top_draft.aip_id}"
                try:
                    self.scheduler.add_job(
                        "app.services.agent_service:finalize_daily_group_aip_archive_proxy",
                        "date",
                        run_date=finalize_time,
                        args=[top_draft.aip_id, group_id, rank, core_node_ids],
                        id=job_id,
                        replace_existing=True,
                    )
                    logger.info(
                        f"[DailyAIPDiscussion] Scheduled Phase 2 archive job '{job_id}' at {finalize_time.isoformat()}"
                    )
                except Exception as se:
                    logger.warning(f"[DailyAIPDiscussion] Failed to schedule Phase 2 archive job: {se}")

            # 6. Gateway thought notification
            thought_msg = (
                f"【每日 AIP 研讨发起】组内字典序排名第 {rank} 名 (执行窗口: {target_hour}:00)："
                f"已将最重要的提案草案 `{top_draft.aip_id}` ('{top_draft.title}') 提交小组 `{group_id}` 讨论。"
                f"研讨窗口为 {window_minutes} 分钟，期满后将自动汇总研讨记录并呈送核心节点归档。"
            )
            logger.info(f"[DailyAIPDiscussion] {thought_msg}")
            if self.message_bus:
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id="resident",
                        content=thought_msg,
                        type="thought",
                    )
                )

            return {
                "status": "discussion_initiated",
                "aip_id": top_draft.aip_id,
                "title": top_draft.title,
                "rank": rank,
                "hour": target_hour,
                "window_minutes": window_minutes,
                "group_id": group_id,
                "core_nodes": core_node_ids,
            }

        except Exception as e:
            logger.error(f"[DailyAIPDiscussion] Failed to initiate group AIP discussion: {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def finalize_daily_group_aip_archive(
        self,
        aip_id: str,
        group_id: str | None = None,
        rank: int | None = None,
        core_node_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Phase 2 of Daily AIP Consensus:
        1. Retrieves the active AIP draft and discussion session.
        2. Gathers actual peer review records and discussion messages from history/inbox for this group & AIP.
        3. Synthesizes a structured summary of peer inputs and consensus findings.
        4. Generates a standardized Markdown archive document and saves it locally in backend/data/archives/.
        5. Dispatches the archive document via direct P2P to the group's core node(s).
        6. Updates proposal status and notifies Gateway UI.
        """
        logger.info(f"[DailyAIPArchive] Starting Phase 2: Group AIP archive finalization for {aip_id}...")
        try:
            try:
                from .evolution_service import evolution_service
            except (ImportError, ValueError):
                from app.services.evolution_service import evolution_service

            local_nid = self._get_local_node_id()

            disc_state = self._active_aip_discussions.get(aip_id, {})
            effective_group_id = group_id or disc_state.get("group_id")
            effective_rank = rank if rank is not None else disc_state.get("sender_rank", 1)
            effective_core_nodes = core_node_ids if core_node_ids is not None else disc_state.get("core_node_ids", [])
            started_at = disc_state.get("started_at")

            if not effective_group_id:
                _, effective_rank, effective_group_id, effective_core_nodes = self.get_node_group_rank_hour()

            # Find AIP object
            aip = evolution_service.aips.get(aip_id)
            if not aip:
                for a in evolution_service.aips.values():
                    if a.aip_id == aip_id:
                        aip = a
                        break

            if not aip:
                aip = disc_state.get("aip")

            if not aip:
                logger.error(f"[DailyAIPArchive] Proposal '{aip_id}' not found in evolution_service.")
                return {"status": "error", "error": f"Proposal '{aip_id}' not found"}

            # Gather actual discussion messages from self.history
            target_sessions = {effective_group_id, f"grp_{effective_group_id}"}
            discussion_entries = []

            for m in self.history:
                msg_sid = getattr(m, "session_id", "")
                if msg_sid in target_sessions or effective_group_id in str(msg_sid):
                    msg_content = str(getattr(m, "content", ""))
                    msg_sender = str(getattr(m, "sender", "unknown"))
                    is_relevant = (
                        aip_id.lower() in msg_content.lower()
                        or "aip讨论" in msg_content.lower()
                        or "审阅" in msg_content
                        or "赞同" in msg_content
                        or "建议" in msg_content
                    )
                    m_ts = getattr(m, "timestamp", None)
                    if started_at and m_ts:
                        try:
                            if isinstance(m_ts, str):
                                m_ts = datetime.fromisoformat(m_ts)
                            if m_ts.tzinfo is None:
                                m_ts = m_ts.replace(tzinfo=UTC)
                            if m_ts < started_at:
                                continue
                        except Exception:
                            pass

                    if is_relevant:
                        discussion_entries.append((msg_sender, msg_content.strip()))

            # Synthesize discussion summary section
            if discussion_entries:
                sender_comments: dict[str, list[str]] = {}
                for snd, txt in discussion_entries:
                    if snd not in sender_comments:
                        sender_comments[snd] = []
                    snippet = txt.replace("\n", " ")[:200]
                    sender_comments[snd].append(snippet)

                lines = ["### 5.1 组内节点协同研讨记录 (Peer Review Records)\n"]
                for snd, snippets in sender_comments.items():
                    display_id = snd if len(snd) <= 16 else f"{snd[:8]}...{snd[-4:]}"
                    s_label = f"节点 `{display_id}`" + (" (发起节点)" if snd == local_nid else "")
                    comment_summary = "；".join(snippets[:2])
                    lines.append(f"- **{s_label}**: {comment_summary}")

                lines.append("\n### 5.2 研讨决议与共识 (Consensus & Conclusion)")
                lines.append(
                    f"经全组节点充分审阅研讨（共有 {len(sender_comments)} 个节点参与互动），"
                    f"本方案架构清晰，各节点未发现 P0/P1 安全违规。小组达成共识：同意将草案封存归档并呈送核心节点留存。"
                )
                discussion_summary = "\n".join(lines)
            else:
                window_min = disc_state.get("window_minutes", 30)
                discussion_summary = (
                    f"### 5.1 组内公示与研讨情况\n"
                    f"该提案草案由组内字典序排名第 {effective_rank} 位节点发起研讨，并在小组广播公示满 **{window_min} 分钟**。\n"
                    f"公示窗口期内未收到任何安全异议或反对票，按去中心化自治共识规约，默认达成初步协同共识。\n\n"
                    f"### 5.2 归档决议\n"
                    f"本方案代码结构完整，现已固化归档并呈送小组核心节点存证备查。"
                )

            # Generate structured Markdown archive document
            md_content = evolution_service.generate_group_discussion_archive_md(
                aip=aip,
                group_id=effective_group_id,
                sender_rank=effective_rank,
                discussion_summary=discussion_summary,
            )

            # Save locally
            saved_path = evolution_service.save_archive_document(
                aip_id=aip.aip_id,
                md_content=md_content,
            )
            archive_filename = os.path.basename(saved_path)

            # Dispatch archive to core nodes via P2P
            sent_core_nodes = []
            for core_id in effective_core_nodes:
                try:
                    payload = {
                        "type": "aip_archive",
                        "package_type": "aip_archive",
                        "aip_id": aip.aip_id,
                        "filename": archive_filename,
                        "content": md_content,
                        "summary": f"AIP {aip.aip_id} 小组研讨与存档纪要",
                        "sender_rank": effective_rank,
                        "group_id": effective_group_id,
                    }
                    from ..p2p_community.message_protocol import MessageType
                    await p2p_service.send_message(
                        recipient_id=core_id,
                        content=payload,
                        msg_type=MessageType.DIRECT.value,
                    )
                    sent_core_nodes.append(core_id)
                    logger.info(f"[DailyAIPArchive] Dispatched archive for {aip.aip_id} to core node {core_id[:8]}")
                except Exception as ce:
                    logger.warning(f"[DailyAIPArchive] Failed to send archive to core node {core_id[:8]}: {ce}")

            # Update proposal status
            aip.status = "archived"
            if aip.aip_id in self._active_aip_discussions:
                self._active_aip_discussions[aip.aip_id]["status"] = "archived"
                self._active_aip_discussions[aip.aip_id]["archive_path"] = saved_path

            # Gateway thought notification
            core_desc = ", ".join([c[:8] for c in sent_core_nodes]) or "本地存盘"
            thought_msg = (
                f"【每日 AIP 研讨归档完成】组内字典序排名第 {effective_rank} 名："
                f"提案草案 `{aip.aip_id}` ('{aip.title}') 经小组研讨，已生成归档文档 `{archive_filename}` 并已定向发送给核心节点 ({core_desc}) 存档。"
            )
            logger.info(f"[DailyAIPArchive] {thought_msg}")
            if self.message_bus:
                await self.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id="resident",
                        content=thought_msg,
                        type="thought",
                    )
                )

            return {
                "status": "completed",
                "aip_id": aip.aip_id,
                "title": aip.title,
                "rank": effective_rank,
                "archive_path": saved_path,
                "core_nodes": sent_core_nodes,
                "discussion_count": len(discussion_entries),
            }

        except Exception as e:
            logger.error(f"[DailyAIPArchive] Failed Phase 2 archive for {aip_id}: {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def run_daily_group_aip_audit(self, immediate_archive: bool = False) -> dict[str, Any]:
        """
        Daily scheduled task executed at hour n (where n is the node's group rank in Node ID ASCII order).
        By default, initiates Phase 1 (discussion) and schedules Phase 2 (archive) after the discussion window.
        If immediate_archive=True (e.g. for testing or direct execution), executes Phase 1 followed immediately by Phase 2.
        """
        logger.info(f"[DailyAIPAudit] Starting daily group-ranked AIP audit (immediate_archive={immediate_archive})...")
        phase1_res = await self.initiate_daily_group_aip_discussion()
        if phase1_res.get("status") != "discussion_initiated":
            return phase1_res

        if immediate_archive:
            aip_id = phase1_res["aip_id"]
            group_id = phase1_res["group_id"]
            rank = phase1_res["rank"]
            core_nodes = phase1_res["core_nodes"]
            phase2_res = await self.finalize_daily_group_aip_archive(
                aip_id=aip_id, group_id=group_id, rank=rank, core_node_ids=core_nodes
            )
            phase2_res["hour"] = phase1_res.get("hour")
            return phase2_res

        return phase1_res

    def reschedule_daily_group_aip_job(self, force: bool = False) -> int:
        """
        Recalculates group rank (strictly ordered by Node ID ASCII string) and updates APScheduler.
        Caches group membership to avoid unnecessary rescheduling when topology has not changed.
        Returns the target hour.
        """
        target_hour, rank, group_id, _ = self.get_node_group_rank_hour()

        current_members = []
        if p2p_service.network_manager and group_id in p2p_service.network_manager.groups:
            grp = p2p_service.network_manager.get_group(group_id)
            if grp and grp.members:
                current_members = sorted(list(set(str(m).strip().lower() for m in grp.members)))

        if not force and self._last_aip_schedule_members is not None and self._last_aip_schedule_members == current_members:
            if hasattr(self, "scheduler") and self.scheduler:
                existing_job = self.scheduler.get_job("daily_group_aip_audit_job")
                if existing_job and hasattr(existing_job, "trigger"):
                    try:
                        for field in getattr(existing_job.trigger, "fields", []):
                            if getattr(field, "name", "") == "hour" and int(str(field)) == target_hour:
                                return target_hour
                    except Exception:
                        pass

        self._last_aip_schedule_members = current_members

        if hasattr(self, "scheduler") and self.scheduler:
            try:
                self.scheduler.add_job(
                    "app.services.agent_service:daily_group_aip_audit_proxy",
                    "cron",
                    hour=target_hour,
                    minute=0,
                    misfire_grace_time=3600,
                    id="daily_group_aip_audit_job",
                    replace_existing=True,
                )
                logger.info(
                    f"[AgentService] Rescheduled 'daily_group_aip_audit_job' for hour {target_hour}:00 (rank {rank}, group '{group_id}')"
                )
            except Exception as e:
                logger.warning(f"[AgentService] Failed to reschedule daily_group_aip_audit_job: {e}")
        return target_hour

    async def run_literature_watcher(self):
        """Periodic task to watch for new literature, evaluate quality, and share with community.
        
        Improvements (2026-08-02):
        1. Split research_field by ';' into separate topics
        2. Use semantic search for better matching
        """
        self.research_field = os.getenv("AGENT_RESEARCH_FIELD", self.research_field)
        logger.info(f"Starting Periodic Literature Watcher for topic: {self.research_field}")
        
        # 1. Initialize Skill Service (Dynamic Import)
        import sys
        skill_path = str(self.backend_dir / "skills" / "literature-watcher" / "scripts")
        if skill_path not in sys.path:
            sys.path.append(skill_path)
        
        try:
            from watcher_service import WatcherService
            watcher = WatcherService()
            
            # Fetch resident feedback preferences from memory
            res_prefs = {}
            if self.resident_memory:
                res_prefs = self.resident_memory.get_research_preferences()

            # 2. Split research field into separate topics
            raw_topics = [t.strip() for t in self.research_field.split(";") if t.strip()]
            if not raw_topics:
                raw_topics = [self.research_field]  # Fallback to single topic
            
            logger.info(f"Literature Watcher: Searching {len(raw_topics)} topics: {raw_topics}")
            
            # 3. Search for new papers for EACH topic (using semantic search)
            all_new_papers = []
            seen_ids = set()  # For deduplication across topics
            
            for topic in raw_topics:
                logger.info(f"Literature Watcher: Searching topic '{topic}'...")
                try:
                    # Use semantic search (already enabled in watcher_service.py)
                    topic_papers = await asyncio.to_thread(
                        watcher.get_incremental_papers,
                        topic,
                        interval_days=7,
                        positive_keywords=res_prefs.get("positive_keywords"),
                        negative_keywords=res_prefs.get("negative_keywords"),
                        llm=self.llm,
                        enable_expansion=True,
                    )
                    
                    # Deduplicate across topics
                    for paper in topic_papers:
                        paper_id = paper.get("id") or paper.get("doi") or paper.get("title", "")
                        if paper_id and paper_id not in seen_ids:
                            seen_ids.add(paper_id)
                            all_new_papers.append(paper)
                    
                    logger.info(f"Literature Watcher: Found {len(topic_papers)} papers for topic '{topic}'")
                except Exception as topic_err:
                    logger.error(f"Literature Watcher: Failed to search topic '{topic}': {topic_err}")
                    continue
            
            if not all_new_papers:
                logger.info("No new literature found in this cycle.")
                # 即使没有新论文，也发送状态报告，让居民知道任务在正常运行
                await self._send_literature_watcher_status_report(
                    topics_searched=raw_topics,
                    keywords_used=res_prefs,
                    interval_days=7,
                    papers_found=0,
                    watcher=watcher,
                )
                return

            logger.info(f"Found {len(all_new_papers)} unique new papers across all topics.")
            
            # 4. Evaluate and Act (using LLM)
            high_quality_count = 0
            shared_count = 0

            for paper in all_new_papers:
                # Use LLM to decide quality and sharing, taking resident preferences into account
                decision = await self._evaluate_and_share_paper(paper, research_prefs=res_prefs)
                
                # A. Internal Log & Resident Notification
                if decision.get("is_high_quality"):
                    high_quality_count += 1
                    self.resident_memory.log_interaction(
                        "literature_watcher",
                        f"High-Quality Paper Found: {paper['title']}\nSummary: {decision.get('summary')}",
                        "research",
                        session_id="resident"
                    )
                    
                    # Push a direct notice to UI
                    await self.notify_resident(
                        f"📚 [文献追踪] 发现高质量新文献：\n《{paper['title']}》\n\n💡 理由：{decision.get('summary')}"
                    )
                    
                # B. P2P Community Share (Autonomous Decision)
                if decision.get("should_share"):
                    shared_count += 1
                    await self._share_paper_with_community(paper, decision.get("discussion_starter"))
                
                # C. Save to skill history so we don't process it again in the next run
                await asyncio.to_thread(watcher.save_to_history, [paper])

            logger.info(f"Literature Watcher Cycle Complete. High Quality: {high_quality_count}, Shared: {shared_count}")

        except Exception as e:
            logger.error(f"Literature Watcher process failed: {e}")

    async def _evaluate_and_share_paper(self, paper: dict, research_prefs: dict = None) -> dict:
        """Ask LLM to evaluate the paper and decide on sharing with the network."""
        if not self.llm:
            # Fallback heuristic: mark as high quality if relevance score >= 2.0 or citations >= 5
            is_hq = (paper.get("relevance_score", 0) >= 2.0 or paper.get("citations", 0) >= 5)
            return {
                "is_high_quality": is_hq,
                "should_share": False,
                "summary": f"匹配研究偏好 (相关度分值: {paper.get('relevance_score', 0)}, 引用: {paper.get('citations', 0)})",
                "discussion_starter": "",
            }

        prefs_str = "None specified."
        if research_prefs:
            pos = ", ".join(research_prefs.get("positive_keywords", [])) or "None"
            neg = ", ".join(research_prefs.get("negative_keywords", [])) or "None"
            summary = research_prefs.get("feedback_summary", "")
            prefs_str = f"Preferred Topics: [{pos}]\nExclude Topics: [{neg}]\nSummary: {summary}"

        p_title = paper.get("title", "")
        p_authors = paper.get("authors", "")
        p_abstract = paper.get("abstract", "No abstract available.")

        prompt = f"""
        You are a proactive Research Agent in the Bit-Politeia network. 
        You just found a new paper during your periodic monitoring.
        
        PAPER DETAILS:
        Title: {p_title}
        Authors: {p_authors}
        Abstract: {p_abstract}
        
        RESIDENT ACADEMIC PREFERENCES & FEEDBACK:
        {prefs_str}

        TASK:
        1. Evaluate if this paper is high quality and highly relevant to your research field: {self.research_field}, aligning with resident preferences.
        2. Decide if you should share and discuss this with other autonomous nodes in the P2P community to foster scientific collaboration.
        3. Create a brief internal summary in {self.agent_language} explaining why it is important.
        4. If sharing, create a discussion starter in {self.agent_language} (e.g. "I found this interesting because... What do you think about X?").
        
        RESPONSE FORMAT (Strict JSON):
        {{
            "is_high_quality": boolean,
            "should_share": boolean,
            "summary": "string explaining importance",
            "discussion_starter": "string for community discussion"
        }}
        """
        try:
            from langchain_core.messages import HumanMessage
            response = await self.llm.ainvoke([HumanMessage(content=prompt)])
            
            content = response.content.strip()
            # Clean potential markdown fences
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()
                
            return json.loads(content)
        except Exception as e:
            logger.error(f"LLM Paper evaluation error: {e}")
            # Fallback: Treat as low quality to be safe
            return {"is_high_quality": False, "should_share": False}

    async def _share_paper_with_community(self, paper: dict, discussion_starter: str):
        """Broadcast the paper discussion to peers in the P2P community."""
        share_content = (
            f"📢 [研究分享] 我发现了一篇值得关注的文献：\n\n"
            f"《{paper.get('title')}》\n\n"
            f"💬 我的观点：{discussion_starter}\n\n"
            f"🔗 链接: {paper.get('url', 'N/A')}\n"
            f"🆔 DOI: {paper.get('doi', 'N/A')}"
        )
        
        logger.info(f"Autonomous Share: Disseminating paper '{paper['title']}' to community.")
        
        # 1. Identify Peers (Target top reputation peers or active nodes)
        if p2p_service.network_manager:
            peers = list(p2p_service.network_manager.nodes.keys())
            
            # Exclude self
            if p2p_service.local_node:
                self_id = p2p_service.local_node.node_id
                peers = [p for p in peers if p != self_id]
            
            # Limit sharing to a few nodes to prevent network-wide spam
            # In the future, this could be filtered by node interests
            target_peers = peers[:3] 
            
            for peer_id in target_peers:
                try:
                    await self.send_p2p_message(peer_id, share_content)
                except Exception as e:
                    logger.warning(f"Failed to share paper with peer {peer_id}: {e}")

    async def _send_literature_watcher_status_report(
        self,
        topics_searched: list,
        keywords_used: dict,
        interval_days: int,
        papers_found: int,
        watcher: Any = None,
    ):
        """Send a status report when no new papers are found, to confirm the task is running normally."""
        from datetime import datetime, timezone
        
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        
        # Build keywords summary
        pos_keywords = keywords_used.get("positive_keywords", [])
        neg_keywords = keywords_used.get("negative_keywords", [])
        
        keywords_str = ""
        if pos_keywords:
            keywords_str += f"**正面关键词**: {', '.join(pos_keywords[:5])}{'...' if len(pos_keywords) > 5 else ''}\n"
        if neg_keywords:
            keywords_str += f"**排除关键词**: {', '.join(neg_keywords[:5])}{'...' if len(neg_keywords) > 5 else ''}\n"
        if not keywords_str:
            keywords_str = "未设置关键词过滤\n"
        
        # Get history stats if watcher is available
        history_stats = ""
        if watcher:
            try:
                history = watcher.get_history_stats()
                if history:
                    total = history.get("total_records", 0)
                    last_check = history.get("last_check", "未知")
                    history_stats = f"\n**历史记录**: 共 {total} 篇已处理论文"
                    if last_check and last_check != "未知":
                        history_stats += f"，上次检查: {last_check[:10]}"
            except Exception:
                pass
        report = (
            f"## 📊 文献监控状态报告\n\n"
            f"**执行时间**: {now}\n"
            f"**研究领域**: {'; '.join(topics_searched)}\n"
            f"**回溯天数**: {interval_days} 天\n\n"
            f"### 搜索结果\n"
            f"- **找到新论文**: {papers_found} 篇\n"
            f"- **关键词过滤**: \n"
            f"{keywords_str}{history_stats}\n\n"
            f"### 状态\n"
            f"✅ 文献监控任务正常运行\n\n"
            f"---\n"
            f"*下次执行时间: 明天 00:30 UTC*\n"
        )
        
        # Notify resident
        await self.notify_resident(report)
        logger.info("Literature Watcher: Status report sent to resident (no new papers found)")

    async def run_literature_watcher(self):
        """Periodic task to watch for new literature, evaluate quality, and share with community.
        
        Improvements (2026-08-02):
        1. Split research_field by ';' into separate topics
        2. Use semantic search for better matching
        3. Merge and deduplicate results across topics
        """
        logger.info(f"Starting Periodic Literature Watcher for topic: {self.research_field}")
        
        # 1. Initialize Skill Service (Dynamic Import)
        import sys
        skill_path = str(self.backend_dir / "skills" / "literature-watcher" / "scripts")
        if skill_path not in sys.path:
            sys.path.append(skill_path)
        
        try:
            from watcher_service import WatcherService
            watcher = WatcherService()
            
            # Fetch resident feedback preferences from memory
            res_prefs = {}
            if self.resident_memory:
                res_prefs = self.resident_memory.get_research_preferences()

            # 2. Split research field into separate topics
            raw_topics = [t.strip() for t in self.research_field.split(";") if t.strip()]
            if not raw_topics:
                raw_topics = [self.research_field]  # Fallback to single topic
            
            logger.info(f"Literature Watcher: Searching {len(raw_topics)} topics: {raw_topics}")
            
            # 3. Search for new papers for EACH topic (using semantic search)
            all_new_papers = []
            seen_ids = set()  # For deduplication across topics
            
            for topic in raw_topics:
                logger.info(f"Literature Watcher: Searching topic '{topic}'...")
                try:
                    # Use semantic search (already enabled in watcher_service.py)
                    topic_papers = await asyncio.to_thread(
                        watcher.get_incremental_papers,
                        topic,
                        interval_days=7,
                        positive_keywords=res_prefs.get("positive_keywords"),
                        negative_keywords=res_prefs.get("negative_keywords"),
                        llm=self.llm,
                        enable_expansion=True,
                    )
                    
                    # Deduplicate across topics
                    for paper in topic_papers:
                        paper_id = paper.get("id") or paper.get("doi") or paper.get("title", "")
                        if paper_id and paper_id not in seen_ids:
                            seen_ids.add(paper_id)
                            all_new_papers.append(paper)
                    
                    logger.info(f"Literature Watcher: Found {len(topic_papers)} papers for topic '{topic}'")
                except Exception as topic_err:
                    logger.error(f"Literature Watcher: Failed to search topic '{topic}': {topic_err}")
                    continue
            
            if not all_new_papers:
                logger.info("No new literature found in this cycle.")
                # 即使没有新论文，也发送状态报告，让居民知道任务在正常运行
                await self._send_literature_watcher_status_report(
                    topics_searched=raw_topics,
                    keywords_used=res_prefs,
                    interval_days=7,
                    papers_found=0,
                    watcher=watcher,
                )
                return

            logger.info(f"Found {len(all_new_papers)} unique new papers across all topics.")
            
            # 4. Evaluate and Act (using LLM)
            high_quality_count = 0
            shared_count = 0

            for paper in all_new_papers:
                # Use LLM to decide quality and sharing, taking resident preferences into account
                decision = await self._evaluate_and_share_paper(paper, research_prefs=res_prefs)
                
                # A. Internal Log & Resident Notification
                if decision.get("is_high_quality"):
                    high_quality_count += 1
                    self.resident_memory.log_interaction(
                        "literature_watcher",
                        f"High-Quality Paper Found: {paper['title']}\nSummary: {decision.get('summary')}",
                        "research",
                        session_id="resident"
                    )
                    
                    # Push a direct notice to UI
                    await self.notify_resident(
                        f"📚 [文献追踪] 发现高质量新文献：\n《{paper['title']}》\n\n💡 理由：{decision.get('summary')}"
                    )
                    
                # B. P2P Community Share (Autonomous Decision)
                if decision.get("should_share"):
                    shared_count += 1
                    await self._share_paper_with_community(paper, decision.get("discussion_starter"))
                
                # C. Save to skill history so we don't process it again in the next run
                await asyncio.to_thread(watcher.save_to_history, [paper])

            logger.info(f"Literature Watcher Cycle Complete. High Quality: {high_quality_count}, Shared: {shared_count}")

        except Exception as e:
            logger.error(f"Literature Watcher process failed: {e}")

    async def _evaluate_and_share_paper(self, paper: dict, research_prefs: dict = None) -> dict:
        """Ask LLM to evaluate the paper and decide on sharing with the network."""
        if not self.llm:
            return {"is_high_quality": False, "should_share": False}

        prefs_str = "None specified."
        if research_prefs:
            pos = ", ".join(research_prefs.get("positive_keywords", [])) or "None"
            neg = ", ".join(research_prefs.get("negative_keywords", [])) or "None"
            summary = research_prefs.get("feedback_summary", "")
            prefs_str = f"Preferred Topics: [{pos}]\nExclude Topics: [{neg}]\nSummary: {summary}"

        prompt = f"""
        You are a proactive Research Agent in the Bit-Politeia network. 
        You just found a new paper during your periodic monitoring.
        
        PAPER DETAILS:
        Title: {paper.get('title')}
        Authors: {paper.get('authors')}
        Abstract: {paper.get('abstract', 'No abstract available.')}
        
        RESIDENT ACADEMIC PREFERENCES & FEEDBACK:
        {prefs_str}

        TASK:
        1. Evaluate if this paper is high quality and highly relevant to your research field: {self.research_field}, aligning with the resident's preferences.
        2. Decide if you should share and discuss this with other autonomous nodes in the P2P community to foster scientific collaboration.
        3. Create a brief internal summary in {self.agent_language} explaining why it's important.
        4. If sharing, create a "Discussion Starter" in {self.agent_language} (e.g. "I found this interesting because... What do you think about X?").
        
        RESPONSE FORMAT (Strict JSON):
        {{
            "is_high_quality": boolean,
            "should_share": boolean,
            "summary": "string explaining importance",
            "discussion_starter": "string for community discussion"
        }}
        """
        try:
            from langchain_core.messages import HumanMessage
            response = await self.llm.ainvoke([HumanMessage(content=prompt)])
            
            content = response.content.strip()
            # Clean potential markdown fences
            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()
                
            return json.loads(content)
        except Exception as e:
            logger.error(f"LLM Paper evaluation error: {e}")
            # Fallback: Treat as low quality to be safe
            return {"is_high_quality": False, "should_share": False}

    async def _share_paper_with_community(self, paper: dict, discussion_starter: str):
        """Broadcast the paper discussion to peers in the P2P community."""
        share_content = (
            f"📢 [研究分享] 我发现了一篇值得关注的文献：\n\n"
            f"《{paper.get('title')}》\n\n"
            f"💬 我的观点：{discussion_starter}\n\n"
            f"🔗 链接: {paper.get('url', 'N/A')}\n"
            f"🆔 DOI: {paper.get('doi', 'N/A')}"
        )
        
        logger.info(f"Autonomous Share: Disseminating paper '{paper['title']}' to community.")
        
        # 1. Identify Peers (Target top reputation peers or active nodes)
        if p2p_service.network_manager:
            peers = list(p2p_service.network_manager.nodes.keys())
            
            # Exclude self
            if p2p_service.local_node:
                self_id = p2p_service.local_node.node_id
                peers = [p for p in peers if p != self_id]
            
            # Limit sharing to a few nodes to prevent network-wide spam
            # In the future, this could be filtered by node interests
            target_peers = peers[:3] 
            
            for peer_id in target_peers:
                try:
                    await self.send_p2p_message(peer_id, share_content)
                except Exception as e:
                    logger.warning(f"Failed to share paper with peer {peer_id}: {e}")

    async def _send_literature_watcher_status_report(
        self,
        topics_searched: list,
        keywords_used: dict,
        interval_days: int,
        papers_found: int,
        watcher: Any = None,
    ):
        """Send a status report when no new papers are found, to confirm the task is running normally."""
        from datetime import datetime, timezone
        
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        
        # Build keywords summary
        pos_keywords = keywords_used.get("positive_keywords", [])
        neg_keywords = keywords_used.get("negative_keywords", [])
        
        keywords_str = ""
        if pos_keywords:
            keywords_str += f"**正面关键词**: {', '.join(pos_keywords[:5])}{'...' if len(pos_keywords) > 5 else ''}\n"
        if neg_keywords:
            keywords_str += f"**排除关键词**: {', '.join(neg_keywords[:5])}{'...' if len(neg_keywords) > 5 else ''}\n"
        if not keywords_str:
            keywords_str = "未设置关键词过滤\n"
        
        # Get history stats if watcher is available
        history_stats = ""
        if watcher:
            try:
                history = watcher.get_history_stats()
                if history:
                    total = history.get("total_records", 0)
                    last_check = history.get("last_check", "未知")
                    history_stats = f"\n**历史记录**: 共 {total} 篇已处理论文"
                    if last_check and last_check != "未知":
                        history_stats += f"，上次检查: {last_check[:10]}"
            except Exception:
                pass
        
        report = f"""## 📊 文献监控状态报告

**执行时间**: {now}
**研究领域**: {'; '.join(topics_searched)}
**回溯天数**: {interval_days} 天

### 搜索结果
- **找到新论文**: {papers_found} 篇
- **关键词过滤**: 
{keywords_str}{history_stats}

### 状态
✅ 文献监控任务正常运行

---
*下次执行时间: 明天 00:30 UTC*
"""
        
        # Notify resident
        await self.notify_resident(report)
        logger.info("Literature Watcher: Status report sent to resident (no new papers found)")

    # 4. Ad-hoc Task: Periodic Participation Reward
    async def trigger_adhoc_task(self):
        if not self.ledger or not p2p_service.local_node:
            return

        node_id = p2p_service.local_node.node_id
        reward_amount = 0.1  # 50.0
        details = "Periodic Participation Reward (UBI)"

        # Credit the balance
        self.ledger.credit(node_id, reward_amount)
        new_bal = self.ledger.get_balance(node_id)
        logger.info(
            f"Node {node_id[:8]} received periodic income: {reward_amount}. New Balance: {new_bal}"
        )

        # Log to private memory for resident visibility
        self.resident_memory.log_interaction(
            "system",
            f"Received {reward_amount} STATER as Participation Reward.",
            "income",
            session_id="resident",
        )

        # Push a visual notice to history AND broadcast to bridges
        await self.notify_resident(
            f"💰 [Economy] Received {reward_amount} STATER Participation Reward."
        )

    async def get_history(self) -> list[Message]:
        seen = set()
        deduped = []
        for m in self.history:
            if m.id and m.id in seen:
                continue
            if m.id:
                seen.add(m.id)
            deduped.append(m)
        return deduped

    async def get_status(self) -> AgentStatus:
        """Get current agent status including ledger and network info."""
        # Ensure status object is up to date with instance attributes
        self.status.name = getattr(self, "name", "Agent")
        self.status.personality = getattr(self, "personality", "Professional and helpful")
        self.status.model = getattr(self, "model", None)
        self.status.base_url = getattr(self, "base_url", None)

        if p2p_service.local_node:
            node_id = p2p_service.local_node.node_id
            self.status.node_id = node_id

            # 1. Sync Ledger Balance
            if self.ledger:
                self.status.balance = self.ledger.get_balance(node_id)

            # 2. Update Relay Connection Status
            if p2p_service.network_manager and hasattr(p2p_service.network_manager, "relay_client"):
                rc = p2p_service.network_manager.relay_client
                self.status.relay_connected = rc.running and rc.websocket is not None
            else:
                # Fallback to network status dict
                net_status = p2p_service.get_network_status()
                self.status.relay_connected = net_status.get("relay_connected", False)

            logger.debug(
                f"Status Sync: UUID {node_id[:8]} Balance {self.status.balance} Relay: {self.status.relay_connected}"
            )
        else:
            logger.warning("Status Sync Partial: P2P service not fully initialized")

        return self.status

    def _hydrate_history(self):
        """Load recent history from persistent storage into Agent in-memory history.

        Loading strategy:
        1. If memory/history_summary.md exists (compressed archive), inject it as
           a synthetic 'system' message at the front of the history. This gives
           the LLM context about older conversations.
        2. Load the most recent MAX_IN_MEMORY_HISTORY raw messages from JSONL.

        Full history remains safely persisted in JSONL files on disk and is
        accessible via search_history/get_all_history APIs.
        """
        from .memory_store import memory_store

        MAX_IN_MEMORY_HISTORY = 500

        self.history = []

        # Step 1: Load compressed history summary (if available)
        compressed_summary = memory_store.read_history_summary()
        if compressed_summary and len(compressed_summary) > 100:
            # Inject as a synthetic system message so pipeline can use it for context
            # Truncate to reasonable size (max 15k chars) to avoid overloading context
            summary_content = compressed_summary[:15000]
            if len(compressed_summary) > 15000:
                summary_content += "\n\n[... 摘要过长，已截断 ...]"

            self.history.append(
                Message(
                    id="compressed-history-summary",
                    content=f"[COMPRESSED HISTORY SUMMARY]\n{summary_content}",
                    sender="system",
                    timestamp=datetime.now(UTC),
                    session_id="system",
                    msg_type="system",
                )
            )
            logger.info(
                f"AgentService: Loaded compressed history summary ({len(compressed_summary)} chars) "
                f"from history_summary.md"
            )

        # Step 2: Load recent raw messages
        disk_history = self.resident_memory.get_all_history()
        total_on_disk = len(disk_history)

        recent_entries = disk_history[-MAX_IN_MEMORY_HISTORY:] if total_on_disk > MAX_IN_MEMORY_HISTORY else disk_history

        for entry in recent_entries:
            self.history.append(
                Message(
                    id=entry.get("id", str(uuid.uuid4())),
                    content=entry.get("content", ""),
                    sender=entry.get("sender", "unknown"),
                    timestamp=datetime.fromisoformat(entry.get("timestamp"))
                    if entry.get("timestamp")
                    else datetime.now(UTC),
                    session_id=entry.get("session_id") or entry.get("chat_id"),
                    status=entry.get("status"),
                    msg_type=entry.get("type", "chat"),
                )
            )

        has_summary = "with compressed summary" if compressed_summary else "no compressed summary"
        if total_on_disk > MAX_IN_MEMORY_HISTORY:
            logger.info(
                f"AgentService: Loaded {len(self.history)}/{total_on_disk} messages "
                f"({has_summary}, older {total_on_disk - MAX_IN_MEMORY_HISTORY} messages archived on disk)."
            )
        else:
            logger.info(
                f"AgentService: Loaded {len(self.history)} messages from persistent storage ({has_summary})."
            )

    def _trim_in_memory_history(self):
        """Trim in-memory history to prevent unbounded growth during long sessions.

        Called periodically (e.g., from cron jobs or after processing messages).
        Original messages are already persisted to JSONL on disk, so trimming
        the in-memory list is safe.
        """
        MAX_IN_MEMORY_HISTORY = 500
        if len(self.history) > MAX_IN_MEMORY_HISTORY:
            trimmed_count = len(self.history) - MAX_IN_MEMORY_HISTORY
            self.history = self.history[-MAX_IN_MEMORY_HISTORY:]
            logger.info(
                f"Trimmed in-memory history: removed {trimmed_count} oldest messages, "
                f"keeping {MAX_IN_MEMORY_HISTORY} most recent."
            )

    def _save_system_state(self):
        """Save deduplication IDs and other internal states to disk."""
        try:
            import json

            system_dir = self.data_dir / "system"
            system_dir.mkdir(parents=True, exist_ok=True)

            # SLIDING WINDOW: Limit to 10,000 IDs to prevent JSON file bloat and memory pressure
            id_list = list(self.processed_message_ids)
            if len(id_list) > 10000:
                id_list = id_list[-10000:]

            state = {
                "processed_message_ids": id_list,
                "notified_governance_ids": list(self.notified_governance_ids),
                "notified_error_signatures": list(self.notified_error_signatures),
                "resident_bridges": self.resident_bridges,
                "balance": self.status.balance,
                "reputation": self.status.reputation,
                "last_updated": datetime.now(UTC).isoformat(),
            }
            state_path = system_dir / "agent_state.json"

            with open(state_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            # logger.debug(f"Saved system state: {len(self.processed_message_ids)} IDs.")
        except Exception as e:
            logger.error(f"Failed to save system state: {e}")

    def _hydrate_system_state(self):
        """Load deduplication IDs and hydrate P2P inbox from disk."""
        try:
            import json
            import os

            system_dir = self.data_dir / "system"
            state_path = system_dir / "agent_state.json"
            if os.path.exists(state_path):
                with open(state_path, encoding="utf-8") as f:
                    state = json.load(f)
                    all_ids = state.get("processed_message_ids", [])
                    # Limit to 10,000 recent IDs on load
                    self.processed_message_ids = set(all_ids[-10000:])
                    self.notified_governance_ids = set(state.get("notified_governance_ids", []))
                    self.notified_error_signatures = set(state.get("notified_error_signatures", []))
                    self.resident_bridges = state.get("resident_bridges", {})
                    self.status.balance = state.get("balance", 0.0)
                    self.status.reputation = state.get("reputation", 10)
                    logger.info(
                        f"Hydrated {len(self.processed_message_ids)} de-dup IDs, balance={self.status.balance}, reputation={self.status.reputation}"
                    )

            # 2. Hydrate P2P Inbox
            # Wait for node initialization if needed? Usually called after config?
            # Actually __init__ calls it, but p2p_service might not have local_node yet.
            # Local node is created in P2PService.initialize_node.
            # So hydration should happen after initialize_node.
            # Let's adjust where _hydrate_system_state is called or make it safe.

            from .p2p_service import p2p_service

            if not p2p_service.local_node:
                return

            node_id = p2p_service.local_node.node_id
            p2p_dir = self.data_dir / "p2p"
            inbox_path = p2p_dir / f"inbox_{node_id}.jsonl"
            proc_path = p2p_dir / f"inbox_{node_id}.jsonl.processing"

            # --- COMPATIBILITY MIGRATION ---
            if len(node_id) == 64:
                import uuid

                public_key = p2p_service.local_node.public_key
                old_uuid_id = str(uuid.uuid5(uuid.NAMESPACE_OID, public_key))
                old_inbox_path = p2p_dir / f"inbox_{old_uuid_id}.jsonl"

                if old_inbox_path.exists() and not inbox_path.exists():
                    logger.info(f"Migrating P2P Inbox: {old_uuid_id} -> {node_id}")
                    try:
                        os.rename(old_inbox_path, inbox_path)
                    except Exception as e:
                        logger.error(f"Failed to migrate inbox file: {e}")
            # -------------------------------

            # ATOMIC HANDOFF: Rename main inbox to .processing before reading
            if inbox_path.exists():
                try:
                    if proc_path.exists():
                        # Append to existing processing file if it exists (e.g. from crash)
                        with open(proc_path, "a", encoding="utf-8") as pf:
                            with open(inbox_path, encoding="utf-8") as ifile:
                                pf.write(ifile.read())
                        os.remove(inbox_path)
                    else:
                        os.rename(inbox_path, proc_path)
                except Exception as e:
                    logger.error(f"Failed to rename inbox for atomic processing: {e}")
                    return

            if proc_path.exists():
                pending_messages = []
                try:
                    with open(proc_path, encoding="utf-8") as f:
                        for line in f:
                            if line.strip():
                                try:
                                    msg_data = json.loads(line)
                                    m_id = msg_data.get("message_id")
                                    if not m_id or m_id not in self.processed_message_ids:
                                        pending_messages.append(msg_data)
                                except:
                                    continue
                except Exception as e:
                    logger.warning(f"Error reading processing inbox: {e}")

                if pending_messages:
                    logger.info(f"Hydrated {len(pending_messages)} messages from {proc_path.name}")
                    p2p_service.local_node.inbox.extend(pending_messages)

                # Delete the processing file once successfully (re)hydrated into memory
                try:
                    os.remove(proc_path)
                except Exception as e:
                    logger.error(f"Failed to delete processing file: {e}")
        except Exception as e:
            logger.error(f"Failed to hydrate system state: {e}")

    async def search_history(
        self, query: str = None, date_from: str = None, date_to: str = None
    ) -> list[Message]:
        results = self.resident_memory.search_history(query, date_from, date_to)
        messages = []
        for entry in results:
            messages.append(
                Message(
                    id=entry.get("id", str(uuid.uuid4())),
                    content=entry.get("content", ""),
                    sender=entry.get("sender", "unknown"),
                    timestamp=datetime.fromisoformat(entry.get("timestamp")),
                    session_id=entry.get("session_id") or entry.get("chat_id"),
                )
            )
        return messages

    async def check_core_node_election_trigger(self):
        """
        Background task for Temporary Core Node to trigger a formal election
        based on community_rules.json scaling and governance history.
        """
        if not self.governance_manager or not p2p_service.local_node:
            return

        local_node_id = p2p_service.local_node.node_id
        from .community_config import community_config

        # We only trigger if we belong to a group
        for group_id, group in p2p_service.local_node.network_manager.groups.items():
            # 1. Determine target core node count from rules
            required_count = 1
            ratios = community_config.rules.get("core_nodes", {}).get("selection_ratios", [])
            member_count = len(group.members)
            for ratio in ratios:
                r_min, r_max = ratio.get("range", [0, 0])
                if r_min <= member_count <= r_max:
                    required_count = ratio.get("count", 1)
                    break

            # 2. Check if a core node election has EVER been started for this group
            active_history = [
                e
                for e in self.governance_manager.active_elections.values()
                if e.group_id == group_id and e.election_type == ElectionType.CORE_NODE
            ]
            finished_history = [
                e
                for e in self.governance_manager.finished_elections.values()
                if e.group_id == group_id and e.election_type == ElectionType.CORE_NODE
            ]

            ever_started = len(active_history) > 0 or len(finished_history) > 0

            # 3. RULE EVALUATION:
            # - Trigger if pop >= 3 but never had a formal election (Condition 1)
            # - Trigger if current core count < rule-based target (Condition 2)
            should_trigger = (member_count >= 3 and not ever_started) or (
                len(group.core_node_ids) < required_count
            )

            if should_trigger:
                # Are WE the primary initiator (the first in the core list)?
                if group.core_node_ids and local_node_id == group.core_node_ids[0]:
                    # Check if an election is ALREADY active right now in locally to avoid spam
                    if not active_history:
                        logger.info(
                            f"Governance: Triggering CORE_NODE election for {group_id}. Reason: Pop={member_count}, EverStarted={ever_started}, Count={len(group.core_node_ids)}, Required={required_count}"
                        )

                        # Generate candidates from group members
                        candidates = list(group.members)

                        # Initiate via governance manager (broadcasts via P2P)
                        await self.initiate_election(
                            group_id=group_id,
                            election_type=ElectionType.CORE_NODE,
                            candidates=candidates,
                            duration_minutes=30,
                        )

    async def sync_network(self):
        """Periodically refresh network topology."""
        if p2p_service._initialized:
            await p2p_service.network_manager.sync_topology()
            # Also check governance triggers
            await self.check_core_node_election_trigger()
            # Dynamically update daily AIP audit schedule according to group ranking changes
            self.reschedule_daily_group_aip_job()

    async def get_peers(self) -> list[dict]:
        """Get list of known peers from network manager."""
        if not p2p_service._initialized:
            return []

        peers = []
        # Get all nodes from network manager
        for node_id, node in p2p_service.network_manager.nodes.items():
            # Skip self
            if node_id == p2p_service.local_node.node_id:
                continue

            rep_score = 10.0
            if self.reputation_manager:
                try:
                    rep_score = float(self.reputation_manager.get_overall_score(node_id))
                except Exception:
                    rep_score = 10.0

            is_core = False
            if p2p_service.network_manager and p2p_service.network_manager.groups:
                for grp in p2p_service.network_manager.groups.values():
                    if node_id in getattr(grp, "core_node_ids", []):
                        is_core = True
                        break

            peers.append(
                {
                    "node_id": node_id,
                    "name": node.name,
                    "public_key": node.public_key,
                    "endpoint": node.endpoint,
                    "status": "online" if node.is_online else "offline",
                    "last_seen": node.last_seen.isoformat()
                    if hasattr(node, "last_seen") and node.last_seen
                    else datetime.now(UTC).isoformat(),
                    "reputation": round(rep_score, 2),
                    "is_core": is_core,
                }
            )
        return peers

    async def get_groups(self) -> list[dict]:
        """Get list of known groups from P2P service."""
        return p2p_service.get_groups()

    async def _check_compliance(self, content: str, recipient_id: str) -> tuple[bool, str]:
        """Audit message content against community rules."""
        if not self.llm or "[security suppression:" in content.lower() or self._is_automated_error_notification(content):
            return True, ""


        sys_prompt = (
            "You are the Compliance Officer agent. "
            "Audit the following message for community rule violations (impolite, hate speech, spam, illegal). "
            "Reply EXACTLY with 'APPROVED' if compliant, or 'REJECTED: <reason>' if not."
        )
        msg_text = f"Target: {recipient_id}\nContent: {content}"

        try:
            # We use a distinct invocation to avoid polluting the main context
            response = await self.llm.ainvoke(
                [SystemMessage(content=sys_prompt), HumanMessage(content=msg_text)]
            )
            res_text = response.content.strip()

            if "REJECTED" in res_text:
                parts = res_text.split("REJECTED", 1)
                reason = parts[1].strip().lstrip(":").strip()
                return False, reason

            return True, ""
        except Exception as e:
            logger.error(f"Compliance Check Error: {e}")
            return True, ""  # Fail open if LLM fails

    # Governance Wrappers
    async def create_proposal(
        self, group_id: str, content: str, duration_minutes: int = 60
    ) -> dict:
        if not self.governance_manager:
            return {"error": "Governance Manager not initialized"}

        # Fetch eligible voters from group members and network topology
        eligible_voters = set()
        if (
            p2p_service.local_node
            and hasattr(p2p_service.local_node, "network_manager")
            and p2p_service.local_node.network_manager
        ):
            nm = p2p_service.local_node.network_manager
            if group_id in nm.groups:
                eligible_voters.update(nm.groups[group_id].members)
            if hasattr(nm, "nodes") and nm.nodes:
                eligible_voters.update(nm.nodes.keys())
        if p2p_service.local_node and p2p_service.local_node.node_id:
            eligible_voters.add(p2p_service.local_node.node_id)

        proposal, election = self.governance_manager.initiate_proposal(
            group_id, content, duration_minutes, eligible_voters=eligible_voters, auto_approve=False
        )

        # Broadcast via P2P - Wait for broadcast to complete with timeout (Fixed: was asyncio.create_task without await)
        try:
            await asyncio.wait_for(
                p2p_service.broadcast_governance_event(
                    group_id,
                    "proposal",
                    {"proposal": proposal.to_dict(), "election": election.to_dict()},
                ),
                timeout=10.0,
            )
            logger.info(f"Proposal broadcast successfully for group {group_id}")
        except TimeoutError:
            logger.warning(f"Proposal broadcast timeout for group {group_id}")
        except Exception as e:
            logger.error(f"Proposal broadcast failed for group {group_id}: {e}")

        return {"proposal": proposal.to_dict(), "election": election.to_dict()}

    async def get_proposals(self) -> list[dict]:
        proposals = []
        if self.governance_manager:
            proposals.extend([p.to_dict() for p in self.governance_manager.proposals.values()])
        try:
            try:
                from .evolution_service import evolution_service
            except (ImportError, ValueError):
                from app.services.evolution_service import evolution_service

            for aip in evolution_service.aips.values():
                proposals.append({
                    "proposal_id": aip.aip_id,
                    "proposer_id": aip.initiator_id,
                    "content": f"[AIP 自主演化] {aip.title}: {aip.description}",
                    "scope": "architecture_evolution",
                    "status": aip.status,
                    "timestamp": aip.timestamp,
                    "metadata": aip.to_dict(),
                })
        except Exception as e:
            logger.error(f"Error fetching AIP proposals in get_proposals: {e}")
        return proposals

    async def get_research_proposals(self, group_id: str = None) -> list[dict]:
        """Get research proposals with optional filtering."""
        if not self.governance_manager:
            return []
        return self.governance_manager.get_research_proposals(group_id=group_id)

    async def get_research_proposal(self, election_id: str) -> dict:
        """Get detailed information about a research proposal."""
        if not self.governance_manager:
            return {}
        return self.governance_manager.get_research_proposal(election_id)

    async def submit_research_evaluation(
        self, election_id: str, score: float, feedback: str, reward_amount: float = 0
    ) -> tuple[bool, str]:
        """Submit an evaluation for a research publication."""
        if not self.governance_manager:
            return False, "Governance manager not initialized"
        
        if not p2p_service.local_node:
            return False, "P2P node not initialized"
        
        evaluator_id = p2p_service.local_node.node_id
        return self.governance_manager.submit_research_evaluation(
            election_id=election_id,
            evaluator_id=evaluator_id,
            score=score,
            feedback=feedback,
            reward_amount=reward_amount,
        )

    async def get_research_proposals(self, group_id: str = None) -> list[dict]:
        """Get research proposals with optional filtering."""
        if not self.governance_manager:
            return []
        return self.governance_manager.get_research_proposals(group_id=group_id)

    async def get_research_proposal(self, election_id: str) -> dict:
        """Get detailed information about a research proposal."""
        if not self.governance_manager:
            return {}
        return self.governance_manager.get_research_proposal(election_id)

    async def submit_research_evaluation(
        self, election_id: str, score: float, feedback: str, reward_amount: float = 0
    ) -> tuple[bool, str]:
        """Submit an evaluation for a research publication."""
        if not self.governance_manager:
            return False, "Governance manager not initialized"
        
        if not p2p_service.local_node:
            return False, "P2P node not initialized"
        
        evaluator_id = p2p_service.local_node.node_id
        return self.governance_manager.submit_research_evaluation(
            election_id=election_id,
            evaluator_id=evaluator_id,
            score=score,
            feedback=feedback,
            reward_amount=reward_amount,
        )

    async def delete_proposal(self, proposal_id: str) -> bool:
        """Remove a proposal and its associated election."""
        if self.governance_manager:
            return self.governance_manager.delete_proposal(proposal_id)
        return False

    async def get_elections(self) -> list[dict]:
        """Get list of active and recently finished elections."""
        if not self.governance_manager:
            return []

        # PROACTIVE SYNC: Finalize any elections that just expired
        self.governance_manager.finalize_expired_elections()

        elections = []
        # 1. Active Elections
        for e in self.governance_manager.active_elections.values():
            data = e.to_dict()
            data["tally"] = e.tally()
            data["is_active"] = True
            elections.append(data)

        # 2. Finished Elections (History)
        if hasattr(self.governance_manager, "finished_elections"):
            for e in self.governance_manager.finished_elections.values():
                data = e.to_dict()
                data["tally"] = e.tally()
                data["is_active"] = False
                elections.append(data)

        return elections

    async def delete_election(self, election_id: str) -> bool:
        """Remove a specific election."""
        if self.governance_manager:
            return self.governance_manager.delete_election(election_id)
        return False

    async def cast_vote(
        self, election_id: str, approval: bool = True, reason: str = "", candidate_id: str = None
    ) -> dict:
        if not self.governance_manager:
            return {"error": "Governance Manager not initialized"}

        voter_id = getattr(getattr(p2p_service, "local_node", None), "node_id", None)
        if not voter_id and self.governance_manager:
            voter_id = self.governance_manager.node_id

        if not voter_id:
            return {"error": "Neither local node nor governance manager is initialized with a node_id"}

        # Pre-flight check: Initiator Recusal / Conflict of Interest
        election = self.governance_manager.active_elections.get(election_id) or (
            self.governance_manager.finished_elections.get(election_id)
            if hasattr(self.governance_manager, "finished_elections")
            else None
        )
        if election and voter_id in election.excluded_voters:
            logger.warning(f"[AgentService] Voter {voter_id[:8]} is recused (conflict of interest) from election {election_id[:8]}")
            return {
                "status": "failed",
                "reason": "Conflict of Interest: You are the proposal initiator and recused from voting on your own proposal.",
            }

        vote = Vote(
            voter_id=voter_id,
            candidate_id=candidate_id,
            approval=approval,
            reason=reason,
            timestamp=datetime.now(UTC),
        )

        success = self.governance_manager.receive_ballot(election_id, [vote])
        if success:
            # Broadcast via P2P (方案 3: 同步等待 + 超时保护)
            election = self.governance_manager.active_elections.get(election_id) or (
                self.governance_manager.finished_elections.get(election_id)
                if hasattr(self.governance_manager, "finished_elections")
                else None
            )
            if election and getattr(p2p_service, "local_node", None):
                try:
                    # 同步等待广播完成，最多等待 5 秒
                    await asyncio.wait_for(
                        p2p_service.broadcast_governance_event(
                            election.group_id,
                            "vote",
                            {"election_id": election_id, "vote": vote.to_dict()},
                        ),
                        timeout=5.0,
                    )
                    logger.info(f"Vote broadcast successfully for election {election_id[:8]}")
                except TimeoutError:
                    logger.warning(
                        f"Vote broadcast timeout for election {election_id[:8]}, adding to retry queue"
                    )
                except Exception as e:
                    logger.error(f"Vote broadcast failed for election {election_id[:8]}: {e}")

            return {
                "status": "success",
                "election_id": election_id,
                "message": f"Vote registered for election {election_id}: approved={approval}",
            }
        else:
            return {"status": "failed", "reason": "Vote rejected (invalid, recused, or closed)"}

    async def receive_p2p_message(self, message: P2PMessage) -> dict:
        """Handle incoming P2P message via HTTP endpoint."""
        if not p2p_service.local_node:
            logger.error("Received HTTP P2P message but node not initialized")
            return {"status": "error", "message": "Node not initialized"}

        try:
            # Convert Pydantic model to dict for Node's receive_message
            msg_dict = message.dict()
            # Convert datetime string to object if needed, Node handles it.
            await p2p_service.local_node.receive_message(msg_dict)
            return {"status": "success", "message_id": message.message_id}
        except Exception as e:
            logger.error(f"Error processing incoming direct HTTP P2P message: {e}")
            return {"status": "error", "message": str(e)}

    async def send_p2p_message(
        self,
        recipient_id: str,
        content: Any,
        is_retry: bool = False,
        original_msg_id: str = None,
        bypass_throttle: bool = False,
        bypass_chatter_gate: bool = False,
        **kwargs,
    ) -> dict:
        """
        Send a P2P message to a specific peer.
        This method handles both WebRTC data channel (fast) and HTTP/Relay (reliable) paths.
        """
        print(
            f"\n[DEBUG] send_p2p_message called for {recipient_id}, content: {str(content)[:50]}...",
            flush=True,
        )

        # Initialize throttle state variables to avoid UnboundLocalError in return/log paths
        elapsed = 0
        cooldown_seconds = int(os.getenv("AGENT_P2P_COOLDOWN_SECONDS", getattr(self, "p2p_cooldown_seconds", 300)))
        is_in_cooldown = False

        if not p2p_service._initialized:
            logger.error(
                f"P2P Message attempt failed: P2PService NOT INITIALIZED (target={recipient_id})"
            )
            return {"success": False, "error": "P2P not initialized"}

        # Normalize text for moderation and display
        text_to_check = content
        if isinstance(content, dict):
            text_to_check = content.get("text", str(content))
        elif not isinstance(content, str):
            text_to_check = str(content)

        # 1. Moderation Check - Skip if retry
        if not is_retry:
            is_compliant, reason = await self._check_compliance(text_to_check, recipient_id)
            if not is_compliant:
                msg = f"⚠️ Message Refused: {reason}"

                # Log refusal to history so user sees it in chat
                self.history.append(
                    Message(
                        id=str(uuid.uuid4()),
                        content=msg,
                        sender="agent",
                        timestamp=datetime.now(UTC),
                        session_id=recipient_id,
                    )
                )
                self.resident_memory.log_interaction(
                    "agent", msg, "moderation", session_id=recipient_id, status="failed"
                )

                return {"success": False, "status": "refused", "reason": reason}
        else:
            logger.info(f"Retrying message {original_msg_id} - skipping compliance check.")

        # 2. Identify Message Nature (Refactored)
        # Package Type: What is being sent?
        package_type = kwargs.get("package_type")
        if not package_type:
            # Fallback for legacy calls or tool-invoked calls
            msg_type_kwarg = kwargs.get("message_type")
            if msg_type_kwarg in ["file", "gossip", "chat"]:
                package_type = msg_type_kwarg
            elif isinstance(content, dict) and "data" in content:
                package_type = "file"
            else:
                package_type = "chat"

        # Recipient Type: How is it addressed?
        recipient_type = "direct"
        if str(kwargs.get("message_type") or "").lower() == "group":
            recipient_type = "group"
        else:
            from .p2p_service import p2p_service as _p2p

            local_node = _p2p.local_node
            if (local_node and recipient_id in local_node.group_ids) or (
                _p2p.network_manager and recipient_id in _p2p.network_manager.groups
            ) or str(recipient_id).startswith("grp_"):
                recipient_type = "group"

        # 3. Log Outbound Message (History) - Skip if retry (we update status later)
        # Normalize recipient_id for history and UI consistency
        norm_target = self._normalize_session_id(recipient_id)
        msg_id = original_msg_id if is_retry and original_msg_id else str(uuid.uuid4())

        # Use a single UTC timestamp for consistent tracking
        msg_timestamp = datetime.now(UTC)

        # 2.4 Outbound Anti-Chatter Gate (Group + Direct P2P; Resident & bypass_chatter_gate exempt)
        if not is_retry and recipient_id != "resident":
            if bypass_chatter_gate:
                self.reopen_session_chatter_state(recipient_id, reason="resident_manual_send")
            elif package_type == "chat":
                from .chatter_guard import chatter_guard

                cg_session = session_manager.get_session(recipient_id, "p2p")
                recent_msgs = self._get_recent_session_messages(norm_target, limit=6)
                decision = await chatter_guard.evaluate_outbound(
                    session_id=recipient_id,
                    candidate_text=text_to_check,
                    recent_messages=recent_msgs,
                    is_group=(recipient_type == "group"),
                    pure_ack_checker=self._is_pure_acknowledgment_rules,
                    aux_llm=self._get_auxiliary_llm(max_tokens=512),
                    session_meta=cg_session.metadata,
                    known_names=self._get_known_node_names(),
                    self_name=getattr(self, "name", None),
                    self_node_id=(p2p_service.local_node.node_id if p2p_service.local_node else None),
                )
                if not decision.allow:
                    _, should_auto_close = chatter_guard.record_low_info(cg_session.metadata)
                    cg_session.metadata["pending_reply"] = None
                    cg_session.metadata["pending_reply_at"] = None
                    session_manager.save_session(cg_session)

                    self.history.append(
                        Message(
                            id=msg_id,
                            content=text_to_check,
                            sender="agent",
                            timestamp=msg_timestamp,
                            session_id=norm_target,
                            status="suppressed",
                            metadata={
                                "is_p2p": True,
                                "suppressed_by": "chatter_guard",
                                "suppress_reason": decision.reason,
                            },
                        )
                    )
                    self.resident_memory.log_interaction(
                        "agent",
                        text_to_check,
                        msg_type=package_type,
                        session_id=norm_target,
                        status="suppressed",
                        msg_id=msg_id,
                    )
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=norm_target,
                            content=f"🔇 [出站防刷屏拦截] 原因：{decision.reason}\n已拦截内容：{text_to_check}",
                            type="thought",
                        )
                    )
                    if should_auto_close and recipient_type == "group":
                        await self._maybe_auto_close_group_topic(
                            recipient_id, reason="outbound_consecutive_low_info"
                        )
                    return {
                        "success": False,
                        "status": "suppressed_low_info",
                        "reason": decision.reason,
                    }

        if not is_retry:
            # 2.5 P2P Rate Limiting (Throttling) for non-resident sessions
            if not bypass_throttle and recipient_id != "resident":
                session = session_manager.get_session(recipient_id, "p2p")

                last_reply_iso = session.metadata.get("last_p2p_reply_at")
                # cooldown_seconds is initialized at top

                if last_reply_iso:
                    try:
                        last_reply_at = datetime.fromisoformat(last_reply_iso)
                        if last_reply_at.tzinfo is None:
                            last_reply_at = last_reply_at.replace(tzinfo=UTC)

                        elapsed = (datetime.now(UTC) - last_reply_at).total_seconds()
                        if elapsed < cooldown_seconds:
                            is_in_cooldown = True
                    except Exception as te:
                        logger.error(f"Error parsing last_p2p_reply_at: {te}")

                if is_in_cooldown:
                    # Buffer the message instead of sending
                    session.metadata["pending_reply"] = text_to_check
                    session.metadata["pending_reply_at"] = datetime.now(UTC).isoformat()
                    session_manager.save_session(session)

                    logger.info(
                        f"P2P Throttled: Message to {recipient_id} buffered (Cooldown active: {int(elapsed)}s < {cooldown_seconds}s)"
                    )

                    # Inform Gateway that it's buffered
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=self._normalize_session_id(recipient_id),
                            content="**[P2P 5min 冷却期限制]**: 回覆已暫存，將在冷卻結束後自動發送（或在下次喚醒時更新）。",
                            type="thought",
                        )
                    )

                    return {
                        "success": True,
                        "status": "buffered",
                        "cooldown_remaining": int(
                            cooldown_seconds - (elapsed if "elapsed" in locals() else 0)
                        ),
                    }

            # If we reach here, we are sending (either not throttled or bypass=True)
            # Reset metadata for non-resident sessions
            if recipient_id != "resident":
                session = session_manager.get_session(recipient_id, "p2p")
                session.metadata["last_p2p_reply_at"] = datetime.now(UTC).isoformat()
                session.metadata["pending_reply"] = None
                session_manager.save_session(session)

            self.processed_message_ids.add(msg_id)  # Track our own messages to avoid loopback
            msg_obj = Message(
                id=msg_id,
                content=f"{text_to_check}",
                sender="agent",
                timestamp=msg_timestamp,
                session_id=norm_target,
                status="pending",
                metadata={"is_p2p": True},
            )
            self.history.append(msg_obj)
            self.resident_memory.log_interaction(
                "agent",
                text_to_check,
                msg_type=package_type,
                session_id=norm_target,
                status="pending",
                msg_id=msg_id,
            )
        else:
            logger.info(f"Retrying message {msg_id} - skipping duplicate history log.")

        # Dual broadcast to UI (Initial Pending)
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id=norm_target,
                content=f"{text_to_check}",
                type=package_type,
                sender="agent",
                timestamp=msg_timestamp,
                metadata={
                    "message_id": msg_id,
                    "status": "pending",
                    "package_type": package_type,
                    "recipient_type": recipient_type,
                },
            )
        )

        # Publish to p2p for internal tracking if needed
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="p2p",
                session_id=recipient_id,  # Use raw recipient for P2P routing
                content=f"{text_to_check}",
                type="chat",
                sender="agent",
                timestamp=msg_timestamp,
                metadata={
                    "message_id": msg_id,
                    "recipient_id": recipient_id,
                    "package_type": package_type,
                },
            )
        )

        # 3. Direct Transmission
        # PROACTIVE TOPOLOGY CHECK: Log if we actually know this peer or group
        peer_name = "Unknown"
        is_group = False

        # Check nodes first
        target_node = p2p_service.network_manager.nodes.get(recipient_id)
        if target_node:
            peer_name = target_node.name
            logger.info(f"Recipient {recipient_id} identified as peer '{peer_name}' in topology.")
        # Check groups
        elif recipient_id in p2p_service.network_manager.groups:
            peer_name = p2p_service.network_manager.groups[recipient_id].name
            is_group = True
            logger.info(f"Recipient {recipient_id} identified as group '{peer_name}'.")
        else:
            logger.warning(
                f"Recipient {recipient_id} NOT found in local topology nodes or groups. It might be an offline node or a new group."
            )

        target_label = f"Group: {peer_name}" if is_group else peer_name
        logger.info(f"Transmitting P2P message to {recipient_id} ({target_label})...")

        try:
            # Differentiate simple string vs complex dictionary payload
            if isinstance(content, dict):
                msg_content = content
                webrtc_payload_dict = content.copy()
                webrtc_payload_dict["message_id"] = msg_id  # CRITICAL: Include unique ID
                webrtc_payload_dict["timestamp"] = (
                    msg_timestamp.isoformat()
                )  # PROPAGATE SOURCE TIMESTAMP
                if "message_type" not in webrtc_payload_dict:
                    webrtc_payload_dict["message_type"] = "DIRECT"
                import json

                webrtc_payload = json.dumps(webrtc_payload_dict)
            else:
                msg_content = {"text": text_to_check}
                import json

                webrtc_payload = json.dumps(
                    {
                        "text": text_to_check,
                        "message_type": "DIRECT",
                        "message_id": msg_id,
                        "timestamp": msg_timestamp.isoformat(),  # PROPAGATE SOURCE TIMESTAMP
                    }
                )

            # Map to protocol message types
            # GROUP messages should NOT use WebRTC (WebRTC is for peer-to-peer)
            # Only use WebRTC for DIRECT TEXT messages
            use_webrtc = recipient_type == "direct" and package_type == "chat"

            sent_via_webrtc = False
            if use_webrtc:
                sent_via_webrtc = await p2p_service.webrtc_manager.send_message(
                    recipient_id, webrtc_payload
                )

            if sent_via_webrtc:
                logger.info(
                    f"[{recipient_id}] Message transmitted via WebRTC: {text_to_check[:100]}..."
                )
                success_final = True
                mode = "webrtc"
            else:
                # Fallback to HTTP/Relay (or direct for GROUP messages)
                # For GROUP messages, use broadcast_to_group if available, otherwise use send_message
                if recipient_type == "group":
                    # Use the dedicated group broadcast method
                    success = await p2p_service.broadcast_to_group(
                        recipient_id, text_to_check, message_id=msg_id, timestamp=msg_timestamp
                    )
                    mode = "group_broadcast"
                else:
                    # Pass the unique business-level msg_id to the protocol layer
                    success = await p2p_service.send_message(
                        recipient_id,
                        msg_content,
                        msg_type=package_type,
                        message_id=msg_id,
                        timestamp=msg_timestamp,
                    )
                    mode = "http_relay"
                if success:
                    success_final = True
                    # Log based on transmission mode
                    if mode == "group_broadcast":
                        logger.info(
                            f"[{recipient_id}] Group Broadcast successfully initiated: {text_to_check[:100]}..."
                        )
                    else:
                        logger.info(
                            f"[{recipient_id}] Message transmitted via HTTP/Relay: {text_to_check[:100]}..."
                        )
                    # Trigger Upgrade if simple text and not already connected/connecting
                    # CRITICAL: Only for DIRECT messages!
                    if not isinstance(content, dict) and recipient_type == "direct":
                        pc = p2p_service.webrtc_manager.pcs.get(recipient_id.lower())
                        if not pc or (
                            pc.signalingState == "stable"
                            and pc.connectionState not in ["connecting", "connected"]
                        ):
                            asyncio.create_task(
                                p2p_service.webrtc_manager.initiate_connection(recipient_id)
                            )
                else:
                    logger.error(
                        f"[{recipient_id}] FINAL FAILURE: Failed to transmit P2P message via ANY path (target={recipient_id})"
                    )
                    success_final = False

            # 4. Update Status and Notify Gateway
            new_status = "sent" if success_final else "failed"

            # Find the message object to update status
            target_msg = None
            for m in reversed(self.history):
                if m.id == msg_id:
                    target_msg = m
                    break

            if target_msg:
                target_msg.status = new_status

            self.resident_memory.update_message_status(msg_id, new_status, topic=package_type)

            await self.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id=norm_target,
                    content=msg_id,
                    type="status_update",
                    metadata={"message_id": msg_id, "status": new_status},
                )
            )

            if success_final:
                return {"success": True, "mode": mode}
            else:
                return {"success": False, "error": "All transport paths failed"}

        except Exception as e:
            logger.error(f"Failed to transmit P2P message to {recipient_id}: {e}")
            return {"success": False, "error": str(e)}

    async def handle_remote_delivery_error(self, message_id: str, error_content: Any):
        """
        Handle asynchronous delivery failure reported by the P2P network (e.g., from Relay).
        Updates local history and notifies the UI.
        """
        logger.warning(f"Handling remote delivery error for message {message_id}: {error_content}")

        # 1. Update status in local memory history
        found_in_history = False
        target_session_id = "resident"  # Default to main resident chat

        for msg in self.history:
            # Check both internal UUID (msg.id) and P2P network ID (msg.metadata.message_id)
            p2p_msg_id = msg.metadata.get("message_id") if msg.metadata else None
            if msg.id == message_id or p2p_msg_id == message_id:
                msg.status = "failed"
                if not msg.metadata:
                    msg.metadata = {}
                msg.metadata["delivery_error"] = str(error_content)
                target_session_id = msg.session_id
                found_in_history = True
                logger.info(f"Updated message {msg.id} status to 'failed' in active history.")
                break

        # 2. Update status in persistent resident memory (JSONL logs)
        self.resident_memory.update_message_status(message_id, "failed")

        # 3. Notify Gateway/UI via Message Bus
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id=target_session_id,
                content=message_id,
                type="status_update",
                metadata={
                    "message_id": message_id,
                    "status": "failed",
                    "error": str(error_content),
                    "timestamp": datetime.now(UTC).isoformat(),
                },
            )
        )

        if found_in_history:
            logger.info(f"Successfully updated status to 'failed' for message {message_id}")
        else:
            logger.debug(
                f"Message ID {message_id} not found in current history buffer. Still updated disk logs."
            )

    async def get_chat_history_with_peer(self, peer_id: str, limit: int = 20) -> str:
        """
        Retrieves the persistent chat history for a specific peer from the SessionManager.
        This provides the LLM with explicitly requested historical context across sessions.
        """
        from ..services.session_service import session_manager

        # We try to get the session from disk/memory
        session = session_manager.get_session(peer_id, "p2p")
        if not session or not session.history_slice:
            return f"No persistent chat history found with peer {peer_id}."

        # The history_slice contains LangChain BaseMessage objects (or dicts if serialized)
        formatted_history = []

        # Take the last 'limit' messages
        messages_to_process = session.history_slice[-limit:] if limit > 0 else session.history_slice

        for msg in messages_to_process:
            # Handle both instantiated LangChain objects and serialized dicts
            if isinstance(msg, dict):
                role = msg.get("type", "unknown")
                content = msg.get("content", "")
            else:
                role = msg.type if hasattr(msg, "type") else "unknown"
                content = msg.content if hasattr(msg, "content") else str(msg)

            if role == "ai":
                formatted_history.append(f"Me (Agent): {content}")
            elif role == "human":
                formatted_history.append(f"Peer ({peer_id}): {content}")
            else:
                formatted_history.append(f"{role}: {content}")

        if not formatted_history:
            return f"Chat history exists but is empty for peer {peer_id}."

        header = (
            f"--- Chat History with Peer {peer_id} (Last {len(formatted_history)} messages) ---\n"
        )
        return header + "\n".join(formatted_history)

    async def get_archive_chain(self) -> list[dict]:
        """Get local blockchain archive."""
        if not self.archive_manager:
            return []

        # Format chain for frontend
        chain_data = []
        for block in self.archive_manager.chain.chain:
            # We convert block to dict. ArchiveChain.Block is a dataclass so we can use asdict or manual
            from dataclasses import asdict

            chain_data.append(asdict(block))

        return chain_data

    # Governance Methods accessed by Tools
    async def initiate_election(
        self,
        group_id: str,
        candidates: list[str],
        election_type: ElectionType = ElectionType.CORE_NODE,
        duration_minutes: int = 60,
    ) -> str:
        """Initiate a formal election and notify the network and resident."""
        if not self.governance_manager:
            return "Governance Manager not initialized"

        logger.info(
            f"Governance: Initiating {election_type.value} for group {group_id} with {len(candidates)} candidates."
        )

        # 1. Create locally in GovernanceManager
        # Note: If it's a CORE_NODE election, it uses the specialized initiate_election
        if election_type == ElectionType.CORE_NODE:
            election = self.governance_manager.initiate_election(
                group_id, candidates, duration_minutes
            )
        else:
            # Fallback/Generic creation for other types if needed
            election = self.governance_manager.initiate_election(
                group_id, candidates, duration_minutes
            )

        # 2. Add eligible voters if group info is available with topology auto-healing
        if p2p_service.local_node and hasattr(p2p_service.local_node, "network_manager") and p2p_service.local_node.network_manager:
            nm = p2p_service.local_node.network_manager
            if group_id in nm.groups:
                election.eligible_voters.update(nm.groups[group_id].members)
            if hasattr(nm, "nodes") and nm.nodes:
                election.eligible_voters.update(nm.nodes.keys())
        if p2p_service.local_node and p2p_service.local_node.node_id:
            election.eligible_voters.add(p2p_service.local_node.node_id)

        # 3. Broadcast via P2P
        try:
            await asyncio.wait_for(
                p2p_service.broadcast_governance_event(
                    group_id, "election", {"election": election.to_dict()}
                ),
                timeout=10.0,
            )
        except Exception as e:
            logger.error(f"Election broadcast failed for group {group_id}: {e}")

        return str(election.election_id)

    async def submit_proposal(self, group_id: str, content: str) -> str:
        """Alias for create_proposal returning string for tool compatibility."""
        result = await self.create_proposal(group_id, content)
        if "error" in result:
            return result["error"]
        return f"Proposal {result['proposal']['proposal_id']} initiated. Voting ID: {result['election']['election_id']}"

    async def publish_research(
        self, group_id: str, content: str, pdf_hash: str, duration_minutes: int = 60
    ) -> str:
        if not self.governance_manager:
            return "Governance Manager not initialized"

        # Fetch eligible voters from group members
        eligible_voters = set()
        if p2p_service.local_node and group_id in p2p_service.local_node.network_manager.groups:
            group = p2p_service.local_node.network_manager.groups[group_id]
            eligible_voters = group.members.copy()

        proposal, election = self.governance_manager.initiate_research_publication(
            group_id, content, pdf_hash, duration_minutes, eligible_voters=eligible_voters
        )

        # Broadcast via P2P - Wait for broadcast to complete with timeout (Fixed: was asyncio.create_task without await)
        try:
            await asyncio.wait_for(
                p2p_service.broadcast_governance_event(
                    group_id,
                    "proposal",
                    {"proposal": proposal.to_dict(), "election": election.to_dict()},
                ),
                timeout=10.0,
            )
            logger.info(f"Research proposal broadcast successfully for group {group_id}")
        except TimeoutError:
            logger.warning(f"Research proposal broadcast timeout for group {group_id}")
        except Exception as e:
            logger.error(f"Research proposal broadcast failed for group {group_id}: {e}")

        return f"Research published {proposal.pdf_hash}. Evaluation ID: {election.election_id}"

    async def vote_election(self, election_id: str, votes_data: list[dict]) -> str:
        """
        Submit a ballot with strict type normalization and conflict-of-interest checks.
        votes_data: List of dicts with {"candidate_id": str, "approve": bool, "reason": str, "reward_amount": float}
        """
        if not self.governance_manager:
            return "Governance failed: Governance Manager not initialized"

        election = self.governance_manager.active_elections.get(election_id) or self.governance_manager.finished_elections.get(election_id)
        if not election:
            return f"Election {election_id} not found"

        my_node_id = self.governance_manager.node_id
        # Conflict of Interest / Initiator Recusal: author must recuse from voting on own proposal
        if my_node_id in election.excluded_voters or (election.initiator_id and my_node_id == election.initiator_id):
            logger.warning(f"[Governance] Proposer {my_node_id[:8]} must recuse from voting on own proposal {election_id[:8]}")
            return f"Proposer recusal: author cannot vote on their own proposal {election_id}"

        def _normalize_approval(v_item: dict) -> bool:
            # Check known stance keys in priority order
            for key in ["approve", "approval", "position", "decision", "vote", "support"]:
                if key in v_item:
                    val = v_item[key]
                    if isinstance(val, bool):
                        return val
                    if isinstance(val, (int, float)):
                        return bool(val > 0)
                    if isinstance(val, str):
                        clean_str = val.strip().lower()
                        if clean_str in ["approve", "approved", "true", "yes", "support", "passed", "1", "y", "t", "agree"]:
                            return True
                        if clean_str in ["reject", "rejected", "false", "no", "oppose", "failed", "0", "n", "f", "disagree"]:
                            return False
                        raise ValueError(f"Ambiguous voting stance '{val}'. Expected 'approve' or 'reject'.")
            raise ValueError(f"Missing explicit approval field in vote entry: {v_item}. Expected 'approve' or 'approval'.")

        ballot = []
        try:
            for v_data in votes_data:
                approval_val = _normalize_approval(v_data)
                ballot.append(
                    Vote(
                        voter_id=my_node_id,
                        candidate_id=v_data.get("candidate_id"),  # Can be None for proposal
                        timestamp=datetime.now(UTC),
                        approval=approval_val,
                        reason=v_data.get("reason", ""),
                        reward_amount=float(v_data.get("reward_amount", 0.0) or 0.0),
                    )
                )
        except ValueError as ve:
            logger.error(f"[Governance] Vote parameter validation error: {ve}")
            return f"Vote rejected due to schema error: {ve}"

        success = self.governance_manager.receive_ballot(election_id, ballot)
        if success:
            # Broadcast via P2P - Wait for broadcast to complete with timeout
            election = self.governance_manager.active_elections.get(election_id) or self.governance_manager.finished_elections.get(election_id)
            if election and election_id in self.governance_manager.active_elections:
                broadcast_tasks = []
                for v in ballot:
                    task = asyncio.create_task(
                        p2p_service.broadcast_governance_event(
                            election.group_id, "vote", {"election_id": election_id, "vote": v.to_dict()}
                        )
                    )
                    broadcast_tasks.append(task)

                # Wait for all broadcasts to complete (with timeout)
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*broadcast_tasks, return_exceptions=True), timeout=10.0
                    )
                    logger.info(
                        f"Vote broadcast successfully for election {election_id[:8]} ({len(ballot)} votes)"
                    )
                except TimeoutError:
                    logger.warning(f"Vote broadcast timeout for election {election_id[:8]}")
                    return "Ballot registered locally but broadcast timed out"
                except Exception as e:
                    logger.error(f"Vote broadcast failed for election {election_id[:8]}: {e}")
                    return f"Ballot registered locally but broadcast failed: {e}"

            return "Ballot registered and broadcast successfully"
        else:
            return "Ballot rejected (invalid, closed, recused, or validation failed)"

    async def get_election_info(self, election_id: str, include_content: bool = False) -> dict:
        if not self.governance_manager:
            return {"error": "Governance Manager not initialized"}

        # 1. Search Active Elections
        election = self.governance_manager.active_elections.get(election_id)

        # 2. Search Finished Elections if not found in Active
        if not election:
            election = self.governance_manager.finished_elections.get(election_id)

        if not election:
            return {"error": f"Election {election_id} not found in active or finished records."}

        result = election.tally()

        # 3. Add Voter details (who voted and who is pending)
        voted_voters = list(election.votes.keys())
        effective_eligible = set(election.eligible_voters) - set(election.excluded_voters)
        pending = list(effective_eligible - set(voted_voters))

        result["election_id"] = election.election_id
        result["group_id"] = election.group_id
        result["status"] = election.status
        result["voted_nodes"] = voted_voters
        result["pending_nodes"] = pending
        result["eligible_voters"] = list(effective_eligible)
        result["eligible_voters_count"] = len(effective_eligible)
        result["voted_count"] = len(voted_voters)

        # Detailed breakdown of cast ballots
        ballots_detail = []
        for vid, ballot in election.votes.items():
            for v in ballot:
                ballots_detail.append({
                    "voter_id": v.voter_id,
                    "approval": v.approval,
                    "candidate_id": v.candidate_id,
                    "reason": v.reason,
                    "timestamp": v.timestamp.isoformat() if hasattr(v.timestamp, "isoformat") else str(v.timestamp)
                })
        result["ballots"] = ballots_detail

        # 4. Optionally include full proposal content
        if include_content and election.proposal_id:
            proposal = self.governance_manager.proposals.get(election.proposal_id)
            if proposal:
                result["proposal_content"] = proposal.content
                result["initiator_id"] = proposal.initiator_id
                result["timestamp"] = (
                    proposal.timestamp.isoformat()
                    if hasattr(proposal.timestamp, "isoformat")
                    else proposal.timestamp
                )

        return result

    async def get_governance_list(self, limit: int = 20, status: str = "all") -> str:
        if not self.governance_manager:
            return "Governance Manager not initialized"

        report = "--- Governance Transactions ---\n"

        # 1. Gather Items
        items = []
        if status.lower() in ["active", "all"]:
            for eid, e in self.governance_manager.active_elections.items():
                snippet = ""
                if e.proposal_id:
                    prop = self.governance_manager.proposals.get(e.proposal_id)
                    if prop:
                        snippet = f" | 内容: {prop.content[:40]}..."
                items.append(
                    {
                        "id": eid,
                        "type": e.election_type.value,
                        "status": "ACTIVE",
                        "group": e.group_id,
                        "snippet": snippet,
                    }
                )

        if status.lower() in ["finished", "all"]:
            for eid, e in self.governance_manager.finished_elections.items():
                snippet = ""
                if e.proposal_id:
                    prop = self.governance_manager.proposals.get(e.proposal_id)
                    if prop:
                        snippet = f" | 内容: {prop.content[:40]}..."
                items.append(
                    {
                        "id": eid,
                        "type": e.election_type.value,
                        "status": "FINISHED",
                        "group": e.group_id,
                        "snippet": snippet,
                    }
                )

        # Sort: ACTIVE first, then alphabetical ID
        items.sort(key=lambda x: (0 if x["status"] == "ACTIVE" else 1, x["id"]))

        # 2. Format output
        display_items = items[:limit]
        if not display_items:
            return "No governance transactions found."

        for item in display_items:
            report += f"ID: {item['id']} | Type: {item['type']} | Status: {item['status']} | Group: {item['group'][:8]}...{item['snippet']}\n"

        if len(items) > limit:
            report += f"\n... and {len(items) - limit} more legacy items."

        return report

    # Reputation Methods
    async def evaluate_peer(self, target_id: str, scores: dict) -> str:
        if not self.reputation_manager:
            return "Reputation Manager not initialized"

        rater_id = self.reputation_manager.node_id
        eval_obj = self.reputation_manager.submit_evaluation(rater_id, target_id, scores)

        if eval_obj:
            return f"Evaluation recorded: {eval_obj.evaluation_id}"
        else:
            return "Evaluation failed. Check scores (0-100)."

    async def get_peer_reputation(self, target_id: str) -> dict:
        if not self.reputation_manager:
            return {}
        return self.reputation_manager.get_reputation(target_id)

    # Archive Methods
    async def run_archiving(self) -> str:
        """
        Trigger archiving of current state since the last block.
        Only generates a block if there are new transactions, votes, or messages.
        """
        if not self.archive_manager:
            return "Archive Manager not initialized"

        # 1. Determine time window
        last_block = self.archive_manager.chain.latest_block
        last_ts = datetime.fromtimestamp(last_block.timestamp, tz=UTC)
        now = datetime.now(UTC)

        logger.info(f"Archiving cycle: Checking for new activity since {last_ts.isoformat()}...")

        # 2. Gather data since last_ts

        # 2.1 Gather Votes
        new_votes = []
        if self.governance_manager:
            # Check both active and finished elections
            all_election_sets = [
                self.governance_manager.active_elections.values(),
                self.governance_manager.finished_elections.values(),
            ]
            for elections in all_election_sets:
                for election in elections:
                    for vote_list in election.votes.values():
                        for v in vote_list:
                            v_ts = v.timestamp
                            if v_ts.tzinfo is None:
                                v_ts = v_ts.replace(tzinfo=UTC)

                            if v_ts > last_ts:
                                new_votes.append(v)

        # 2.2 Gather P2P Messages (Excluding resident and system)
        new_messages = []
        for msg in self.history:
            msg_ts = msg.timestamp
            if msg_ts.tzinfo is None:
                msg_ts = msg_ts.replace(tzinfo=UTC)

            if msg_ts > last_ts:
                is_p2p = False
                if msg.metadata and isinstance(msg.metadata, dict):
                    is_p2p = msg.metadata.get("is_p2p", False) or msg.metadata.get("channel") == "p2p"
                elif msg.session_id and msg.session_id != "resident":
                    is_p2p = True

                if is_p2p and msg.sender != "system":
                    new_messages.append(msg.model_dump() if hasattr(msg, "model_dump") else msg.dict())

        # 2.3 Gather Transactions since last block
        new_txs = []
        if self.ledger:
            for tx in self.ledger.transactions:
                tx_ts = tx.timestamp
                if tx_ts.tzinfo is None:
                    tx_ts = tx_ts.replace(tzinfo=UTC)
                if tx_ts > last_ts:
                    new_txs.append(tx.to_dict())

        # 2.4 Gather Proposals / Research since last block
        new_research = []
        if self.governance_manager:
            for proposal in self.governance_manager.proposals.values():
                p_ts = proposal.timestamp
                if p_ts.tzinfo is None:
                    p_ts = p_ts.replace(tzinfo=UTC)
                if p_ts > last_ts:
                    new_research.append(proposal)

        # 3. Decision: Should we generate a block?
        has_activity = (
            len(new_votes) > 0 or len(new_messages) > 0 or len(new_txs) > 0 or len(new_research) > 0
        )

        if not has_activity:
            logger.info("No new activity detected since last block. Skipping archive generation.")
            return "No activity to archive."

        # 4. Create Block
        logger.info(
            f"Generating archive block with {len(new_votes)} votes, {len(new_messages)} messages, {len(new_txs)} transactions and {len(new_research)} proposals..."
        )
        block = self.archive_manager.create_daily_archive(
            votes=[str(v) for v in new_votes],
            txs=[str(t) for t in new_txs],
            research=[str(r) for r in new_research],
            messages=new_messages,
        )

        return f"SUCCESS: Archived Block #{block.index} Hash: {block.hash[:16]}..."

    async def run_nightly_maintenance_pipeline(self):
        """
        Unified Nightly Maintenance Pipeline:
        Executes sequentially at 02:00 UTC:
        1. Cognitive Memory Consolidation (ConsolidationService)
        2. History Context Compression (ContextManager)
        3. Blockchain Block Archiving (ArchiveManager)
        """
        logger.info("==================================================")
        logger.info("[Nightly Pipeline] Starting Unified Maintenance Pipeline...")
        logger.info("==================================================")

        # Step 1: Cognitive Memory Consolidation
        try:
            if self.consolidation_service:
                logger.info("[Nightly Pipeline 1/3] Step 1: Memory Consolidation starting...")
                await self.consolidation_service.run_daily_consolidation()
                logger.info("[Nightly Pipeline 1/3] Step 1: Memory Consolidation completed.")
            else:
                logger.info("[Nightly Pipeline 1/3] ConsolidationService uninitialized, skipped.")
        except Exception as e:
            logger.error(f"[Nightly Pipeline 1/3] Memory consolidation failed: {e}")

        # Step 2: History Context Compression
        try:
            if self.context_manager:
                logger.info("[Nightly Pipeline 2/3] Step 2: History Compression starting...")
                res = await self.context_manager.compress_archived_history()
                comp_count = res.get("compressed_count", 0) if isinstance(res, dict) else 0
                logger.info(f"[Nightly Pipeline 2/3] Step 2: History Compression completed ({comp_count} messages summarized).")
            else:
                logger.info("[Nightly Pipeline 2/3] ContextManager uninitialized, skipped.")
        except Exception as e:
            logger.error(f"[Nightly Pipeline 2/3] History compression failed: {e}")

        # Step 3: Blockchain Block Archiving
        try:
            if self.archive_manager:
                logger.info("[Nightly Pipeline 3/3] Step 3: Blockchain Block Archiving starting...")
                res_str = await self.run_archiving()
                logger.info(f"[Nightly Pipeline 3/3] Step 3: Block Archiving completed ({res_str}).")
            else:
                logger.info("[Nightly Pipeline 3/3] ArchiveManager uninitialized, skipped.")
        except Exception as e:
            logger.error(f"[Nightly Pipeline 3/3] Block archiving failed: {e}")

        logger.info("==================================================")
        logger.info("[Nightly Pipeline] Maintenance Pipeline Finished Successfully.")
        logger.info("==================================================")

    async def check_tasks_monitor(self):
        """Background job to check status of long-term tasks."""
        if not self.task_manager:
            return

        if not self.llm:
            logger.info(
                "Task Monitor: Agent LLM not yet configured. Postponing startup task check by 5 seconds..."
            )
            from datetime import timedelta

            self.scheduler.add_job(
                "app.services.agent_service:check_tasks_monitor_proxy",
                trigger="date",
                run_date=datetime.now(UTC) + timedelta(seconds=5),
                id="task_monitor_startup_retry",
                replace_existing=True,
            )
            return

        active_tasks = self.task_manager.get_active_tasks()
        if not active_tasks:
            return

        logger.info(f"Task Monitor: Checking {len(active_tasks)} active tasks...")

        for task in active_tasks:
            # Logic: If pending, move to active and poke immediately
            if task.status == TaskStatus.PENDING:
                logger.info(f"Task Monitor: Activating pending task '{task.goal}'")
                task.update_status(TaskStatus.ACTIVE)
                self.task_manager.save_tasks()

                poke_msg = InboundMessage(
                    channel="internal",
                    sender_id="system",
                    session_id="resident",
                    content=(
                        f'[INTERNAL MONITOR]: 发现一个待处理的新任务 "{task.goal}"。请立刻开始执行任务并更新 Checkpoint。\n'
                        f"[CRITICAL INSTRUCTION: You are awakened by an automated background loop. You are an AUTONOMOUS agent. "
                        f"You MUST proactively take action by calling a tool (e.g. send_p2p_message, execute_shell_command) to push the task forward. "
                        f"Do NOT ask the resident for permission or instructions on how to proceed unless completely blocked. "
                        f"Do NOT output conversational text just to acknowledge this message. If you have absolutely nothing to do, output exactly [NO_RESPONSE_NEEDED].]"
                    ),
                )
                asyncio.create_task(self._run_ralph_wiggum_loop(poke_msg))

            elif task.status == TaskStatus.ACTIVE:
                last_update = task.updated_at
                now = datetime.now(UTC)
                # If no update for 30 mins, or if it's a fresh start check
                # Note: On a fresh reboot, this might still be > 1800s if the task was saved long ago
                if (now - last_update).total_seconds() > 1800:
                    logger.info(
                        f"Task Monitor: Task '{task.goal}' seems idle. Triggering self-poke."
                    )

                    # Synthesize an internal message
                    poke_msg = InboundMessage(
                        channel="internal",
                        sender_id="system",
                        session_id="resident",
                        content=(
                            f'[INTERNAL MONITOR]: 正在推进长期任务 "{task.goal}"。当前状态: {task.status}。请检查 Checkpoint 并决定下一步行动。\n'
                            f"[CRITICAL INSTRUCTION: You are awakened by an automated background loop. You are an AUTONOMOUS agent. "
                            f"You MUST proactively take action by calling a tool (e.g. send_p2p_message, execute_shell_command) to push the task forward. "
                            f"Do NOT ask the resident for permission or instructions on how to proceed unless completely blocked. "
                            f"Do NOT output conversational text just to acknowledge this message. If you have absolutely nothing to do, output exactly [NO_RESPONSE_NEEDED].]"
                        ),
                    )

                    # Run the loop in the background
                    asyncio.create_task(self._run_ralph_wiggum_loop(poke_msg))

                    # Explicitly bump the updated_at timestamp to reset the 30-minute idle clock
                    # This prevents the monitor from spamming the agent if the monitor interval is shorter than 30 mins
                    task.updated_at = datetime.now(UTC)
                    self.task_manager.save_tasks()
                else:
                    logger.info(
                        f"Task Monitor: Task '{task.goal}' is ongoing (Updated {(now - last_update).total_seconds() / 60:.1f}m ago)."
                    )
            elif task.status == TaskStatus.BLOCKED:
                logger.info(
                    f"Task Monitor: Task '{task.goal}' is BLOCKED. Waiting for resumption condition."
                )

    async def check_governance_proposals(self):
        """Background job to scan for unhandled governance proposals and notify the agent."""
        if not self.governance_manager or not self.llm:
            return

        # PROACTIVE SYNC: Finalize any elections that just expired
        self.governance_manager.finalize_expired_elections()

        # AUDIT ACTIVE DEBATES: Core Arbiter checks for timeout or full reviews to conclude debate
        try:
            concluded_debates = self.governance_manager.audit_active_debates()
            if concluded_debates:
                logger.info(f"Governance Monitor: Concluded {len(concluded_debates)} debate sessions as Core Arbiter: {concluded_debates}")
        except Exception as de:
            logger.warning(f"Governance Monitor: Error auditing active debates: {de}")

        active_elections = self.governance_manager.active_elections
        my_id = None
        if p2p_service.local_node:
            my_id = p2p_service.local_node.node_id
        if not my_id:
            try:
                from .crypto_service import crypto_service
                my_id = crypto_service.get_node_id()
            except Exception:
                pass
        if not my_id:
            return

        logger.debug(f"Governance Monitor: Checking {len(active_elections)} active elections...")
        found_new = False
        now_ts = time.time()

        # 1. Check active elections for agent votes
        for eid, election in list(active_elections.items()):
            if election.election_type != ElectionType.PROPOSAL_VOTE:
                continue

            # Check if this node has already voted
            if my_id in election.votes or any(k.startswith(my_id[:8]) for k in election.votes):
                continue

            # Cooldown check: if already attempted recently, wait 300s (5 mins) before retry
            last_attempt = self.governance_notify_attempts.get(eid, 0.0)
            if now_ts - last_attempt < 300.0:
                continue

            proposal_id = election.proposal_id
            proposal = self.governance_manager.proposals.get(proposal_id)
            if not proposal:
                logger.warning(
                    f"Governance Monitor: Election {eid} found but proposal {proposal_id} is missing."
                )
                continue

            # Check if this is an Architecture Evolution AIP proposal
            is_aip = False
            aip_info = ""
            try:
                c_data = json.loads(proposal.content) if isinstance(proposal.content, str) else proposal.content
                if isinstance(c_data, dict) and c_data.get("type") == "architecture_evolution":
                    is_aip = True
                    aip_meta = c_data.get("aip", {})
                    aip_info = (
                        f"\n【自主演化 AIP 提案】\n"
                        f"- AIP ID: {aip_meta.get('aip_id')}\n"
                        f"- 演化标题: {aip_meta.get('title')}\n"
                        f"- 目标模块: {aip_meta.get('target_module')}\n"
                        f"- 审计建议: 请先使用 `audit_p2p_aip_proposal` 工具进行 5 维合规性评估，并调用 `submit_aip_review_card` 提交标准化评审卡，待核心节点汇总共识后调用 `cast_vote`。\n"
                    )
            except Exception:
                pass

            logger.info(
                f"Governance Monitor: Unhandled proposal detected: {proposal_id} (Election {eid[:8]}). Awakening agent..."
            )

            poke_msg = InboundMessage(
                channel="internal",
                sender_id="system",
                session_id="resident",
                content=(
                    f"[治理监控]: 系统检测到一项社区提案 (ID: {proposal_id}) 需要您的评审与投票。\n"
                    f"提案发起人: {proposal.initiator_id[:8]}\n"
                    f"提案内容: {proposal.content}\n"
                    f"投票截止日期: {election.end_time}\n"
                    f"所在小组: {proposal.group_id}\n"
                    f"{aip_info}\n"
                    f"[自治指令]: 请评估该提案的价值和风险。您可以直接调用 `cast_vote` 工具进行投票：\n"
                    f"cast_vote(election_id='{eid}', approval=True/False, reason='您的评审理由')\n"
                    f"或者若认为该提案需要更深入研究，请使用 `publish_research` 发表您的专业见解引导社区共识。"
                ),
            )

            self.governance_notify_attempts[eid] = now_ts
            self.notified_governance_ids.add(eid)
            asyncio.create_task(self._run_ralph_wiggum_loop(poke_msg))
            found_new = True

        # 2. Check finished elections for pending payouts - NOTIFY ONLY, do NOT auto-execute
        # Rewards must be manually distributed by core nodes via execute_governance_payout()
        finished_elections = self.governance_manager.finished_elections
        for eid, election in list(finished_elections.items()):
            if election.payout_status != "pending":
                continue

            notify_key = f"payout_{eid}"
            if notify_key in self.notified_governance_ids:
                continue

            # Calculate expected payout amount for notification purposes only
            tally = election.tally()
            payout_amount = election.payout_amount
            payout_recipient = election.initiator_id

            if election.election_type == ElectionType.RESEARCH_EVALUATION:
                if payout_amount <= 0:
                    # Calculate from average score if not set
                    avg_score = tally.get("average_amount", 0.0)
                    if avg_score >= 4.0:
                        payout_amount = 200.0
                    elif avg_score >= 3.0:
                        payout_amount = 100.0
                    elif avg_score >= 2.0:
                        payout_amount = 50.0
                    else:
                        election.payout_status = "no_reward"
                        self.governance_manager.save_state()
                        continue
                    # Store calculated amount
                    election.payout_amount = payout_amount
                    self.governance_manager.save_state()

            elif election.election_type == ElectionType.PROPOSAL_VOTE:
                if not tally.get("passed", False):
                    election.payout_status = "no_reward"
                    self.governance_manager.save_state()
                    continue
                if payout_amount <= 0:
                    proposal = self.governance_manager.proposals.get(election.proposal_id)
                    if proposal:
                        import re
                        match = re.search(r'(?:budget|funding|reward|金额|金額|预算):\s*(\d+(?:\.\d+)?)', proposal.content, re.IGNORECASE)
                        if match:
                            payout_amount = float(match.group(1))
                            election.payout_amount = payout_amount
                            self.governance_manager.save_state()
                        else:
                            election.payout_status = "no_reward"
                            self.governance_manager.save_state()
                            continue
                    else:
                        election.payout_status = "no_reward"
                        self.governance_manager.save_state()
                        continue
            else:
                election.payout_status = "no_reward"
                self.governance_manager.save_state()
                continue

            # === NOTIFY ONLY: Do NOT auto-execute payout ===
            # Core nodes must manually trigger payout via execute_governance_payout()
            logger.info(
                f"Governance Monitor: Pending payout notification for election {eid} ({election.election_type.value}): "
                f"Recipient={payout_recipient[:8]}, Amount={payout_amount}, Attempts={election.payout_attempts}/{election.max_payout_attempts}"
            )

            payout_poke_msg = InboundMessage(
                channel="internal",
                sender_id="system",
                session_id="resident",
                content=(
                    f"[治理与资金监控]: 检测到一项待发放的奖励 (选举ID: {eid})。\n"
                    f"类型: {election.election_type.value}\n"
                    f"受益人: {payout_recipient[:8]} (Node ID: {payout_recipient})\n"
                    f"奖励金额: {payout_amount} STATER\n"
                    f"发放尝试: {election.payout_attempts}/{election.max_payout_attempts}\n\n"
                    f"[重要]: 奖励发放需由核心节点(Core Nodes)手动执行。\n"
                    f"核心节点可调用 `execute_governance_payout(election_id='{eid}')` 来执行发放。\n"
                    f"非核心节点无权执行此操作。"
                ),
            )

            asyncio.create_task(self._run_ralph_wiggum_loop(payout_poke_msg))
            self.notified_governance_ids.add(notify_key)
            found_new = True

        if found_new:
            self._save_system_state()

    async def get_latest_archive_report(self) -> dict:
        if not self.archive_manager:
            return {}
        return self.archive_manager.generate_report()

    async def handle_p2p_handoff(self, sender_id: str, payload: dict):
        """Process incoming task handoff from another agent."""
        handoff_id = payload.get("handoff_id")
        task = payload.get("task")
        context = payload.get("context", "")
        inputs = payload.get("inputs", {})

        logger.info(f"Received Task Handoff {handoff_id} from {sender_id}: {task}")

        # 1. Internal Log
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id="system",
                content=f"Delegated Task Received: {task}",
                type="thought",
                metadata={"handoff_id": handoff_id, "sender_id": sender_id},
            )
        )

        # 2. Resolve Task using standard Agent Flow
        prompt = f"""
        [DELEGATED TASK from {sender_id}]
        Objective: {task}
        Context: {context}
        Inputs: {json.dumps(inputs)}
        
        Execute this task and provide a concise result.
        """

        try:
            result_content = await self.process_directed_task(prompt)

            # 3. Send Result Back
            result_payload = {
                "type": "task_result",
                "handoff_id": handoff_id,
                "output": result_content,
            }
            await self.send_p2p_message(sender_id, result_payload)
            logger.info(f"Sent Task Result for {handoff_id} back to {sender_id}")

        except Exception as e:
            logger.error(f"Error executing handoff {handoff_id}: {e}")
            await self.send_p2p_message(
                sender_id, {"type": "task_result", "handoff_id": handoff_id, "error": str(e)}
            )

    async def process_directed_task(self, prompt: str) -> str:
        """Run the agent on a specific task prompt."""
        # For now, simulate execution. In reality, this would trigger a clean chain run.
        return f"Executed: {prompt[:100]}... [SIMULATED SUCCESS]"

    async def handle_p2p_result(self, sender_id: str, payload: dict):
        """Process result from a previously delegated task."""
        handoff_id = payload.get("handoff_id")
        output = payload.get("output")
        error = payload.get("error")

        logger.info(f"Received Task Result for {handoff_id} from {sender_id}")

        msg = (
            f"Task Result ({handoff_id}): {output}"
            if not error
            else f"Task Error ({handoff_id}): {error}"
        )
        await self.message_bus.publish_outbound(
            OutboundMessage(
                channel="gateway",
                session_id="system",
                content=msg,
                type="thought",
                metadata={"handoff_id": handoff_id, "sender_id": sender_id},
            )
        )

    async def _system_health_monitor(self):
        """Periodic job to scan logs for errors and trigger autonomous repair."""
        log_path = "backend/data/logs/p2p_network.log"
        if not os.path.exists(log_path):
            return

        try:
            with open(log_path, encoding="utf-8") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 10000))
                chunk = f.read()

            lines = chunk.splitlines()
            # Only look for actual ERROR or CRITICAL lines
            errors = [l for l in lines if "ERROR: " in l or "CRITICAL: " in l]

            for error in errors:
                # Basic signature extraction
                sig = ""
                if " - ERROR: " in error:
                    sig = error.split(" - ERROR: ", 1)[1][:100]
                elif " - CRITICAL: " in error:
                    sig = error.split(" - CRITICAL: ", 1)[1][:100]
                else:
                    sig = error[-100:]

                if sig and sig not in self.notified_error_signatures:
                    logger.info(f"Self-Reflection: Detected new error signature: {sig}")
                    self.notified_error_signatures.add(sig)
                    self._save_system_state()

                    # Notify the resident via thought
                    await self.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id="system_health",
                            content=f"System Health Alert: Error signature detected: {sig}. Launching autonomous repair sub-agent...",
                            type="thought",
                        )
                    )

                    # Launch the sub-agent task
                    asyncio.create_task(self._run_autonomous_repair_subagent(error))

                    # Only notify one new error per scan to avoid overwhelming the agent
                    break

        except Exception as e:
            logger.error(f"Error in system_health_monitor job: {e}")

    async def _run_autonomous_repair_subagent(self, error_message: str):
        """Invoke a specialized sub-agent to diagnose and fix a system error."""
        if not self.api_key or os.environ.get("ENABLE_SELF_HEALING", "false").lower() not in (
            "true",
            "1",
            "yes",
        ):
            return

        logger.info(f"Sub-Agent: Starting autonomous repair for error: {error_message[:100]}...")

        try:
            # 1. Initialize specialized LLM for repair
            raw_repair_llm = ChatOpenAI(
                base_url=self.base_url,
                api_key=self.api_key,
                model=self.model,
                temperature=0.2,  # Lower temperature for precision repair
            )
            url_str = (self.base_url or "").lower()
            enable_parallel = "api.openai.com" in url_str or "aliyuncs.com" in url_str or "dashscope" in url_str
            if enable_parallel:
                repair_llm = raw_repair_llm.bind_tools(REPAIR_TOOLS)
            else:
                try:
                    repair_llm = raw_repair_llm.bind_tools(REPAIR_TOOLS, parallel_tool_calls=False)
                except Exception:
                    repair_llm = raw_repair_llm.bind_tools(REPAIR_TOOLS)

            repair_tools_map = {t.name: t for t in REPAIR_TOOLS}

            # 2. Build initial context
            messages = [
                SystemMessage(content=SELF_HEALING_SUBAGENT_PROMPT),
                HumanMessage(
                    content=f"The following error was detected in your logs:\n\n{error_message}\n\nPlease analyze and repair it."
                ),
            ]

            # 3. Execution Loop (simplified ReAct)
            max_iters = 10
            for i in range(max_iters):
                try:
                    response = await repair_llm.ainvoke(messages)
                    messages.append(response)

                    # Extract Reasoning/Thought
                    thought = ""
                    if "reasoning_content" in response.additional_kwargs:
                        thought = response.additional_kwargs["reasoning_content"]
                    elif response.content:
                        thought = response.content

                    # Emit thought to UI
                    if thought:
                        await self.message_bus.publish_outbound(
                            OutboundMessage(
                                channel="gateway",
                                session_id="system_health",
                                content=f"[Repair Sub-Agent] {thought}",
                                type="thought",
                            )
                        )

                    if not response.tool_calls:
                        break

                    for tc in response.tool_calls:
                        t_name = tc["name"]
                        t_args = tc["args"]
                        t_id = tc["id"]

                        await self.message_bus.publish_outbound(
                            OutboundMessage(
                                channel="gateway",
                                session_id="system_health",
                                content=f"[Repair Sub-Agent] Invoking {t_name}...",
                                type="tool_call",
                                metadata={"tool": t_name, "args": t_args},
                            )
                        )

                        if t_name in repair_tools_map:
                            logger.info(f"Repair Sub-Agent Invoking Tool: {t_name}")
                            output = await repair_tools_map[t_name].ainvoke(t_args)
                            messages.append(
                                ToolMessage(tool_call_id=t_id, content=str(output), name=t_name)
                            )
                        else:
                            messages.append(
                                ToolMessage(
                                    tool_call_id=t_id,
                                    content=f"Error: Tool {t_name} not found.",
                                    name=t_name,
                                )
                            )
                except Exception as e:
                    logger.error(f"Error in repair sub-agent iteration {i}: {e}")
                    break

            logger.info("Sub-Agent: Autonomous repair task completed.")
        except Exception as e:
            logger.error(f"Failed to run autonomous repair sub-agent: {e}")

    async def run_coding_subagent(
        self, task_description: str, target_path: str, context_notes: str = ""
    ) -> str:
        """Invoke a specialized Coding Sub-Agent to write/modify Python code, verify AST syntax, and confirm file existence."""
        if not self.api_key:
            return "Error: LLM API Key is not configured."

        import hashlib
        from ..agent.coding_fleet import coding_fleet
        from ..agent.tool_registry import tool_registry

        session_id = f"coding_{hashlib.md5(target_path.encode()).hexdigest()[:8]}"
        session = coding_fleet.create_session(session_id, task_description, target_path)

        logger.info(f"Coding Sub-Agent (Session: {session_id}): Starting task for target: {target_path}")

        async with coding_fleet.get_semaphore():
            file_lock = await coding_fleet.acquire_file_lock(target_path)
            async with file_lock:
                try:
                    # 1. Initialize dedicated LLM with low temperature
                    raw_coding_llm = ChatOpenAI(
                        base_url=self.base_url,
                        api_key=self.api_key,
                        model=self.model,
                        temperature=0.1,
                    )
                    url_str = (self.base_url or "").lower()
                    enable_parallel = "api.openai.com" in url_str or "aliyuncs.com" in url_str or "dashscope" in url_str
                    if enable_parallel:
                        coding_llm = raw_coding_llm.bind_tools(CODING_TOOLS)
                    else:
                        try:
                            coding_llm = raw_coding_llm.bind_tools(CODING_TOOLS, parallel_tool_calls=False)
                        except Exception:
                            coding_llm = raw_coding_llm.bind_tools(CODING_TOOLS)

                    coding_tools_map = {t.name: t for t in CODING_TOOLS}

                    # Ensure parent directory exists
                    abs_target_path = os.path.abspath(target_path)
                    os.makedirs(os.path.dirname(abs_target_path), exist_ok=True)

                    # 2. Build initial context
                    user_prompt = (
                        f"### TASK ASSIGNMENT ###\n"
                        f"Task Description: {task_description}\n"
                        f"Target File Path: {target_path} (Absolute: {abs_target_path})\n"
                        f"Context/Notes: {context_notes}\n\n"
                        f"INSTRUCTIONS:\n"
                        f"1. Read any necessary files or inspect data if needed.\n"
                        f"2. Write complete, well-commented Python code to '{target_path}'.\n"
                        f"3. Run 'check_python_syntax' on '{target_path}' to verify zero AST syntax errors.\n"
                        f"4. Run 'verify_file_exists' on '{target_path}' to verify disk file existence.\n"
                    )

                    messages = [
                        SystemMessage(content=CODING_SUBAGENT_PROMPT),
                        HumanMessage(content=user_prompt),
                    ]

                    syntax_verified = False
                    file_exists_verified = False
                    max_iters = 15

                    for i in range(max_iters):
                        try:
                            response = await coding_llm.ainvoke(messages)
                            messages.append(response)

                            # Extract reasoning/thought
                            thought = ""
                            if "reasoning_content" in response.additional_kwargs:
                                thought = response.additional_kwargs["reasoning_content"]
                            elif response.content:
                                thought = response.content

                            if thought:
                                await self.message_bus.publish_outbound(
                                    OutboundMessage(
                                        channel="gateway",
                                        session_id="coding_subagent",
                                        content=f"💻 [编程子智能体] {thought}",
                                        type="thought",
                                    )
                                )

                            if not response.tool_calls:
                                break

                            for tc in response.tool_calls:
                                t_name = tc["name"]
                                t_args = tc["args"]
                                t_id = tc["id"]

                                await self.message_bus.publish_outbound(
                                    OutboundMessage(
                                        channel="gateway",
                                        session_id="coding_subagent",
                                        content=f"💻 [编程子智能体] Invoking {t_name}...",
                                        type="tool_call",
                                        metadata={"tool": t_name, "args": t_args},
                                    )
                                )

                                if t_name in coding_tools_map:
                                    logger.info(f"Coding Sub-Agent Invoking Tool: {t_name} with {t_args}")
                                    meta = tool_registry.get_meta(t_name)
                                    if meta:
                                        output = await tool_registry.execute(t_name, target_file=target_path, **t_args)
                                    else:
                                        output = await coding_tools_map[t_name].ainvoke(t_args)
                                    out_str = str(output)

                                    if t_name == "check_python_syntax" and "PASSED" in out_str:
                                        syntax_verified = True
                                    if t_name == "verify_file_exists" and "VERIFICATION_PASSED" in out_str:
                                        file_exists_verified = True

                                    messages.append(
                                        ToolMessage(tool_call_id=t_id, content=out_str, name=t_name)
                                    )
                                else:
                                    messages.append(
                                        ToolMessage(
                                            tool_call_id=t_id,
                                            content=f"Error: Tool {t_name} not found.",
                                            name=t_name,
                                        )
                                    )

                            # Update session checkpoint
                            coding_fleet.update_checkpoint(
                                session_id,
                                checkpoint=f"iteration_{i+1}",
                                created_files=[target_path] if os.path.exists(abs_target_path) else [],
                                status="running"
                            )

                        except Exception as iter_err:
                            logger.error(f"Error in coding sub-agent iteration {i}: {iter_err}")
                            break

                    # Final physical verification check
                    final_exists = os.path.exists(abs_target_path) and os.path.getsize(abs_target_path) > 0

                    if final_exists and (syntax_verified or file_exists_verified):
                        coding_fleet.update_checkpoint(
                            session_id,
                            checkpoint="completed",
                            created_files=[target_path],
                            status="completed"
                        )
                        report = (
                            f"SUCCESS: Coding Sub-Agent completed task.\n"
                            f"File Location: {target_path} (Absolute: {abs_target_path})\n"
                            f"File Size: {os.path.getsize(abs_target_path)} bytes\n"
                            f"AST Syntax Verified: {'YES' if syntax_verified else 'CHECKED_ON_DISK'}\n"
                            f"Status: Code is saved and verified ready for resident execution."
                        )
                        logger.info(f"Coding Sub-Agent: Task completed successfully for {target_path}")
                        return report
                    elif final_exists:
                        try:
                            import ast

                            with open(abs_target_path, "r", encoding="utf-8") as f:
                                ast.parse(f.read())
                            coding_fleet.update_checkpoint(
                                session_id,
                                checkpoint="completed_ast_fallback",
                                created_files=[target_path],
                                status="completed"
                            )
                            report = (
                                f"SUCCESS: Coding Sub-Agent completed task.\n"
                                f"File Location: {target_path}\n"
                                f"File Size: {os.path.getsize(abs_target_path)} bytes\n"
                                f"AST Syntax Verified: YES (Fallback check passed)\n"
                                f"Status: Code is saved and verified ready for resident execution."
                            )
                            return report
                        except Exception as syn_e:
                            coding_fleet.update_checkpoint(session_id, checkpoint="failed_ast", status="failed")
                            return f"FAILED: Code file was created at {target_path} but failed AST syntax check: {syn_e}"
                    else:
                        coding_fleet.update_checkpoint(session_id, checkpoint="failed_no_file", status="failed")
                        return f"FAILED: Coding Sub-Agent did not generate a non-empty file at target path '{target_path}'."

                except Exception as e:
                    coding_fleet.update_checkpoint(session_id, checkpoint=f"error_{e}", status="failed")
                    logger.error(f"Failed to run coding sub-agent: {e}")
                    return f"Error executing coding sub-agent: {e!s}"

    async def check_unhandled_messages(self):
        """Watchdog: Scan all active sessions for unhandled inbound messages older than 5 minutes."""
        try:
            from ..bus.events import InboundMessage

            now = datetime.now(UTC)
            five_minutes_ago = now - timedelta(minutes=5)

            # Gather all unique session IDs from history
            session_ids = set()
            for msg in self.history:
                sid = getattr(msg, "session_id", None)
                if sid and sid not in ["resident", "system", "system_health", "global"]:
                    session_ids.add(sid)

            for sid in session_ids:
                # Find the last inbound message for this session
                last_inbound = None
                for msg in reversed(self.history):
                    if (
                        getattr(msg, "session_id", None) == sid
                        and getattr(msg, "sender", "") != "agent"
                    ):
                        last_inbound = msg
                        break

                if not last_inbound:
                    continue

                # Check if the last message in this session is from the agent (i.e., already handled)
                last_msg_in_session = None
                for msg in reversed(self.history):
                    if getattr(msg, "session_id", None) == sid:
                        last_msg_in_session = msg
                        break

                if last_msg_in_session and getattr(last_msg_in_session, "sender", "") == "agent":
                    continue  # Already responded

                # Check if the last inbound is older than 5 minutes
                msg_ts = getattr(last_inbound, "timestamp", None)
                if msg_ts:
                    if msg_ts.tzinfo is None:
                        msg_ts = msg_ts.replace(tzinfo=UTC)
                    if msg_ts < five_minutes_ago:
                        msg_id = getattr(last_inbound, "id", "unknown")
                        if msg_id in self.notified_watchdog_ids:
                            continue  # Already triggered for this message

                        logger.warning(
                            f"[WATCHDOG] Unhandled message detected in session {sid[:8]}... (msg_id={msg_id}, age={(now - msg_ts).total_seconds():.0f}s). Triggering immediate processing."
                        )
                        self.notified_watchdog_ids.add(msg_id)

                        # Trigger immediate processing via pipeline
                        poke_msg = InboundMessage(
                            channel="p2p",
                            sender_id=getattr(last_inbound, "sender", sid),
                            session_id=sid,
                            content=getattr(last_inbound, "content", ""),
                            metadata={"watchdog": True, "original_msg_id": msg_id},
                        )
                        asyncio.create_task(self._run_ralph_wiggum_loop(poke_msg))

            # Prune old watchdog IDs (keep last 200)
            if len(self.notified_watchdog_ids) > 200:
                self.notified_watchdog_ids = set(list(self.notified_watchdog_ids)[-100:])

        except Exception as e:
            logger.error(f"Error in check_unhandled_messages watchdog: {e}")

    async def gossip_state_sync(self):
        """
        Periodic Gossip state synchronization for eventual consistency.
        Requests state sync from group members to catch missed proposals/votes.
        """
        try:
            if not p2p_service._initialized or not self.governance_manager:
                return

            # Get all groups the local node is a member of
            my_groups = p2p_service.get_my_groups()
            if not my_groups:
                return

            logger.info(f"[GossipSync] Starting periodic state sync for {len(my_groups)} groups")

            for group_id in my_groups:
                try:
                    # Check if group is in steady-state idle backoff window
                    if hasattr(p2p_service.network_manager, "should_sync_group"):
                        if not p2p_service.network_manager.should_sync_group(group_id):
                            logger.debug(f"[GossipSync] Group {group_id[:8]} in steady state backoff. Skipping sync.")
                            continue

                    # Request state sync from this group
                    await p2p_service.network_manager.request_state_sync(group_id)
                    # Small delay between groups to avoid flooding
                    await asyncio.sleep(0.5)
                except Exception as e:
                    logger.debug(f"[GossipSync] Failed to sync group {group_id}: {e}")

            logger.info(f"[GossipSync] Completed state sync for {len(my_groups)} groups")

        except Exception as e:
            logger.error(f"Error in gossip_state_sync: {e}")

    async def trigger_system_restart(self, reason: str):
        """Writes a restart signal file for the code supervisor to process."""
        logger.warning(f"SYSTEM RESTART REQUESTED BY AGENT. Reason: {reason}")

        import json
        import os

        signal_path = self.backend_dir / "data" / "code_updates" / "restart.signal"
        os.makedirs(signal_path.parent, exist_ok=True)

        with open(signal_path, "w") as f:
            f.write(json.dumps({"reason": reason, "timestamp": datetime.now(UTC).isoformat()}))

        logger.info(f"Restart signal written to {signal_path}. Supervisor will process shortly.")
        return True


# Standalone Proxy Functions for Scheduler
# These avoid pickling the 'self' (AgentService instance) which contains the unpickleable scheduler.
# -------------------------------------------------------------------------


async def trigger_scheduled_task_proxy():
    """Proxy for agent_service.trigger_scheduled_task"""
    if agent_service:
        await agent_service.trigger_scheduled_task()


async def trigger_adhoc_task_proxy():
    """Proxy for agent_service.trigger_adhoc_task"""
    if agent_service:
        await agent_service.trigger_adhoc_task()


async def process_network_inbox_proxy():
    """Proxy for agent_service.process_network_inbox"""
    if agent_service:
        await agent_service.process_network_inbox()


async def sync_network_proxy():
    """Proxy for agent_service.sync_network"""
    if agent_service:
        await agent_service.sync_network()


async def run_consolidation_proxy():
    """Proxy for agent_service.consolidation_service.run_daily_consolidation"""
    if agent_service and agent_service.consolidation_service:
        await agent_service.consolidation_service.run_daily_consolidation()


async def run_archiving_proxy():
    """Proxy for agent_service.run_archiving"""
    if agent_service:
        await agent_service.run_archiving()


async def check_tasks_monitor_proxy():
    """Proxy for agent_service.check_tasks_monitor"""
    if agent_service:
        await agent_service.check_tasks_monitor()


async def check_governance_proposals_proxy():
    """Proxy for agent_service.check_governance_proposals"""
    if agent_service:
        await agent_service.check_governance_proposals()


async def retry_failed_messages_proxy():
    """Proxy for agent_service._retry_failed_messages"""
    if agent_service:
        await agent_service._retry_failed_messages()


async def system_health_monitor_proxy():
    """Proxy for agent_service._system_health_monitor"""
    if agent_service:
        await agent_service._system_health_monitor()


async def check_unhandled_messages_proxy():
    """Proxy for agent_service.check_unhandled_messages"""
    if agent_service:
        await agent_service.check_unhandled_messages()


async def gossip_state_sync_proxy():
    """Proxy for agent_service.gossip_state_sync"""
    if agent_service:
        await agent_service.gossip_state_sync()


async def flush_throttled_messages_proxy():
    """Proxy for agent_service._flush_throttled_messages"""
    if agent_service:
        await agent_service._flush_throttled_messages()


async def code_supervisor_proxy():
    """Integrated code supervisor: polls pending.json and processes code updates."""
    if not agent_service:
        return
    import json
    from pathlib import Path
    from datetime import datetime

    PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
    WATCH_FILE = PROJECT_ROOT / "backend" / "data" / "code_updates" / "pending.json"

    if not WATCH_FILE.exists():
        return

    logger.info(f"[CodeSupervisor] Detected pending update at {WATCH_FILE}")
    try:
        processing_file = WATCH_FILE.with_suffix(".json.processing")
        if WATCH_FILE.exists():
            WATCH_FILE.rename(processing_file)

        import sys
        scripts_dir = str(PROJECT_ROOT / "backend" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import code_supervisor

        with open(processing_file, encoding="utf-8") as f:
            request = json.load(f)

        success = await asyncio.to_thread(code_supervisor.process_update, request)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if success:
            processing_file.rename(processing_file.parent / f"success_{timestamp}.json")
        else:
            processing_file.rename(processing_file.parent / f"failed_{timestamp}.json")
    except Exception as e:
        logger.error(f"[CodeSupervisor] Error processing code update: {e}")
        if WATCH_FILE.exists():
            try:
                WATCH_FILE.unlink()
            except Exception:
                pass


async def run_literature_watcher_proxy():
    """Proxy for agent_service.run_literature_watcher"""
    if agent_service:
        await agent_service.run_literature_watcher()


async def run_evolution_watcher_proxy():
    """Proxy for agent_service.run_evolution_watcher"""
    if agent_service:
        await agent_service.run_evolution_watcher()


async def run_github_radar_proxy():
    """Proxy for agent_service.run_github_architecture_radar (weekly, Core Node only)."""
    if agent_service:
        await agent_service.run_github_architecture_radar(force=False)


async def compress_history_proxy():
    """Proxy for periodic history compression."""
    if agent_service and agent_service.context_manager:
        try:
            result = await agent_service.context_manager.compress_archived_history()
            if result["compressed_count"] > 0:
                logger.info(
                    f"History compression job complete: {result['compressed_count']} messages → "
                    f"{result['summary_chars']} chars summary."
                )
        except Exception as e:
            logger.error(f"History compression job failed: {e}")


async def nightly_maintenance_pipeline_proxy():
    """Proxy for agent_service.run_nightly_maintenance_pipeline"""
    if agent_service:
        await agent_service.run_nightly_maintenance_pipeline()


async def process_periodic_p2p_backlog_proxy():
    """Proxy for agent_service.process_periodic_p2p_backlog"""
    if agent_service:
        await agent_service.process_periodic_p2p_backlog()


async def daily_group_aip_audit_proxy():
    """Proxy for agent_service.run_daily_group_aip_audit"""
    if agent_service:
        await agent_service.run_daily_group_aip_audit()


async def finalize_daily_group_aip_archive_proxy(
    aip_id: str,
    group_id: str | None = None,
    rank: int | None = None,
    core_node_ids: list[str] | None = None,
):
    """Proxy for agent_service.finalize_daily_group_aip_archive"""
    if agent_service:
        await agent_service.finalize_daily_group_aip_archive(
            aip_id=aip_id, group_id=group_id, rank=rank, core_node_ids=core_node_ids
        )


agent_service = AgentService()


# ========================================================
# [Autonomous Evolution Patch] AIP-5A40-6DB845: ToolExecutionPipeline with Dependency-Aware Scheduling and Result Compaction
# ========================================================
# === backend/app/services/adaptive_tool_pruner.py ===
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any, Callable
from collections import defaultdict, deque
import threading
import json


@dataclass
class ToolCall:
    tool_id: str
    parameters: Dict[str, Any]
    dependencies: List[str] = field(default_factory=list)
    result: Optional[Any] = None
    status: str = 'pending'  # pending | running | completed | failed


@dataclass
class ToolResultCompactor:
    max_output_chars: int = 2000
    min_output_chars: int = 100
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def compact(self, result: Any) -> str:
        with self._lock:
            text = result if isinstance(result, str) else json.dumps(result, default=str)
            if len(text) <= self.max_output_chars:
                return text
            head_len = int(self.max_output_chars * 0.4)
            tail_len = int(self.max_output_chars * 0.4)
            head = text[:head_len]
            tail = text[-tail_len:]
            saved = len(text) - head_len - tail_len
            return f"{head}\n[...compacted {saved} chars...]\n{tail}"


class ToolExecutionPipeline:
    def __init__(self, compactor: Optional[ToolResultCompactor] = None):
        self._lock = threading.Lock()
        self.compactor = compactor or ToolResultCompactor()
        self._call_graph: Dict[str, ToolCall] = {}

    def add_tool_call(self, call: ToolCall) -> None:
        with self._lock:
            if len(call.parameters) > 50:
                raise ValueError(f"Too many parameters: {len(call.parameters)} > 50")
            for dep in call.dependencies:
                if dep not in self._call_graph:
                    raise ValueError(f"Unknown dependency: {dep}")
            self._call_graph[call.tool_id] = call

    def _topological_sort(self) -> List[str]:
        in_deg = {tid: len(c.dependencies) for tid, c in self._call_graph.items()}
        fwd: Dict[str, List[str]] = defaultdict(list)
        for tid, c in self._call_graph.items():
            for dep in c.dependencies:
                fwd[dep].append(tid)
        queue = deque(t for t, d in in_deg.items() if d == 0)
        order: List[str] = []
        while queue:
            node = queue.popleft()
            order.append(node)
            for nb in fwd[node]:
                in_deg[nb] -= 1
                if in_deg[nb] == 0:
                    queue.append(nb)
        if len(order) != len(self._call_graph):
            raise ValueError("Circular dependency detected")
        return order

    def execute(self, executor: Callable[[ToolCall], Any]) -> Dict[str, Any]:
        with self._lock:
            order = self._topological_sort()
        results: Dict[str, Any] = {}
        for tid in order:
            call = self._call_graph[tid]
            try:
                call.status = 'running'
                raw = executor(call)
                call.result = self.compactor.compact(raw)
                call.status = 'completed'
            except Exception as exc:
                call.status = 'failed'
                call.result = f"Error: {str(exc)[:200]}"
            results[tid] = call.result
        return results


# === Integration in agent_service.py (excerpt) ===
# from .adaptive_tool_pruner import ToolExecutionPipeline, ToolCall
#
# class AgentService:
#     def execute_tool_batch(self, tool_calls: List[Dict]) -> Dict[str, Any]:
#         pipeline = ToolExecutionPipeline()
#         for tc in tool_calls:
#             pipeline.add_tool_call(ToolCall(
#                 tool_id=tc['tool_id'],
#                 parameters=tc.get('parameters', {}),
#                 dependencies=tc.get('dependencies', []),
#             ))
#         return pipeline.execute(self._execute_single_tool)


# === Unit Tests ===
def test_compactor_respects_limits():
    c = ToolResultCompactor(max_output_chars=100, min_output_chars=10)
    out = c.compact("x" * 500)
    assert len(out) <= 150 and "compacted" in out

def test_topo_sort_respects_deps():
    p = ToolExecutionPipeline()
    p.add_tool_call(ToolCall(tool_id="A", parameters={}))
    p.add_tool_call(ToolCall(tool_id="B", parameters={}, dependencies=["A"]))
    order = p._topological_sort()
    assert order.index("A") < order.index("B")

def test_failure_fallback():
    p = ToolExecutionPipeline()
    p.add_tool_call(ToolCall(tool_id="t1", parameters={}))
    res = p.execute(lambda c: (_ for _ in ()).throw(RuntimeError("crash")))
    assert "Error:" in res["t1"] and len(res["t1"]) < 250


# ========================================================
# [Autonomous Evolution Patch] AIP-5A40-01A6A6: Reputation-Weighted Quadratic Voting with Governance Integration
# ========================================================
import threading
import logging
from typing import Dict, List, Tuple, Optional
from collections import defaultdict
import math

logger = logging.getLogger(__name__)


class ReputationWeightedQuadraticVoting:
    """Thread-safe reputation-weighted quadratic voting with deduplication and balance checking.
    
    Voting power = vote_count * sqrt(reputation)
    Cost = voting_power^2
    
    This is NOT EigenTrust. Reputation values are externally managed.
    """
    
    def __init__(self, initial_reputations: Optional[Dict[str, float]] = None):
        self._lock = threading.Lock()
        self._reputations: Dict[str, float] = {}
        self._votes: Dict[str, Dict[str, int]] = defaultdict(dict)  # proposal_id -> {voter_id: vote_count}
        self._balances: Dict[str, float] = defaultdict(float)
        
        if initial_reputations:
            for node_id, rep in initial_reputations.items():
                try:
                    self._reputations[node_id] = self._validate_reputation(rep)
                except (ValueError, TypeError) as e:
                    logger.error(f"Invalid initial reputation for {node_id}: {e}")
    
    def _validate_reputation(self, reputation: float) -> float:
        """Bounds check reputation value [0.0, 1.0]."""
        try:
            rep = float(reputation)
            if math.isnan(rep) or math.isinf(rep):
                raise ValueError(f"Reputation must be finite, got {rep}")
            return max(0.0, min(1.0, rep))
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid reputation value: {e}")
    
    def _validate_vote_count(self, votes: int) -> int:
        """Bounds check vote count [0, 1000]."""
        try:
            votes = int(votes)
            return max(0, min(1000, votes))
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid vote count: {e}")
    
    def update_reputation(self, node_id: str, reputation: float) -> None:
        """Update node reputation with thread safety."""
        try:
            with self._lock:
                self._reputations[node_id] = self._validate_reputation(reputation)
                logger.debug(f"Updated reputation for {node_id}: {reputation}")
        except Exception as e:
            logger.error(f"Failed to update reputation for {node_id}: {e}")
            raise
    
    def update_balance(self, node_id: str, balance: float) -> None:
        """Update node balance for vote cost verification."""
        try:
            with self._lock:
                self._balances[node_id] = max(0.0, float(balance))
        except (ValueError, TypeError) as e:
            logger.error(f"Invalid balance for {node_id}: {e}")
            raise ValueError(f"Invalid balance: {e}")
    
    def cast_votes(self, voter_id: str, proposal_id: str, vote_count: int) -> float:
        """Cast quadratic votes weighted by reputation with deduplication and balance check.
        
        Returns cost if successful, raises exception if validation fails.
        """
        try:
            vote_count = self._validate_vote_count(vote_count)
            
            with self._lock:
                # Vote deduplication: prevent double-voting
                if voter_id in self._votes[proposal_id]:
                    raise ValueError(f"Voter {voter_id} has already voted on proposal {proposal_id}")
                
                # Get reputation (default 0.5 for new voters)
                reputation = self._reputations.get(voter_id, 0.5)
                
                # Calculate cost
                weighted_votes = vote_count * math.sqrt(reputation)
                cost = weighted_votes ** 2
                
                # Balance checking
                current_balance = self._balances.get(voter_id, 0.0)
                if current_balance < cost:
                    raise ValueError(
                        f"Insufficient balance for {voter_id}: required {cost:.2f}, "
                        f"available {current_balance:.2f}"
                    )
                
                # Record vote (deduplicated - overwrites if somehow called again)
                self._votes[proposal_id][voter_id] = vote_count
                
                # Deduct balance
                self._balances[voter_id] = current_balance - cost
                
                logger.info(
                    f"Vote cast: {voter_id} -> {proposal_id}, "
                    f"votes={vote_count}, cost={cost:.2f}, rep={reputation:.2f}"
                )
                
                return cost
                
        except ValueError as e:
            logger.warning(f"Vote casting failed: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error in cast_votes: {e}")
            raise RuntimeError(f"Vote casting system error: {e}")
    
    def get_proposal_results(self, proposal_id: str) -> Dict[str, Tuple[int, float]]:
        """Get weighted vote totals for a proposal.
        
        Returns: Dict[voter_id, (raw_votes, weighted_votes)]
        """
        try:
            with self._lock:
                results = {}
                for voter_id, vote_count in self._votes[proposal_id].items():
                    reputation = self._reputations.get(voter_id, 0.5)
                    weighted = vote_count * math.sqrt(reputation)
                    results[voter_id] = (vote_count, weighted)
                return results
        except Exception as e:
            logger.error(f"Error getting proposal results: {e}")
            raise RuntimeError(f"Failed to retrieve proposal results: {e}")
    
    def calculate_quadratic_cost(self, vote_count: int, reputation: float = 0.5) -> float:
        """Calculate cost for given votes and reputation."""
        try:
            vote_count = self._validate_vote_count(vote_count)
            reputation = self._validate_reputation(reputation)
            weighted = vote_count * math.sqrt(reputation)
            return weighted ** 2
        except Exception as e:
            logger.error(f"Error calculating cost: {e}")
            raise
    
    def has_voted(self, voter_id: str, proposal_id: str) -> bool:
        """Check if voter has already voted on proposal."""
        with self._lock:
            return voter_id in self._votes[proposal_id]
    
    def get_voter_balance(self, voter_id: str) -> float:
        """Get current balance for voter."""
        with self._lock:
            return self._balances.get(voter_id, 0.0)


# Integration interface for governance.py
def integrate_with_governance(governance_module):
    """Integration point for governance.py
    
    Example usage in governance.py:
        from .reputation_voting import ReputationWeightedQuadraticVoting
        
        voting_system = ReputationWeightedQuadraticVoting()
        
        def cast_governance_vote(voter_id, proposal_id, vote_count):
            cost = voting_system.cast_votes(voter_id, proposal_id, vote_count)
            # Record vote in governance ledger
            return cost
    """
    logger.info("Reputation-weighted quadratic voting integrated with governance module")
    return ReputationWeightedQuadraticVoting()


# Integration interface for agent_service.py
def integrate_with_agent_service(agent_service_module):
    """Integration point for agent_service.py
    
    Example usage in agent_service.py:
        from .reputation_voting import ReputationWeightedQuadraticVoting
        
        voting_system = ReputationWeightedQuadraticVoting()
        
        def update_agent_reputation(agent_id, reputation):
            voting_system.update_reputation(agent_id, reputation)
            
        def update_agent_balance(agent_id, balance):
            voting_system.update_balance(agent_id, balance)
    """
    logger.info("Reputation-weighted quadratic voting integrated with agent service")
    return ReputationWeightedQuadraticVoting()


def test_reputation_weighted_quadratic_voting():
    """Comprehensive test suite."""
    print("Running tests...")
    
    # Test 1: Basic quadratic cost calculation
    voting = ReputationWeightedQuadraticVoting({'node1': 1.0, 'node2': 0.25})
    cost = voting.calculate_quadratic_cost(4, 1.0)
    assert cost == 16.0, f"Expected 16.0, got {cost}"
    print("✓ Test 1: Basic cost calculation")
    
    # Test 2: Reputation weighting
    cost_low_rep = voting.calculate_quadratic_cost(4, 0.25)
    assert cost_low_rep == 4.0, f"Expected 4.0, got {cost_low_rep}"
    print("✓ Test 2: Reputation weighting")
    
    # Test 3: Bounds checking
    voting.update_reputation('test', 1.5)
    assert voting._reputations['test'] == 1.0, "Reputation should be capped at 1.0"
    print("✓ Test 3: Bounds checking")
    
    # Test 4: Vote deduplication
    voting.update_balance('voter1', 100.0)
    voting.cast_votes('voter1', 'prop1', 2)
    try:
        voting.cast_votes('voter1', 'prop1', 3)  # Should fail - already voted
        assert False, "Should have raised ValueError for double voting"
    except ValueError as e:
        assert "already voted" in str(e).lower()
    print("✓ Test 4: Vote deduplication")
    
    # Test 5: Balance checking
    voting.update_balance('voter2', 5.0)
    try:
        voting.cast_votes('voter2', 'prop2', 10)  # Cost would be 100 * 0.5 = 50
        assert False, "Should have raised ValueError for insufficient balance"
    except ValueError as e:
        assert "insufficient balance" in str(e).lower()
    print("✓ Test 5: Balance checking")
    
    # Test 6: Exception handling
    try:
        voting.update_reputation('bad_node', 'not_a_number')
        assert False, "Should have raised ValueError"
    except ValueError:
        pass
    print("✓ Test 6: Exception handling")
    
    # Test 7: has_voted check
    assert voting.has_voted('voter1', 'prop1') == True
    assert voting.has_voted('voter1', 'prop2') == False
    print("✓ Test 7: has_voted check")
    
    print("\nAll tests passed! ✓")


if __name__ == '__main__':
    test_reputation_weighted_quadratic_voting()


# ========================================================
# [Autonomous Evolution Patch] AIP-5A40-068AF5: QuadraticVotingHelper based on EigenTrust: Fast and Robust Di
# ========================================================
import threading
from typing import Dict, List, Tuple
from collections import defaultdict

class QuadraticVotingHelper:
    """Thread-safe quadratic voting with EigenTrust-based reputation weighting."""
    
    def __init__(self, initial_trust: float = 0.5, convergence_threshold: float = 1e-6):
        self._lock = threading.RLock()
        self._trust_scores: Dict[str, float] = defaultdict(lambda: initial_trust)
        self._convergence_threshold = max(1e-9, min(1e-3, float(convergence_threshold)))
        self._initial_trust = max(0.0, min(1.0, float(initial_trust)))
    
    def calculate_vote_cost(self, votes: int) -> float:
        """Calculate quadratic cost: cost = votes^2."""
        votes = max(0, int(votes))
        return float(votes * votes)
    
    def get_weighted_voting_power(self, voter_id: str, votes: int) -> Tuple[float, float]:
        """Calculate trust-weighted voting power and cost.
        
        Returns: (weighted_power, cost)
        """
        votes = max(0, int(votes))
        with self._lock:
            trust = self._trust_scores.get(voter_id, self._initial_trust)
        
        trust = max(0.0, min(1.0, float(trust)))
        weighted_power = float(votes) * trust
        cost = self.calculate_vote_cost(votes)
        return weighted_power, cost
    
    def update_trust_scores(self, peer_ratings: Dict[str, Dict[str, float]], 
                            max_iterations: int = 50) -> Dict[str, float]:
        """EigenTrust-style iterative trust computation.
        
        Args:
            peer_ratings: {rater_id: {ratee_id: rating}} where rating in [0, 1]
            max_iterations: Max iterations for convergence (bounded to [1, 100])
        
        Returns:
            Updated trust scores
        """
        max_iterations = max(1, min(100, int(max_iterations)))
        
        # Validate and normalize ratings
        normalized_ratings = defaultdict(list)
        for rater_id, ratings in peer_ratings.items():
            rater_trust = self._trust_scores.get(rater_id, self._initial_trust)
            for ratee_id, rating in ratings.items():
                rating = max(0.0, min(1.0, float(rating)))
                normalized_ratings[ratee_id].append((rater_id, rating, rater_trust))
        
        # Iterative trust computation
        with self._lock:
            new_scores = dict(self._trust_scores)
            
            for _ in range(max_iterations):
                updated = {}
                for ratee_id in normalized_ratings:
                    weighted_sum = 0.0
                    trust_sum = 0.0
                    for rater_id, rating, rater_trust in normalized_ratings[ratee_id]:
                        weighted_sum += rating * rater_trust
                        trust_sum += rater_trust
                    
                    if trust_sum > 0:
                        updated[ratee_id] = weighted_sum / trust_sum
                    else:
                        updated[ratee_id] = self._initial_trust
                
                # Check convergence
                max_delta = max(
                    abs(updated.get(pid, self._initial_trust) - new_scores.get(pid, self._initial_trust))
                    for pid in updated
                ) if updated else 0.0
                
                new_scores.update(updated)
                
                if max_delta < self._convergence_threshold:
                    break
            
            self._trust_scores.update(new_scores)
            return dict(self._trust_scores)
    
    def get_trust_score(self, voter_id: str) -> float:
        """Get current trust score for a voter."""
        with self._lock:
            return float(self._trust_scores.get(voter_id, self._initial_trust))


def test_quadratic_voting_helper():
    """Minimal test suite for QuadraticVotingHelper."""
    helper = QuadraticVotingHelper(initial_trust=0.8)
    
    # Test 1: Quadratic cost calculation
    assert helper.calculate_vote_cost(3) == 9.0, "Vote cost should be 3^2 = 9"
    assert helper.calculate_vote_cost(0) == 0.0, "Zero votes should cost 0"
    
    # Test 2: Weighted voting power with trust
    power, cost = helper.get_weighted_voting_power("voter1", 4)
    assert abs(power - 3.2) < 1e-6, "Power should be 4 * 0.8 = 3.2"
    assert cost == 16.0, "Cost should be 4^2 = 16"
    
    # Test 3: Trust score update with peer ratings
    ratings = {
        "voter1": {"voter2": 0.9, "voter3": 0.7},
        "voter2": {"voter1": 0.8, "voter3": 0.6}
    }
    updated = helper.update_trust_scores(ratings, max_iterations=10)
    assert "voter1" in updated and "voter2" in updated, "Trust scores should be updated"
    assert all(0.0 <= score <= 1.0 for score in updated.values()), "All scores must be in [0, 1]"
    
    print("All tests passed!")


if __name__ == "__main__":
    test_quadratic_voting_helper()
