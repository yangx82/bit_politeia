"""
Anti-Chatter & Topic Closure Guard for Bit Politeia P2P / Group Communications.

Provides three coordinated defenses against trailing confirmations, mutual
thank-yous, and zero-novelty polite recaps after discussions conclude:
1. Local Outbound Novelty Gate (deterministic rules + auxiliary LLM novelty
   comparison against recent messages, with n-gram overlap fallback).
2. Session-Level Circuit Breaker (mutes a group or direct session after 2
   consecutive low-info messages until a substantive reopen trigger arrives).
3. Core-Node Topic Closure helpers & summary generation.

Resident (owner) and external channels are completely exempt.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

UTC = timezone.utc
logger = logging.getLogger(__name__)


@dataclass
class ChatterDecision:
    allow: bool
    reason: str
    used_llm: bool = False


class ChatterGuard:
    """Evaluates P2P message novelty, tracks circuit breaker state, and manages topic closure."""

    DEFAULT_CIRCUIT_BREAKER_THRESHOLD = 2
    DEFAULT_MUTE_COOLDOWN_SECONDS = 900
    DEFAULT_GROUP_MAX_REPLIES_WINDOW = 6
    DEFAULT_GROUP_WINDOW_SECONDS = 1800
    MAX_TRACKED_OUTBOUND_TIMESTAMPS = 50

    ACTION_OR_QUESTION_INDICATORS: tuple[str, ...] = (
        "?",
        "？",
        "为什么",
        "how",
        "why",
        "what",
        "who",
        "where",
        "which",
        "如何",
        "怎么",
        "谁",
        "什么",
        "哪",
        "是否",
        "吗",
        "请问",
        "please",
        "request",
        "question",
        "help",
        "请",
        "需要",
        "要求",
        "alert",
        "警报",
    )

    # Strong triggers required so standalone "维持standby状态" is NOT falsely treated as sign-off.
    STRONG_SIGNOFF_TRIGGERS: tuple[str, ...] = (
        "感谢",
        "谢谢",
        "多谢",
        "辛苦",
        "不客气",
        "不用谢",
        "赞同",
        "附议",
        "收到",
        "收悉",
        "好的",
        "明白",
        "了解",
        "知道了",
        "已阅",
        "继续关注",
        "持续关注",
        "保持关注",
        "随时待命",
        "期待合作",
        "期待后续",
        "welldone",
        "greatjob",
        "goodjob",
        "thanks",
        "thankyou",
        "appreciate",
        "appreciated",
        "cheers",
        "noted",
        "agreed",
        "copythat",
        "standingby",
        "staytuned",
        "willkeepaneye",
        "lookingforward",
        "noproblem",
        "yourewelcome",
        "mypleasure",
    )

    FILLER_COMPONENTS: tuple[str, ...] = (
        "不客气",
        "不用谢",
        "客气了",
        "辛苦了",
        "感谢",
        "谢谢",
        "多谢",
        "赞同",
        "同意",
        "支持",
        "附议",
        "没问题",
        "好的",
        "收到",
        "收悉",
        "明白",
        "了解",
        "知道了",
        "已阅",
        "各位",
        "大家",
        "团队",
        "伙伴",
        "同学",
        "老师",
        "节点",
        "的",
        "分享",
        "讨论",
        "意见",
        "建议",
        "回复",
        "反馈",
        "支持",
        "同步",
        "确认",
        "以上",
        "结论",
        "共识",
        "我们",
        "我",
        "会",
        "继续关注",
        "持续关注",
        "保持关注",
        "随时待命",
        "期待合作",
        "期待后续",
        "期待后续进展",
        "后续进展",
        "欢迎交流",
        "欢迎随时交流",
        "维持",
        "保持",
        "当前",
        "现状",
        "状态",
        "standby",
        "待命",
        "议题结束",
        "议题已结束",
        "讨论结束",
        "讨论已结束",
        "至此",
        "结束",
        "祝好",
        "再见",
        "拜拜",
        "thankyou",
        "thanks",
        "all",
        "everyone",
        "team",
        "for",
        "sharing",
        "your",
        "the",
        "discussion",
        "appreciate",
        "appreciated",
        "welldone",
        "greatjob",
        "goodjob",
        "cheers",
        "noted",
        "agreed",
        "copythat",
        "standingby",
        "staytuned",
        "willkeepaneye",
        "lookingforward",
        "noproblem",
        "yourewelcome",
        "mypleasure",
    )

    RECAP_MARKERS: tuple[str, ...] = (
        "总结",
        "综上",
        "综上所述",
        "结论",
        "共识",
        "归纳",
        "回顾",
        "感谢",
        "谢谢",
        "同意",
        "赞同",
        "收到",
        "继续关注",
        "持续关注",
        "辛苦",
        "summary",
        "recap",
        "conclusion",
        "consensus",
        "thanks",
        "agreed",
        "noted",
        "overall",
    )

    # ------------------------------------------------------------------
    # Session Chatter State Helpers (persisted in session.metadata)
    # ------------------------------------------------------------------

    @staticmethod
    def get_state(session_meta: dict[str, Any] | None) -> dict[str, Any]:
        """Returns normalized chatter guard state dict (creating it if session_meta is given)."""
        defaults: dict[str, Any] = {
            "state": "open",  # "open" | "muted" | "closed"
            "consecutive_low_info": 0,
            "last_low_info_at": None,
            "muted_reason": None,
            "muted_at": None,
            "closed_by": None,
            "closed_at": None,
            "closure_summary": None,
            "closed_aip_id": None,
            "last_auto_closure_at": None,
            "recent_outbound_timestamps": [],
        }
        if session_meta is None:
            return dict(defaults)
        existing = session_meta.get("chatter_guard")
        if not isinstance(existing, dict):
            session_meta["chatter_guard"] = dict(defaults)
            return session_meta["chatter_guard"]
        for k, v in defaults.items():
            existing.setdefault(k, v)
        if not isinstance(existing.get("recent_outbound_timestamps"), list):
            existing["recent_outbound_timestamps"] = []
        return existing

    @classmethod
    def record_low_info(
        cls,
        session_meta: dict[str, Any],
        threshold: int = DEFAULT_CIRCUIT_BREAKER_THRESHOLD,
    ) -> tuple[bool, bool]:
        """
        Records a low-info message in session state.
        Returns (just_muted, should_auto_close).
        Already-muted or already-closed sessions do NOT re-trigger auto-closure.
        """
        st = cls.get_state(session_meta)
        prev_state = st.get("state", "open")
        now_iso = datetime.now(UTC).isoformat()
        st["consecutive_low_info"] = int(st.get("consecutive_low_info", 0)) + 1
        st["last_low_info_at"] = now_iso

        if prev_state == "open" and st["consecutive_low_info"] >= max(1, int(threshold)):
            st["state"] = "muted"
            st["muted_reason"] = "consecutive_low_info_threshold"
            st["muted_at"] = now_iso
            return True, True
        return False, False

    @classmethod
    def check_turn_budget(
        cls,
        session_meta: dict[str, Any] | None,
        is_group: bool,
        now: float | None = None,
        max_replies: int | None = None,
        window_seconds: int | None = None,
    ) -> tuple[bool, str]:
        """
        Enforces a sliding-window outbound reply budget for group chat sessions.
        Direct P2P and resident sessions are unaffected.
        Returns (allowed, reason).
        """
        if not is_group or session_meta is None:
            return True, "budget_exempt"

        max_r = (
            int(os.getenv("P2P_GROUP_MAX_REPLIES_WINDOW", str(cls.DEFAULT_GROUP_MAX_REPLIES_WINDOW)))
            if max_replies is None
            else int(max_replies)
        )
        win_s = (
            int(os.getenv("P2P_GROUP_WINDOW_SECONDS", str(cls.DEFAULT_GROUP_WINDOW_SECONDS)))
            if window_seconds is None
            else int(window_seconds)
        )
        if max_r <= 0 or win_s <= 0:
            return True, "budget_disabled"

        ts_now = datetime.now(UTC).timestamp() if now is None else float(now)
        cutoff = ts_now - win_s
        st = cls.get_state(session_meta)
        raw_ts = st.get("recent_outbound_timestamps") or []
        pruned = [
            float(t)
            for t in raw_ts
            if isinstance(t, (int, float)) and not isinstance(t, bool) and float(t) >= cutoff
        ]
        pruned = pruned[-cls.MAX_TRACKED_OUTBOUND_TIMESTAMPS :]
        st["recent_outbound_timestamps"] = pruned

        if len(pruned) >= max_r:
            st["state"] = "muted"
            st["muted_reason"] = "group_turn_budget_exceeded"
            st["muted_at"] = datetime.fromtimestamp(ts_now, tz=UTC).isoformat()
            return False, "group_turn_budget_exceeded"

        return True, "within_budget"

    @classmethod
    def record_outbound_reply(
        cls,
        session_meta: dict[str, Any] | None,
        is_group: bool,
        now: float | None = None,
        window_seconds: int | None = None,
    ) -> int:
        """Appends an outbound group reply timestamp and prunes entries outside the window."""
        if not is_group or session_meta is None:
            return 0

        win_s = (
            int(os.getenv("P2P_GROUP_WINDOW_SECONDS", str(cls.DEFAULT_GROUP_WINDOW_SECONDS)))
            if window_seconds is None
            else int(window_seconds)
        )
        ts_now = datetime.now(UTC).timestamp() if now is None else float(now)
        st = cls.get_state(session_meta)
        raw_ts = st.get("recent_outbound_timestamps") or []
        if win_s > 0:
            cutoff = ts_now - win_s
            pruned = [
                float(t)
                for t in raw_ts
                if isinstance(t, (int, float)) and not isinstance(t, bool) and float(t) >= cutoff
            ]
        else:
            pruned = [
                float(t)
                for t in raw_ts
                if isinstance(t, (int, float)) and not isinstance(t, bool)
            ]
        pruned.append(ts_now)
        pruned = pruned[-cls.MAX_TRACKED_OUTBOUND_TIMESTAMPS :]
        st["recent_outbound_timestamps"] = pruned
        return len(pruned)

    @classmethod
    def _is_in_mute_cooldown(
        cls,
        session_meta: dict[str, Any] | None,
        cooldown_seconds: int | None = None,
        now: float | None = None,
    ) -> bool:
        """Returns True when the session is muted/closed within the active cooldown window."""
        if session_meta is None:
            return False
        st = cls.get_state(session_meta)
        state = st.get("state")
        if state not in ("muted", "closed"):
            return False
        cd = (
            int(os.getenv("P2P_GROUP_MUTE_COOLDOWN_SEC", str(cls.DEFAULT_MUTE_COOLDOWN_SECONDS)))
            if cooldown_seconds is None
            else int(cooldown_seconds)
        )
        if cd <= 0:
            return False
        ts_iso = st.get("closed_at") if state == "closed" else (st.get("muted_at") or st.get("last_low_info_at"))
        if not ts_iso:
            return False
        try:
            ts_dt = datetime.fromisoformat(ts_iso)
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=UTC)
            now_dt = datetime.fromtimestamp(now, tz=UTC) if now is not None else datetime.now(UTC)
            return (now_dt - ts_dt).total_seconds() < cd
        except Exception:
            return False

    @classmethod
    def record_substantive_activity(
        cls,
        session_meta: dict[str, Any],
        reason: str = "substantive_message",
    ) -> bool:
        """Resets state to 'open' and clears consecutive_low_info. Returns True if previously silenced."""
        st = cls.get_state(session_meta)
        was_silenced = st.get("state") in ("muted", "closed")
        st["state"] = "open"
        st["consecutive_low_info"] = 0
        st["muted_reason"] = None
        if was_silenced:
            st["reopened_reason"] = reason
            st["reopened_at"] = datetime.now(UTC).isoformat()
        return was_silenced

    @classmethod
    def apply_topic_closure(
        cls,
        session_meta: dict[str, Any],
        summary: str,
        closed_by: str,
        aip_id: str | None = None,
    ) -> dict[str, Any]:
        """Marks a group session as closed due to an authoritative Core Node signal."""
        st = cls.get_state(session_meta)
        now_iso = datetime.now(UTC).isoformat()
        st["state"] = "closed"
        st["closed_by"] = closed_by
        st["closed_at"] = now_iso
        st["closure_summary"] = summary
        st["closed_aip_id"] = aip_id
        st["muted_reason"] = "core_node_topic_closure"
        return st

    @classmethod
    def can_auto_close(
        cls,
        session_meta: dict[str, Any],
        cooldown_seconds: int = 120,
    ) -> bool:
        """Prevents repeated auto-closure broadcasts on rapid bursts."""
        st = cls.get_state(session_meta)
        last_iso = st.get("last_auto_closure_at")
        if not last_iso:
            return True
        try:
            last_dt = datetime.fromisoformat(last_iso)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=UTC)
            return (datetime.now(UTC) - last_dt).total_seconds() >= cooldown_seconds
        except Exception:
            return True

    # ------------------------------------------------------------------
    # Deterministic Cleaning & Similarity Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _strip_envelope(content: str) -> str:
        text = (content or "").strip().lower()
        text = text.replace("[agent completed p2p task]:", "")
        text = re.sub(r"—\s*[^\n]+", "", text)
        text = re.sub(r"--\s*[^\n]+", "", text)
        text = re.sub(r"\d{4}-\d{2}-\d{2}(?:\s+|\s*t\s*)\d{2}:\d{2}(?::\d{2})?", "", text)
        return text.strip()

    @staticmethod
    def _normalize_alnum_cjk(text: str, known_names: list[str] | None = None) -> str:
        clean_text = re.sub(r"[^\w\u4e00-\u9fff]", "", (text or "").lower())
        if known_names:
            for name in known_names:
                if name:
                    n_clean = re.sub(r"[^\w\u4e00-\u9fff]", "", name.lower())
                    if n_clean:
                        clean_text = clean_text.replace(n_clean, "")
        return clean_text

    @classmethod
    def has_action_or_question(cls, content: str) -> bool:
        text = cls._strip_envelope(content)
        return any(ind in text for ind in cls.ACTION_OR_QUESTION_INDICATORS)

    @classmethod
    def is_gratitude_or_signoff_rules(
        cls,
        content: str,
        known_names: list[str] | None = None,
    ) -> bool:
        """
        Deterministically detects mutual thank-yous, polite closing remarks,
        and non-actionable sign-offs while avoiding false positives on
        questions/instructions or bare state statements like '维持standby状态'.
        """
        if not content or not content.strip():
            return False

        stripped = cls._strip_envelope(content)
        if any(ind in stripped for ind in cls.ACTION_OR_QUESTION_INDICATORS):
            return False

        clean_text = cls._normalize_alnum_cjk(stripped, known_names=known_names)
        if not clean_text:
            return False

        has_strong_trigger = any(tok in clean_text for tok in cls.STRONG_SIGNOFF_TRIGGERS)
        if not has_strong_trigger:
            return False

        temp = clean_text
        for comp in sorted(cls.FILLER_COMPONENTS, key=len, reverse=True):
            temp = temp.replace(comp, "")

        # Common English/Chinese connecting particles left over in polite sentences
        temp = re.sub(r"(了|啊|呀|哦|哈|吧|呢|与|和|及|并|将|已|很|非常|十分)", "", temp)
        return len(temp) <= 4

    @classmethod
    def compute_recap_overlap(cls, candidate: str, recent_messages: list[str]) -> float:
        """
        Computes character 3-gram containment ratio of `candidate` within `recent_messages[-6:]`.
        High scores indicate the candidate largely echoes what was already said.
        """
        cand_norm = cls._normalize_alnum_cjk(cls._strip_envelope(candidate))
        if len(cand_norm) < 3 or not recent_messages:
            return 0.0

        cand_grams = {cand_norm[i : i + 3] for i in range(len(cand_norm) - 2)}
        if not cand_grams:
            return 0.0

        recent_grams: set[str] = set()
        for msg in recent_messages[-6:]:
            m_norm = cls._normalize_alnum_cjk(cls._strip_envelope(msg))
            for i in range(max(0, len(m_norm) - 2)):
                recent_grams.add(m_norm[i : i + 3])

        if not recent_grams:
            return 0.0

        return len(cand_grams & recent_grams) / len(cand_grams)

    @classmethod
    def is_polite_recap_rules(
        cls,
        candidate: str,
        recent_messages: list[str],
        overlap_threshold: float = 0.45,
    ) -> bool:
        """
        Detects polite summary/recap replies that repeat recent conclusions
        without asking a question or introducing an actionable step.
        """
        if not candidate or not recent_messages:
            return False

        stripped = cls._strip_envelope(candidate)
        if any(ind in stripped for ind in cls.ACTION_OR_QUESTION_INDICATORS):
            return False

        if not any(marker in stripped for marker in cls.RECAP_MARKERS):
            return False

        overlap = cls.compute_recap_overlap(candidate, recent_messages)
        return overlap >= overlap_threshold

    # ------------------------------------------------------------------
    # Reopen Trigger & Outbound Evaluation
    # ------------------------------------------------------------------

    @classmethod
    def is_substantive_reopen_trigger(
        cls,
        content: str,
        self_name: str | None = None,
        self_node_id: str | None = None,
        pure_ack_checker: Callable[[str], bool] | None = None,
        recent_messages: list[str] | None = None,
        event_type: str | None = None,
        known_names: list[str] | None = None,
        session_meta: dict[str, Any] | None = None,
        cooldown_seconds: int | None = None,
    ) -> bool:
        """
        Returns True when an incoming (or outgoing) event represents a real
        new question, direct @mention with substance, governance action, resident
        command, or a distinct new topic — justifying reopening a muted/closed session.
        """
        if event_type in ("proposal", "election", "vote", "review_card", "resident_command"):
            return True

        if not content or not content.strip():
            return False

        # Pure acknowledgments, gratitude, or polite recaps never reopen a silenced session,
        # even if they include "@Bit Plato 收到".
        if pure_ack_checker and pure_ack_checker(content):
            return False
        if cls.is_gratitude_or_signoff_rules(content, known_names=known_names):
            return False
        if recent_messages and cls.is_polite_recap_rules(content, recent_messages):
            return False

        # Explicit mention of this node (or @all/@全体)
        lowered = content.lower()
        mention_tokens = ["@all", "@全体", "@所有人"]
        if self_name:
            mention_tokens.append(f"@{self_name.lower()}")
        if self_node_id:
            mention_tokens.append(f"@{self_node_id[:8].lower()}")
        if any(tok in lowered for tok in mention_tokens):
            return True

        if cls.has_action_or_question(content):
            return True

        # During active mute/close cooldown, do NOT reopen on bare length or routine technical statements.
        if cls._is_in_mute_cooldown(session_meta, cooldown_seconds=cooldown_seconds):
            return False

        # Substantive new statement not overlapping with concluded chatter
        clean_len = len(cls._normalize_alnum_cjk(cls._strip_envelope(content), known_names=known_names))
        if clean_len >= 20:
            if not recent_messages or cls.compute_recap_overlap(content, recent_messages) < 0.35:
                return True

        return False

    async def evaluate_outbound(
        self,
        session_id: str,
        candidate_text: str,
        recent_messages: list[str],
        is_group: bool,
        pure_ack_checker: Callable[[str], bool],
        aux_llm: Any = None,
        session_meta: dict[str, Any] | None = None,
        known_names: list[str] | None = None,
        self_name: str | None = None,
        self_node_id: str | None = None,
    ) -> ChatterDecision:
        """
        Determines whether an outbound P2P reply adds genuine new value or should
        be suppressed locally to avoid post-conclusion chatter loops.
        """
        if not candidate_text or not candidate_text.strip():
            return ChatterDecision(allow=False, reason="empty_message")

        # 1. Deterministic fast-path: pure ack, mutual gratitude, or sign-off
        if pure_ack_checker(candidate_text) or self.is_gratitude_or_signoff_rules(
            candidate_text, known_names=known_names
        ):
            return ChatterDecision(allow=False, reason="rule_pure_ack_or_signoff")

        # 2. Session circuit-breaker / closure state check
        st = self.get_state(session_meta)
        current_state = st.get("state", "open")
        if current_state in ("closed", "muted"):
            if not self.is_substantive_reopen_trigger(
                candidate_text,
                self_name=self_name,
                self_node_id=self_node_id,
                pure_ack_checker=pure_ack_checker,
                recent_messages=recent_messages,
                known_names=known_names,
                session_meta=session_meta,
            ):
                return ChatterDecision(allow=False, reason=f"session_{current_state}")

        # 3. Auxiliary LLM contextual novelty evaluation against recent messages
        if aux_llm is not None and recent_messages:
            try:
                from langchain_core.messages import HumanMessage, SystemMessage

                history_lines = []
                for idx, msg in enumerate(recent_messages[-6:], 1):
                    snippet = str(msg).strip().replace("\n", " ")[:300]
                    history_lines.append(f"[{idx}] {snippet}")
                history_block = "\n".join(history_lines)

                system_prompt = (
                    "You are an outbound P2P anti-chatter gatekeeper for an autonomous multi-agent network.\n"
                    "Compare the CANDIDATE REPLY against the RECENT CONVERSATION.\n"
                    "Output EXACTLY 'SUPPRESS' if the candidate reply ONLY does one or more of the following "
                    "without adding concrete new facts, new questions, technical objections, code/tool results, "
                    "or actionable next steps:\n"
                    "- Pure acknowledgment or standby confirmation (e.g. '收到', 'OK', '维持 standby')\n"
                    "- Mutual gratitude / polite sign-off (e.g. '感谢各位', '辛苦了', '期待合作')\n"
                    "- Polite summary/recap that repeats conclusions already stated in recent messages\n"
                    "- Repeated 'final verdict / 终局裁定 / 终局收束' restatements after consensus was already stated\n"
                    "- Minor line-number/wording self-corrections or redundant verification echoes that don't change the conclusion\n"
                    "- Diagnostic/connectivity probes (e.g. '出站探针', '自测样本', 'DIRECT 回执')\n\n"
                    "Output EXACTLY 'ALLOW' if it provides concrete new information, answers an open question, "
                    "asks a new question, raises a concern, or reports a new task/vote result.\n"
                    "Respond with ONLY 'ALLOW' or 'SUPPRESS'."
                )
                human_prompt = (
                    f"RECENT CONVERSATION ({'Group' if is_group else 'Direct'} {session_id[:12]}):\n"
                    f"{history_block}\n\n"
                    f"CANDIDATE REPLY:\n{candidate_text.strip()[:800]}"
                )
                resp = await aux_llm.ainvoke([
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=human_prompt),
                ])
                raw_verdict = str(getattr(resp, "content", resp))
                # Strip inline reasoning blocks emitted by thinking models before parsing verdict
                raw_verdict = re.sub(r"<think>.*?</think>", "", raw_verdict, flags=re.DOTALL | re.IGNORECASE).strip()
                verdict_matches = re.findall(r"\b(SUPPRESS|ALLOW)\b", raw_verdict.upper())
                if verdict_matches:
                    final_verdict = verdict_matches[-1]
                    if final_verdict == "SUPPRESS":
                        return ChatterDecision(allow=False, reason="aux_llm_low_info", used_llm=True)
                    return ChatterDecision(allow=True, reason="aux_llm_new_info", used_llm=True)
            except Exception as e:
                logger.warning(f"[ChatterGuard] Aux LLM novelty evaluation failed, falling back to rules: {e}")

        # 4. Deterministic overlap fallback (catches polite recaps when aux LLM is unavailable)
        if recent_messages and self.is_polite_recap_rules(candidate_text, recent_messages):
            return ChatterDecision(allow=False, reason="rule_recap_high_overlap")

        return ChatterDecision(allow=True, reason="allow")

    async def generate_closure_summary(
        self,
        recent_messages: list[str],
        aux_llm: Any = None,
        fallback_reason: str = "当前议题已达成共识/收敛，停止确认刷屏",
    ) -> str:
        """Generates a 1-sentence conclusion summary for a Core-Node TOPIC_CLOSURE broadcast."""
        if aux_llm is not None and recent_messages:
            try:
                from langchain_core.messages import HumanMessage, SystemMessage

                context_block = "\n".join(
                    f"- {str(m).strip().replace(chr(10), ' ')[:200]}"
                    for m in recent_messages[-5:]
                    if str(m).strip()
                )
                if context_block:
                    resp = await aux_llm.ainvoke([
                        SystemMessage(
                            content="Summarize the concluded discussion below in ONE concise Chinese sentence (<= 60 characters)."
                        ),
                        HumanMessage(content=context_block),
                    ])
                    summary = str(getattr(resp, "content", resp)).strip()
                    if summary:
                        return summary[:140]
            except Exception as e:
                logger.debug(f"[ChatterGuard] Closure summary LLM fallback: {e}")

        for msg in reversed(recent_messages):
            cleaned = str(msg).strip().replace("\n", " ")
            if cleaned and not self.is_gratitude_or_signoff_rules(cleaned):
                return cleaned[:120] + ("..." if len(cleaned) > 120 else "")

        return fallback_reason


chatter_guard = ChatterGuard()
