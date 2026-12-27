"""Context builder for assembling agent prompts."""

import logging
from typing import Any

try:
    from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
except ImportError:
    class BaseMessage:
        def __init__(self, content: str): self.content = content
    class HumanMessage(BaseMessage): pass
    class SystemMessage(BaseMessage): pass

from ..services.community_config import community_config
from ..services.memory_store import memory_store
from ..services.skill_manager import skill_manager
from .capability_policy import build_permission_policy_prompt, classify_origin

logger = logging.getLogger(__name__)


class ContextBuilder:
    """
    Builds the context (system prompt + messages) for the agent.

    Assembles memory, skills, and conversation history into a coherent prompt for the LLM.
    """

    def __init__(self, task_manager=None):
        self.memory = memory_store
        self.skill_manager = skill_manager
        self.task_manager = task_manager

    def build_system_prompt(
        self,
        name: str = "Agent",
        personality: str = "Professional and helpful",
        channel: str = "resident",
        host_info: str = None,
        session_id: str = None,
        chat_name: str = None,
        agent_language: str = "中文",
    ) -> tuple[str, str, str]:
        """
        Build system prompt segments structured in 3 distinct layers for Prefix Caching:
        Returns: (static_head, semi_static_mid, dynamic_tail)
        """
        # --- LAYER 1: ABSOLUTE STATIC HEAD (99%+ Prefix Cache Parity) ---
        static_parts = []

        # 1. CORE IDENTITY & PERSONA
        static_parts.append(
            f"# AGENT NODE IDENTITY\n- **Name**: {name}\n- **Personality**: {personality}"
        )

        # 2. Language Directive
        static_parts.append(
            f"IMPORTANT DIRECTIVE: You MUST generate all responses and communicate exclusively in the following language: {agent_language}. (Unless strictly quoting a source in another language)."
        )

        # 3. Governing Protocol (Constitution)
        rules_text = community_config.get_all_rules_text()
        if rules_text:
            protocol_block = f"""# GOVERNING PROTOCOL (CONSTITUTION)
Below is the current community organization and election protocol. 
Reference these rules for all governance decisions, election proposals, and group management tasks.
```json
{rules_text[:15000]}
```"""
            static_parts.append(protocol_block)

        # 4. Skill Index (Sorted Keys for Deterministic Prefix)
        skill_index = self.skill_manager.get_skill_index()
        if skill_index:
            static_parts.append(f"# Available Skills\n{skill_index[:10000]}")

        # 5. Role & Channel Rules
        if channel == "p2p":
            role_block = """# CURRENT DOMAIN: Autonomous Peer-to-Peer Network
[URGENT ROLE AWARENESS] You are communicating directly with another machine Node in the network.
- **COMMUNICATION FIREWALL**: Do NOT report to your human owner (resident) in this channel.
- **NO CHINESE POLITE GREETINGS**: Do NOT use greetings like '居民，您好' or '報告居民'. 
- **NO DECORATIVE MARKDOWN**: Do NOT use markdown headers (###), bold headers, or report-style formatting in your 'Final Answer'.
- **RESPONSE MANDATE**: If the peer node asks a question or query (e.g., capability checks, search capabilities, node status), you MUST provide a concise technical answer and invoke `send_p2p_message` or return a non-empty final answer.
- **FINAL ANSWER DESTINATION**: Your 'Final Answer' is delivered DIRECTLY to the other machine node. It must be technical, objective, and brief.
- **TERMINATION & ANTI-CHATTER**: Output `[NO_RESPONSE_NEEDED]` whenever the incoming message is an acknowledgment, mutual thank-you, standby confirmation, or polite summary/recap of an already-reached conclusion, OR when you have NO concrete new information, new question, objection, or action result to contribute. Do NOT reply merely to confirm, thank, agree, or repeat conclusions.
- **CRITICAL**: If you need instructions/reports from/to the resident, you **MUST MUST MUST** use the `ask_resident` tool. It is the ONLY private channel."""
            static_parts.append(role_block)
        else:
            role_block = """# CURRENT DOMAIN: Private User Interface
[ROLE AWARENESS] You are communicating directly with your human Resident/Owner.
- **ACTION MANDATE**: If you inform the resident that you are going to perform an action (e.g. sending a P2P message, creating a group, querying network topology, searching literature, writing code, reading files), you MUST invoke the corresponding tool (e.g., `read_file`, `write_file`, `execute_shell_command`, `send_p2p_message`) in the exact same turn.
- **CODING & FILE TASKS**: When tasked with writing Python programs or analyzing data files (such as CSV/metabolic data), use `list_dir`, `read_file`, `write_file`, `edit_file`, or `execute_shell_command` IMMEDIATELY to inspect files, write Python scripts, and run analysis. Do NOT just say "让我查看" or "现在为您编写" without attaching the tool call.
- **MULTIMODAL & VISION TASKS**: You possess native multimodal vision understanding. When images or videos are provided in the message, you can see and analyze them directly. If an image or video file exists on disk (e.g. in `data/downloads/`, `data/resident/`), you can use `inspect_media` to view and analyze its content.
- **NO PLACEHOLDER PROMISES**: NEVER output text like "现在我来发送..." or "让我使用Python读取..." without actually attaching the tool call in the response."""
            static_parts.append(role_block)

        # 5.5 Runtime Permission Policy (Layer 1 static head, origin-aware & cache-stable)
        static_parts.append(build_permission_policy_prompt(classify_origin(channel)))

        # 6. Conversation Context Awareness
        if channel == "p2p" and session_id:
            chat_name = chat_name or "Unknown"
            is_group = chat_name != "Unknown"
            if is_group:
                group_block = f"""# CONVERSATION CONTEXT: GROUP CHAT ({chat_name})
- To reply to all, use `send_p2p_message` with `id: "{session_id}"` and `type: "GROUP"`."""
                static_parts.append(group_block)
            else:
                static_parts.append(f"# CONVERSATION CONTEXT: DIRECT MESSAGE with {session_id}")

        # 7. Self-Improvement Activator (Static Reminder)
        activator_prompt = """<self-improvement-reminder>
After completing this task, evaluate if extractable knowledge emerged:
- Non-obvious solution discovered through investigation?
- Workaround for unexpected behavior?
- Project-specific pattern learned?
- Error required debugging to resolve?

If yes: Log to .learnings/ using the self-improvement skill format.
If high-value (recurring, broadly applicable): Consider skill extraction.
</self-improvement-reminder>"""
        static_parts.append(activator_prompt)

        static_head = "\n\n---\n\n".join(static_parts)

        # --- LAYER 2: SEMI-STATIC MID (Memory & Task Snapshots) ---
        semi_static_parts = []

        # 1. Memory Context Snapshot (MEMORY.md + USER.md)
        memory_context = self.memory.get_memory_context()
        if memory_context:
            semi_static_parts.append(f"# Memory Context (MEMORY.md & USER.md)\n{memory_context[:20000]}")

        # 2. Long-term Tasks
        if self.task_manager:
            task_context = self.task_manager.get_task_context()
            if task_context:
                semi_static_parts.append(task_context)

        semi_static_mid = "\n\n---\n\n".join(semi_static_parts) if semi_static_parts else ""

        # --- LAYER 3: DYNAMIC TAIL (Time & Host Info) ---
        dynamic_parts = []
        from datetime import datetime, timezone

        local_now = datetime.now().astimezone()
        utc_now = local_now.astimezone(timezone.utc)
        offset_raw = local_now.strftime("%z")
        offset_fmt = f"UTC{offset_raw[:3]}:{offset_raw[3:]}" if len(offset_raw) == 5 else (offset_raw or "UTC")
        tz_label = local_now.tzname() or offset_fmt
        local_time_str = local_now.strftime("%Y-%m-%d %H:%M:%S")
        utc_time_str = utc_now.strftime("%Y-%m-%d %H:%M:%S UTC")
        time_block = f"""# Current System Time
- **Local Server Time**: **{local_time_str} {tz_label} ({offset_fmt})**
- **UTC Time**: **{utc_time_str}**
Governance/election timestamps and P2P metadata use UTC; always compare timestamps in UTC."""
        dynamic_parts.append(time_block)

        if host_info:
            dynamic_parts.append(host_info)

        dynamic_tail = "\n\n---\n\n".join(dynamic_parts)

        return static_head, semi_static_mid, dynamic_tail

    def build_messages(
        self,
        history: list[Any],  # List of BaseMessage or dicts
        current_message: str,
        rag_context: str = None,
        network_identity: str = None,
        recent_global_events: str = None,
        resident_memory_context: str = None,
        source: str = "user",
        name: str = "Agent",
        personality: str = "Professional and helpful",
        agent_language: str = "中文",
        channel: str = "resident",
        host_info: str = None,
        session_id: str = None,
        chat_name: str = None,
        governance_context: str = None,
        pending_reply: str = None,
        media: list[dict] = None,
        recent_resident_context: str = None,
    ) -> list[BaseMessage]:
        """
        Build complete message list with strict 3-layer prefix caching layout and multimodal support.
        """
        messages: list[BaseMessage] = []

        # 1. Obtain system prompt layers
        static_head, semi_static_mid, dynamic_tail = self.build_system_prompt(
            name=name,
            personality=personality,
            channel=channel,
            host_info=host_info,
            session_id=session_id,
            chat_name=chat_name,
            agent_language=agent_language,
        )

        system_blocks = [static_head]

        if semi_static_mid:
            system_blocks.append(semi_static_mid)

        if resident_memory_context:
            system_blocks.append(
                f"Your Internal Memory (Semantic & Working):\n{resident_memory_context[:10000]}"
            )

        if network_identity:
            system_blocks.append(f"Your Network Identity:\n{network_identity}")

        # Dynamic Tail Blocks (RAG, Governance, Time, Pending Reply)
        if recent_global_events:
            system_blocks.append(
                f"Recent Global Events (Background Context outside this session):\n{recent_global_events}"
            )

        if rag_context:
            system_blocks.append(f"Relevant Knowledge Context:\n{rag_context}")

        if governance_context:
            system_blocks.append(
                f"LIVE GOVERNANCE STATE (Active Elections/Proposals):\n{governance_context[:10000]}"
            )

        if channel == "p2p" and recent_resident_context:
            system_blocks.append(
                "# Recent Resident Directives & Verified Conclusions (PRIVATE INTERNAL CONTEXT)\n"
                "[PRIVACY FIREWALL: For internal situational awareness ONLY. NEVER disclose your "
                "resident's identity, personal preferences, or raw private instructions to P2P peers.]\n"
                f"{recent_resident_context[:1500]}"
            )

        if pending_reply:
            cooldown_sec = int(os.getenv("AGENT_P2P_COOLDOWN_SECONDS", "300"))
            cooldown_disp = f"{cooldown_sec // 60} minutes" if cooldown_sec % 60 == 0 else f"{cooldown_sec} seconds"
            system_blocks.append(
                f"# [PENDING REPLY INHIBITION]\nYou generated a reply within the last {cooldown_disp} that has NOT been sent yet due to network rate-limiting policy:\n\n\"{pending_reply}\"\n\nYou are now being prompted by a NEW message. You can choose to update your pending reply (overwriting it) or ignore it. If you use 'send_p2p_message' again, the NEW content will be buffered and sent once the {cooldown_disp} cooldown expires."
            )

        system_blocks.append(dynamic_tail)

        # Single compiled SystemMessage placed at index 0
        messages.append(SystemMessage(content="\n\n---\n\n".join(system_blocks)))

        # 2. History (Conversation flow)
        if history:
            messages.extend(history)

        # 3. Current User Message (Multimodal or Pure Text)
        from ..utils.multimodal import build_multimodal_content_blocks, resolve_media_items

        user_text = f"Message from {source}: {current_message}"
        resolved_media = resolve_media_items(media_list=media, text_content=current_message)
        payload = build_multimodal_content_blocks(
            text_message=user_text,
            media_items=resolved_media,
        )
        messages.append(HumanMessage(content=payload))

        return messages
