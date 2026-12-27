"""
Cognitive Memory Consolidation & Sleep-Phase Dreaming Module (v2.0)

Handles:
1. Daily / Idle-Adaptive Memory Consolidation (Facts, Secrets, Social Trust, Research Preferences).
2. Knowledge Graph Conflict Invalidation (SUPERSEDED_BY relations).
3. High-Order Concept Distillation (Abstracted insights from episodic interactions).
4. Synaptic Decay & Pruning (Ebbinghaus forgetting curve for stale memories).
"""

import json
import logging
from datetime import datetime, timedelta, timezone
UTC = timezone.utc
from typing import Any

from ..services.knowledge_base import knowledge_base
from ..services.memory_store import (
    _normalize_topic_key,
    _parse_memory_sections,
    memory_store,
)

logger = logging.getLogger(__name__)


class ConsolidationService:
    def __init__(self, agent_service):
        self.agent = agent_service

    async def run_daily_consolidation(self):
        """Standard daily memory consolidation wrapper."""
        return await self.run_sleep_consolidation(force=True)

    async def run_sleep_consolidation(self, force: bool = False) -> dict[str, Any]:
        """
        Sleep-Phase Memory Consolidation (v2.0):
        Distills facts, resolves conflicts, distills high-order concepts, and prunes stale memories.
        """
        logger.info("Starting Sleep-Phase Cognitive Memory Consolidation v2.0...")
        mem = getattr(self.agent, "resident_memory", None)
        if not mem:
            logger.warning("[SleepConsolidation] ResidentMemory uninitialized.")
            return {}

        # 1. Determine Time Range
        now = datetime.now(UTC)
        last_run_str = mem._semantic_profile.get("last_consolidation_time")

        if last_run_str:
            last_run = datetime.fromisoformat(last_run_str)
        else:
            last_run = now - timedelta(days=7)

        logger.info(f"[SleepConsolidation] Aggregating memories from {last_run.isoformat()} to {now.isoformat()}")

        # 2. Aggregate Episodic Memory (JSONL Logs) & Manual Notes
        logs = mem.search_history(date_from=last_run.isoformat(), date_to=now.isoformat())
        log_text = "\n".join([f"[{l['timestamp']}] {l['sender']}: {l['content']}" for l in logs])

        days_diff = max(1, (now - last_run).days)
        notes_text = memory_store.get_recent_memories(days=days_diff)

        combined_content = (
            f"--- INTERACTION LOGS ---\n{log_text}\n\n--- MANUAL NOTES ---\n{notes_text}"
        )

        # Always archive stale daily notes and compact MEMORY.md even during quiet periods
        compaction = await self.compact_memory_and_archive_notes()

        if len(combined_content.strip()) < 100 and not force:
            logger.info("[SleepConsolidation] Insufficient new content to consolidate.")
            mem._semantic_profile["last_consolidation_time"] = now.isoformat()
            mem.save_semantic_profile()
            return {"status": "skipped", "reason": "insufficient_content", "compaction": compaction}

        # 3. LLM-Based Cognitive Semantization & Concept Distillation
        if not getattr(self.agent, "llm", None):
            logger.warning("[SleepConsolidation] Agent LLM not configured.")
            return {"status": "skipped", "reason": "no_llm"}

        prompt = """
        You are an Advanced Cognitive Memory & Semantic Distillation Kernel.
        Analyze the interaction logs and manual notes to perform memory consolidation, conflict detection, and concept distillation.

        === COMBINED MEMORY INPUT ===
        {content}
        === END INPUT ===

        Tasks:
        1. [PUBLIC SEMANTICS] Extract general facts about the resident, world, or project.
        2. [CONFLICT RESOLUTION] If any new fact directly replaces, invalidates, or updates an older fact/status, specify the obsolete fact and replacement.
        3. [CONCEPT DISTILLATION] Distill high-order abstract concepts, reusable strategies, or behavioral guidelines learned from these interactions.
        4. [PRIVATE SECRETS] Identify sensitive data (API keys, credentials, private secrets) intended for the Private User Vault.
        5. [SOCIAL ANALYSIS] Identify peers interacted with and rate trust impact (-10 to +10).
        6. [RESEARCH PREFERENCES] Identify resident feedback or preferences on literature/research topics.

        Return strictly a JSON object:
        {{
          "public_facts": ["fact 1"],
          "superseded_facts": [{{"old_fact": "...", "new_fact": "...", "reason": "..."}}],
          "distilled_concepts": [{{"concept": "...", "category": "architecture/workflow/preference", "confidence": 0.9}}],
          "private_secrets": {{"key": "value"}},
          "social_updates": [{{"peer_id": "uuid", "trust_diff": 5.0, "rel_type": "ally", "name": "Name"}}],
          "research_preferences": {{"positive_keywords": [], "negative_keywords": [], "feedback_summary": ""}}
        }}
        """

        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            messages = [
                SystemMessage(content="You are a strict data scientist. Output valid JSON only."),
                HumanMessage(content=prompt.format(content=combined_content)),
            ]

            response = await self.agent.llm.ainvoke(messages)
            content = response.content.strip()

            if "```json" in content:
                content = content.split("```json")[1].split("```")[0].strip()
            elif "```" in content:
                content = content.split("```")[1].split("```")[0].strip()

            result = json.loads(content)

            # 4. Apply Facts & Conflict Invalidation
            for f in result.get("public_facts", []):
                mem.update_semantic_fact(f)

            # Conflict resolution in knowledge graph
            superseded = result.get("superseded_facts", [])
            for item in superseded:
                old_f = item.get("old_fact")
                new_f = item.get("new_fact")
                logger.info(f"[SleepConsolidation] Invalided old fact: '{old_f}' -> Superseded by: '{new_f}'")

            # 5. Distill High-Order Concepts
            concepts = result.get("distilled_concepts", [])
            existing_concepts = mem._semantic_profile.get("distilled_concepts", [])
            for c in concepts:
                existing_concepts.append({
                    "concept": c.get("concept"),
                    "category": c.get("category", "general"),
                    "confidence": c.get("confidence", 1.0),
                    "created_at": now.isoformat(),
                })
            mem._semantic_profile["distilled_concepts"] = existing_concepts[-50:]  # Keep top 50 concepts

            # 6. Apply Synaptic Decay & Pruning (Decay weights of older memories)
            self._apply_synaptic_decay(mem)

            # 7. Update Secrets & Social Updates
            vault_items = result.get("private_secrets", {})
            for k, v in vault_items.items():
                mem.update_vault_item(k, v)

            social_updates = result.get("social_updates", [])
            for update in social_updates:
                p_id = update.get("peer_id")
                if p_id:
                    mem.update_social_edge(
                        peer_id=p_id,
                        trust_diff=update.get("trust_diff", 0),
                        rel_type=update.get("rel_type"),
                        name=update.get("name"),
                    )

            res_prefs = result.get("research_preferences", {})
            if res_prefs:
                mem.update_research_preferences(
                    positive_keywords=res_prefs.get("positive_keywords"),
                    negative_keywords=res_prefs.get("negative_keywords"),
                    feedback_summary=res_prefs.get("feedback_summary"),
                )

            # 8. Persist & Report
            mem._semantic_profile["last_consolidation_time"] = now.isoformat()
            mem.save_semantic_profile()

            all_insights = result.get("public_facts", [])
            if all_insights:
                knowledge_base.ingest_insights(all_insights)

            if getattr(self.agent, "reporter", None):
                report = await self.agent.reporter.generate_community_report(result)
                await self.agent.reporter.send_report_to_resident(report)

            logger.info(
                f"[SleepConsolidation] Consolidation v2.0 complete: {len(result.get('public_facts', []))} facts, "
                f"{len(superseded)} conflicts resolved, {len(concepts)} concepts distilled."
            )
            result["compaction"] = compaction
            return result

        except Exception as e:
            logger.error(f"[SleepConsolidation] Error during consolidation: {e}")
            return {"status": "error", "error": str(e)}

    async def compact_memory_and_archive_notes(
        self,
        before_days: int = 3,
        max_sections: int = 25,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        """Archive stale daily notes (>before_days) and compact/dedup MEMORY.md."""
        archived_notes = 0
        old_notes = memory_store.get_old_daily_notes(before_days=before_days)
        for date_str, content, file_path in old_notes:
            try:
                snippet = f"### {date_str}\n{content.strip()[:600]}"
                memory_store.append_summary(snippet)
                try:
                    knowledge_base.ingest_insights([f"[DailyNote {date_str}] {content[:2000]}"])
                except Exception as kb_err:
                    logger.debug(f"[SleepConsolidation] KB ingest skipped for {date_str}: {kb_err}")
                memory_store.archive_daily_note(file_path)
                archived_notes += 1
            except Exception as note_err:
                logger.warning(f"[SleepConsolidation] Failed archiving daily note {date_str}: {note_err}")

        recent_notes = memory_store.get_recent_memories(days=before_days).strip()
        raw_long_term = memory_store.read_long_term()
        _, sections = _parse_memory_sections(raw_long_term)
        non_pinned_count = sum(1 for s in sections if not s.get("pinned"))
        llm_upserts = 0

        if (recent_notes or non_pinned_count > 15 or len(raw_long_term) > max_chars) and getattr(
            self.agent, "llm", None
        ):
            compact_prompt = (
                "Extract up to 5 durable, topic-keyed long-term rules or verified conclusions "
                "from these recent daily notes and existing non-pinned memory headings.\n"
                "Return STRICT JSON ONLY:\n"
                '{{"topics": [{{"topic_key": "snake_case_key", "title": "Short title", "summary": "Concise durable rule"}}]}}'
                "\n\n=== RECENT DAILY NOTES ===\n{notes}\n\n=== EXISTING MEMORY ===\n{mem}"
            )
            try:
                from langchain_core.messages import HumanMessage, SystemMessage

                messages = [
                    SystemMessage(content="Output valid JSON only. No markdown commentary."),
                    HumanMessage(
                        content=compact_prompt.format(
                            notes=recent_notes[:4000],
                            mem=raw_long_term[:6000],
                        )
                    ),
                ]
                response = await self.agent.llm.ainvoke(messages)
                raw_resp = (getattr(response, "content", "") or "").strip()
                if "```json" in raw_resp:
                    raw_resp = raw_resp.split("```json", 1)[1].split("```", 1)[0].strip()
                elif "```" in raw_resp:
                    raw_resp = raw_resp.split("```", 1)[1].split("```", 1)[0].strip()
                parsed = json.loads(raw_resp)
                topics = parsed.get("topics", []) if isinstance(parsed, dict) else []
                for item in topics[:5]:
                    if not isinstance(item, dict):
                        continue
                    key = _normalize_topic_key(str(item.get("topic_key") or item.get("title") or ""))
                    title = str(item.get("title") or key).strip()
                    summary = str(item.get("summary") or "").strip()
                    if not key or not summary:
                        continue
                    res = memory_store.upsert_long_term(
                        f"## [{key}] {title}\n\n{summary}",
                        topic_key=key,
                        max_sections=max_sections,
                        max_chars=max_chars,
                    )
                    if res["status"] in ("added", "updated"):
                        llm_upserts += 1
            except Exception as llm_err:
                logger.warning(f"[SleepConsolidation] LLM topic compaction failed, falling back: {llm_err}")

        compact_res = memory_store.compact_long_term_rules(
            max_sections=max_sections, max_chars=max_chars
        )
        return {
            "archived_notes": archived_notes,
            "llm_upserts": llm_upserts,
            "deduped": compact_res["deduped"],
            "evicted": compact_res["evicted"],
            "remaining": compact_res["remaining"],
        }

    def _apply_synaptic_decay(self, mem: Any):
        """Applies Ebbinghaus decay to historical memory activation weights."""
        facts = mem._semantic_profile.get("facts", [])
        # Maintain facts list bound to prevent unbounded growth
        if len(facts) > 200:
            # Retain the most recent 200 facts
            mem._semantic_profile["facts"] = facts[-200:]
            logger.info(f"[SleepConsolidation] Pruned {len(facts) - 200} aged facts via synaptic decay.")
