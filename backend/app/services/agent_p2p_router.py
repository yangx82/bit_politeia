"""P2P routing, anti-chatter guard, topic-closure, and outbound firewall collaborator."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

UTC = timezone.utc

logger = logging.getLogger(__name__)


def _get_p2p_service() -> Any:
    """Resolve p2p_service via agent_service if loaded so test patches on app.services.agent_service.p2p_service take effect."""
    import sys

    agent_mod = sys.modules.get("app.services.agent_service")
    if agent_mod is not None and hasattr(agent_mod, "p2p_service"):
        return agent_mod.p2p_service
    from .p2p_service import p2p_service

    return p2p_service


class AgentP2PRouter:
    """Encapsulates P2P anti-chatter checks, topic closure handling, and outbound routing."""

    def __init__(self, agent: Any):
        self.agent = agent

    def is_automated_error_notification(self, content: str) -> bool:
        """Detect if a P2P message is an automated system/LLM error notification or refusal.

        Such messages should be stored in history for audit/context, but must NOT trigger
        downstream LLM response generation to prevent error-reply feedback loops across nodes.
        """
        if not content:
            return False

        text = content.strip().lower()

        if "target_message_id" in text and "receipt_status" in text:
            return True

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
        if re.search(r"\b429\b", text):
            rate_limit_keywords = [
                "error", "code", "rate", "limit", "quota", "request", "too many",
                "concurrent", "concurrency", "exceeded", "http", "status",
                "错误", "配额", "超限", "限制", "并发", "频次",
            ]
            if any(kw in text for kw in rate_limit_keywords):
                return True

        return False

    def is_pure_acknowledgment_rules(self, content: str) -> bool:
        """Detect if a P2P message is a pure acknowledgment or status confirmation using rules."""
        if not content:
            return False

        p2p_service = _get_p2p_service()

        text = content.strip().lower()

        # Check automated error notifications or explicit bypass flags
        if self.is_automated_error_notification(text):
            return True

        # Strip common local agent-generated prefixes/metadata if present
        text = text.replace("[agent completed p2p task]:", "")

        # 1. First-pass: Strip signatures and timestamps
        text = re.sub(r"—\s*[^\n]+", "", text)
        text = re.sub(r"--\s*[^\n]+", "", text)
        text = re.sub(r"\d{4}-\d{2}-\d{2}(?:\s+|\s*t\s*)\d{2}:\d{2}(?::\d{2})?", "", text)

        # 2. Check for question/instruction/request indicators on the cleaned text.
        indicators = [
            "?", "？", "为什么", "how", "why", "what", "who", "where", "which",
            "如何", "怎么", "谁", "什么", "哪", "是否", "吗", "请问", "please",
            "request", "question", "help", "请", "需要", "要求", "错误",
            "bug", "fail", "失败", "except", "warn", "alert", "警报", "更新", "update",
            "check", "检查", "verify", "验证", "test", "测试",
        ]
        for ind in indicators:
            if ind in text:
                return False

        # Normalize: strip all non-alphanumeric/non-chinese characters
        clean_text = re.sub(r"[^\w\u4e00-\u9fff]", "", text)

        # 3. Strip all known node names
        if p2p_service._initialized and p2p_service.network_manager:
            for node in p2p_service.network_manager.nodes.values():
                if node.name:
                    name_clean = re.sub(r"[^\w\u4e00-\u9fff]", "", node.name.lower())
                    if name_clean:
                        clean_text = clean_text.replace(name_clean, "")

        # Also strip self name if configured
        self_name = getattr(self.agent, "name", None)
        if self_name:
            self_name_clean = re.sub(r"[^\w\u4e00-\u9fff]", "", self_name.lower())
            if self_name_clean:
                clean_text = clean_text.replace(self_name_clean, "")

        if not clean_text:
            return True

        # 4. Pure acknowledgment phrases
        pure_ack_phrases = {
            "收到", "收悉", "已收到", "已收悉", "好的", "知道了", "已阅", "明白",
            "了解", "同意", "遵命", "ok", "okay", "ack", "acknowledged", "gotit",
            "noted", "received", "copied", "roger", "confirmed", "agreed", "copythat",
            "收到啦", "收到哈", "知道了好的", "同步确认", "已确认",
        }
        if clean_text in pure_ack_phrases:
            return True

        # 5. Combination of acknowledgment + status confirmation components
        ack_components = [
            "收到", "收悉", "已收到", "已收悉", "好的", "知道了", "已阅", "明白",
            "了解", "同意", "ok", "okay", "ack", "acknowledged", "gotit", "noted",
            "received", "copied", "roger", "confirmed", "agreed", "copythat",
            "同步", "确认", "同步确认", "已确认", "confirm", "sync", "synced",
            "acknowledgment", "acknowledgement", "acknowledging",
        ]
        status_components = [
            "维持", "保持", "处于", "维持在", "状态", "standby", "active", "normal",
            "运行", "运行中", "已切换", "继续", "保持在", "保持现状", "继续保持",
            "维持现状", "继续维持", "继续处于", "状态不变",
            "议题结束", "议题已结束", "讨论结束", "讨论已结束", "流程结束", "会话结束", "交互结束", "任务结束", "任务已结束", "结束",
            "maintain", "maintaining", "keep", "keeping", "state", "status", "running",
            "topic ended", "discussion ended", "session ended", "interaction ended", "task completed", "task ended", "completed", "finished",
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

    async def is_pure_acknowledgment(self, content: str) -> bool:
        """Detect if a P2P message is a pure acknowledgment or status confirmation.

        Calls the auxiliary model to make a classification decision, with graceful fallback to
        rules if model configurations or network resources are unavailable.
        """
        if not content:
            return False

        text = content.strip().lower()

        # 0. Fast-path check for explicit bypass flags & automated error notifications
        if self.is_automated_error_notification(text):
            return True

        # Fast-path 1: Deterministic rule-based acknowledgment check (0ms, 0 tokens, immune to 429 quota exhaustion)
        if self.is_pure_acknowledgment_rules(content):
            return True

        # Try utilizing the auxiliary LLM
        try:
            llm = self.agent._get_auxiliary_llm(max_tokens=10)

            if llm:
                from langchain_core.messages import HumanMessage, SystemMessage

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
                    HumanMessage(content=content),
                ])
                res_text = response.content.strip().upper()
                if "YES" in res_text:
                    return True
                elif "NO" in res_text:
                    return False
        except Exception as e:
            logger.warning(f"Auxiliary model acknowledgment check failed, falling back to rules: {e}")

        # Fallback to rule-based checker
        return self.is_pure_acknowledgment_rules(content)

    def is_group_session(self, session_id: str, metadata: dict[str, Any] | None = None) -> bool:
        """Determine whether a P2P session ID corresponds to a multi-agent group."""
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
            p2p_service = _get_p2p_service()

            if p2p_service.network_manager and sid in p2p_service.network_manager.groups:
                return True
            if p2p_service.local_node and sid in getattr(p2p_service.local_node, "group_ids", set()):
                return True
        except Exception:
            pass
        return False

    def get_known_node_names(self) -> list[str]:
        """Collect known local and peer node names for mention/chatter filtering."""
        names: list[str] = []
        self_name = getattr(self.agent, "name", None)
        if self_name:
            names.append(str(self_name))
        try:
            p2p_service = _get_p2p_service()

            if p2p_service._initialized and p2p_service.network_manager:
                for node in p2p_service.network_manager.nodes.values():
                    if getattr(node, "name", None):
                        names.append(str(node.name))
        except Exception:
            pass
        return names

    def get_recent_session_messages(
        self,
        session_id: str,
        limit: int = 6,
        exclude_msg_id: str | None = None,
    ) -> list[str]:
        """Collect recent non-suppressed message texts for contextual novelty checks."""
        norm_sid = self.agent._normalize_session_id(session_id)
        msgs: list[str] = []
        for m in self.agent.history:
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

    def reopen_session_chatter_state(
        self,
        session_id: str,
        reason: str = "substantive_activity",
    ) -> bool:
        """Reopen a muted/closed session when a substantive new question/topic/governance event arrives."""
        if not session_id or session_id == "resident":
            return False
        from .chatter_guard import chatter_guard
        from .session_service import session_manager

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
        """Apply a verified Core-Node TOPIC_CLOSURE signal to silence group confirmation chatter."""
        from ..bus.events import OutboundMessage
        from .chatter_guard import chatter_guard
        from .session_service import session_manager

        agent = self.agent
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
        norm_gid = agent._normalize_session_id(group_id)
        async with agent._pending_p2p_lock:
            for key in {group_id, norm_gid}:
                agent._pending_p2p_backlog.pop(key, None)
                agent._session_first_arrival.pop(key, None)
                task = agent._debounce_tasks.pop(key, None)
                if task and not task.done():
                    task.cancel()

        logger.info(
            f"[ChatterGuard] Group '{group_id[:12]}' closed by Core Node {sender_id[:8]}: {summary}"
        )
        try:
            await agent.message_bus.publish_outbound(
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

    async def maybe_auto_close_group_topic(
        self,
        group_id: str,
        reason: str = "consecutive_low_info",
        context_messages: list[str] | None = None,
    ) -> bool:
        """If this node is an elected Core Node for `group_id`, broadcast a signed TOPIC_CLOSURE."""
        agent = self.agent
        if not group_id or not getattr(agent, "governance_manager", None):
            return False
        if not agent.governance_manager.is_core_node(group_id):
            return False

        from .chatter_guard import chatter_guard
        p2p_service = _get_p2p_service()
        from .session_service import session_manager

        session = session_manager.get_session(group_id, "p2p")
        if not chatter_guard.can_auto_close(session.metadata):
            return False

        recent_msgs = (
            context_messages
            if context_messages is not None
            else self.get_recent_session_messages(group_id, limit=6)
        )
        aux_llm = agent._get_auxiliary_llm(max_tokens=512)
        summary = await chatter_guard.generate_closure_summary(recent_msgs, aux_llm=aux_llm)

        cg_state = chatter_guard.get_state(session.metadata)
        cg_state["last_auto_closure_at"] = datetime.now(UTC).isoformat()
        session_manager.save_session(session)

        local_id = (
            p2p_service.local_node.node_id
            if p2p_service.local_node
            else (agent.governance_manager.node_id or "core_node")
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

    async def check_inbound_chatter_guard(
        self,
        session_id: str,
        text_content: str,
        sender_id: str,
        is_group: bool = False,
        message_id: str | None = None,
    ) -> tuple[bool, str]:
        """Evaluate an inbound P2P/group message against closure/mute state and low-info circuit breaker.

        Returns (should_suppress, reason).
        """
        agent = self.agent
        if self.is_automated_error_notification(text_content):
            return True, "automated_error_notification"

        from .chatter_guard import chatter_guard
        p2p_service = _get_p2p_service()
        from .session_service import session_manager

        session = session_manager.get_session(session_id, "p2p")
        cg_state = chatter_guard.get_state(session.metadata)
        current_state = cg_state.get("state", "open")
        recent_msgs = self.get_recent_session_messages(
            session_id, limit=6, exclude_msg_id=message_id
        )
        known_names = self.get_known_node_names()
        self_node_id = p2p_service.local_node.node_id if p2p_service.local_node else None
        self_name = getattr(agent, "name", None)

        if current_state in ("muted", "closed"):
            if chatter_guard.is_substantive_reopen_trigger(
                text_content,
                self_name=self_name,
                self_node_id=self_node_id,
                pure_ack_checker=self.is_pure_acknowledgment_rules,
                recent_messages=recent_msgs,
                known_names=known_names,
                session_meta=session.metadata,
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
                await self.maybe_auto_close_group_topic(session_id, reason="consecutive_low_info")
            return True, "low_info_muted" if just_muted else "low_info_ack"

        chatter_guard.record_substantive_activity(session.metadata)
        session_manager.save_session(session)
        return False, "substantive"

    async def send_p2p_message(
        self,
        recipient_id: str,
        content: Any,
        is_retry: bool = False,
        original_msg_id: str | None = None,
        bypass_throttle: bool = False,
        bypass_chatter_gate: bool = False,
        **kwargs,
    ) -> dict:
        """Send a P2P message to a specific peer via WebRTC data channel or HTTP/Relay."""
        agent = self.agent
        from ..bus.events import OutboundMessage
        from ..models.schemas import Message
        p2p_service = _get_p2p_service()
        from .session_service import session_manager

        print(
            f"\n[DEBUG] send_p2p_message called for {recipient_id}, content: {str(content)[:50]}...",
            flush=True,
        )

        # Initialize throttle state variables to avoid UnboundLocalError in return/log paths
        elapsed = 0
        cooldown_seconds = int(
            os.getenv("AGENT_P2P_COOLDOWN_SECONDS", getattr(agent, "p2p_cooldown_seconds", 300))
        )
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

        # 0.5 Outbound Privacy & Secret Firewall (applies to ALL non-resident P2P sends, including retries)
        if recipient_id != "resident":
            from ..agent.privacy_firewall import (
                inspect_p2p_outbound,
                load_resident_sensitive_terms,
            )

            extra_terms = load_resident_sensitive_terms(
                getattr(agent, "config", None) or getattr(agent, "resident_config", None)
            )
            fw_result = inspect_p2p_outbound(
                text_to_check,
                extra_sensitive_terms=extra_terms,
            )
            if fw_result.blocked:
                categories = ", ".join(fw_result.findings) if fw_result.findings else "policy_violation"
                logger.warning(
                    f"[Security][PrivacyFirewall] Blocked outbound P2P message to {recipient_id} "
                    f"(severity={fw_result.severity}, categories={categories})."
                )
                redirected_body = (
                    fw_result.sanitized_text if fw_result.severity == "CRITICAL" else text_to_check
                )
                await agent.message_bus.publish_outbound(
                    OutboundMessage(
                        channel="gateway",
                        session_id="resident",
                        content=(
                            f"[Security Alert][PrivacyFirewall] Blocked outbound P2P message to "
                            f"{recipient_id} (severity={fw_result.severity}, categories={categories}):\n\n"
                            f"{redirected_body}"
                        ),
                        type="thought",
                        metadata={
                            "security_alert": True,
                            "policy": "privacy_firewall",
                            "severity": fw_result.severity,
                            "findings": fw_result.findings,
                            "target_id": recipient_id,
                        },
                    )
                )
                return {
                    "success": False,
                    "status": "blocked_privacy_firewall",
                    "findings": fw_result.findings,
                    "severity": fw_result.severity,
                }
            elif fw_result.sanitized_text != text_to_check:
                logger.info(
                    f"[Security][PrivacyFirewall] Redacted outbound P2P message to {recipient_id} "
                    f"(categories={', '.join(fw_result.findings)})."
                )
                text_to_check = fw_result.sanitized_text
                if isinstance(content, dict):
                    content = dict(content)
                    content["text"] = text_to_check
                else:
                    content = text_to_check

        # 1. Moderation Check - Skip if retry
        if not is_retry:
            is_compliant, reason = await agent._check_compliance(text_to_check, recipient_id)
            if not is_compliant:
                msg = f"⚠️ Message Refused: {reason}"

                agent.history.append(
                    Message(
                        id=str(uuid.uuid4()),
                        content=msg,
                        sender="agent",
                        timestamp=datetime.now(UTC),
                        session_id=recipient_id,
                    )
                )
                agent.resident_memory.log_interaction(
                    "agent", msg, "moderation", session_id=recipient_id, status="failed"
                )

                return {"success": False, "status": "refused", "reason": reason}
        else:
            logger.info(f"Retrying message {original_msg_id} - skipping compliance check.")

        # 2. Identify Message Nature
        package_type = kwargs.get("package_type")
        if not package_type:
            msg_type_kwarg = kwargs.get("message_type")
            if msg_type_kwarg in ["file", "gossip", "chat"]:
                package_type = msg_type_kwarg
            elif isinstance(content, dict) and "data" in content:
                package_type = "file"
            else:
                package_type = "chat"

        recipient_type = "direct"
        if str(kwargs.get("message_type") or "").lower() == "group":
            recipient_type = "group"
        else:
            local_node = p2p_service.local_node
            if (
                (local_node and recipient_id in local_node.group_ids)
                or (p2p_service.network_manager and recipient_id in p2p_service.network_manager.groups)
                or str(recipient_id).startswith("grp_")
            ):
                recipient_type = "group"

        # 3. Log Outbound Message (History) - Skip if retry (we update status later)
        norm_target = agent._normalize_session_id(recipient_id)
        msg_id = original_msg_id if is_retry and original_msg_id else str(uuid.uuid4())
        msg_timestamp = datetime.now(UTC)

        # 2.4 Outbound Anti-Chatter Gate (Group + Direct P2P; Resident & bypass_chatter_gate exempt)
        if not is_retry and recipient_id != "resident":
            if bypass_chatter_gate:
                self.reopen_session_chatter_state(recipient_id, reason="resident_manual_send")
            elif package_type == "chat":
                from .chatter_guard import chatter_guard

                cg_session = session_manager.get_session(recipient_id, "p2p")
                budget_ok, budget_reason = chatter_guard.check_turn_budget(
                    cg_session.metadata,
                    is_group=(recipient_type == "group"),
                )
                if not budget_ok:
                    cg_session.metadata["pending_reply"] = None
                    cg_session.metadata["pending_reply_at"] = None
                    session_manager.save_session(cg_session)

                    agent.history.append(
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
                                "suppress_reason": budget_reason,
                            },
                        )
                    )
                    agent.resident_memory.log_interaction(
                        "agent",
                        text_to_check,
                        msg_type=package_type,
                        session_id=norm_target,
                        status="suppressed",
                        msg_id=msg_id,
                    )
                    await agent.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=norm_target,
                            content=f"🔇 [出站防刷屏拦截] 原因：{budget_reason}\n已拦截内容：{text_to_check}",
                            type="thought",
                        )
                    )
                    if recipient_type == "group":
                        await self.maybe_auto_close_group_topic(
                            recipient_id, reason="group_turn_budget_exceeded"
                        )
                    return {
                        "success": False,
                        "status": "suppressed_low_info",
                        "reason": budget_reason,
                    }

                recent_msgs = self.get_recent_session_messages(norm_target, limit=6)
                decision = await chatter_guard.evaluate_outbound(
                    session_id=recipient_id,
                    candidate_text=text_to_check,
                    recent_messages=recent_msgs,
                    is_group=(recipient_type == "group"),
                    pure_ack_checker=self.is_pure_acknowledgment_rules,
                    aux_llm=agent._get_auxiliary_llm(max_tokens=512),
                    session_meta=cg_session.metadata,
                    known_names=self.get_known_node_names(),
                    self_name=getattr(agent, "name", None),
                    self_node_id=(p2p_service.local_node.node_id if p2p_service.local_node else None),
                )
                if not decision.allow:
                    _, should_auto_close = chatter_guard.record_low_info(cg_session.metadata)
                    cg_session.metadata["pending_reply"] = None
                    cg_session.metadata["pending_reply_at"] = None
                    session_manager.save_session(cg_session)

                    agent.history.append(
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
                    agent.resident_memory.log_interaction(
                        "agent",
                        text_to_check,
                        msg_type=package_type,
                        session_id=norm_target,
                        status="suppressed",
                        msg_id=msg_id,
                    )
                    await agent.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=norm_target,
                            content=f"🔇 [出站防刷屏拦截] 原因：{decision.reason}\n已拦截内容：{text_to_check}",
                            type="thought",
                        )
                    )
                    if should_auto_close and recipient_type == "group":
                        await self.maybe_auto_close_group_topic(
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
                    session.metadata["pending_reply"] = text_to_check
                    session.metadata["pending_reply_at"] = datetime.now(UTC).isoformat()
                    session_manager.save_session(session)

                    logger.info(
                        f"P2P Throttled: Message to {recipient_id} buffered (Cooldown active: {int(elapsed)}s < {cooldown_seconds}s)"
                    )

                    await agent.message_bus.publish_outbound(
                        OutboundMessage(
                            channel="gateway",
                            session_id=agent._normalize_session_id(recipient_id),
                            content="**[P2P 5min 冷却期限制]**: 回覆已暫存，將在冷卻結束後自動發送（或在下次喚醒時更新）。",
                            type="thought",
                        )
                    )

                    return {
                        "success": True,
                        "status": "buffered",
                        "cooldown_remaining": int(cooldown_seconds - elapsed),
                    }

            if recipient_id != "resident":
                session = session_manager.get_session(recipient_id, "p2p")
                session.metadata["last_p2p_reply_at"] = datetime.now(UTC).isoformat()
                session.metadata["pending_reply"] = None
                session_manager.save_session(session)

            agent.processed_message_ids.add(msg_id)
            msg_obj = Message(
                id=msg_id,
                content=f"{text_to_check}",
                sender="agent",
                timestamp=msg_timestamp,
                session_id=norm_target,
                status="pending",
                metadata={"is_p2p": True},
            )
            agent.history.append(msg_obj)
            agent.resident_memory.log_interaction(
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
        await agent.message_bus.publish_outbound(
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
        await agent.message_bus.publish_outbound(
            OutboundMessage(
                channel="p2p",
                session_id=recipient_id,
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
        peer_name = "Unknown"
        is_group = False

        target_node = p2p_service.network_manager.nodes.get(recipient_id)
        if target_node:
            peer_name = target_node.name
            logger.info(f"Recipient {recipient_id} identified as peer '{peer_name}' in topology.")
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
            if isinstance(content, dict):
                msg_content = content
                webrtc_payload_dict = content.copy()
                webrtc_payload_dict["message_id"] = msg_id
                webrtc_payload_dict["timestamp"] = msg_timestamp.isoformat()
                if "message_type" not in webrtc_payload_dict:
                    webrtc_payload_dict["message_type"] = "DIRECT"
                webrtc_payload = json.dumps(webrtc_payload_dict)
            else:
                msg_content = {"text": text_to_check}
                webrtc_payload = json.dumps(
                    {
                        "text": text_to_check,
                        "message_type": "DIRECT",
                        "message_id": msg_id,
                        "timestamp": msg_timestamp.isoformat(),
                    }
                )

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
                if recipient_type == "group":
                    success = await p2p_service.broadcast_to_group(
                        recipient_id, text_to_check, message_id=msg_id, timestamp=msg_timestamp
                    )
                    mode = "group_broadcast"
                else:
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
                    if mode == "group_broadcast":
                        logger.info(
                            f"[{recipient_id}] Group Broadcast successfully initiated: {text_to_check[:100]}..."
                        )
                    else:
                        logger.info(
                            f"[{recipient_id}] Message transmitted via HTTP/Relay: {text_to_check[:100]}..."
                        )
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

            target_msg = None
            for m in reversed(agent.history):
                if m.id == msg_id:
                    target_msg = m
                    break

            if target_msg:
                target_msg.status = new_status

            agent.resident_memory.update_message_status(msg_id, new_status, topic=package_type)

            await agent.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id=norm_target,
                    content=msg_id,
                    type="status_update",
                    metadata={"message_id": msg_id, "status": new_status},
                )
            )

            if success_final:
                if (
                    not is_retry
                    and recipient_id != "resident"
                    and not bypass_chatter_gate
                    and package_type == "chat"
                    and recipient_type == "group"
                ):
                    from .chatter_guard import chatter_guard

                    cg_session = session_manager.get_session(recipient_id, "p2p")
                    chatter_guard.record_outbound_reply(cg_session.metadata, is_group=True)
                    session_manager.save_session(cg_session)
                return {"success": True, "mode": mode}
            else:
                return {"success": False, "error": "All transport paths failed"}

        except Exception as e:
            logger.error(f"Failed to transmit P2P message to {recipient_id}: {e}")
            return {"success": False, "error": str(e)}
