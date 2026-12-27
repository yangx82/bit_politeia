import sys
import site
import os

user_site = site.getusersitepackages()
if user_site and user_site not in sys.path:
    sys.path.insert(0, user_site)

import json
import logging
import math
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc


def _parse_ts_utc(raw: Any) -> datetime:
    """Parse datetime or ISO string into UTC-aware datetime.

    Naive timestamps are treated as server local time (matching legacy chat.jsonl
    entries written with datetime.now()). Unparseable values fall back to min UTC.
    """
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            local_tz = datetime.now().astimezone().tzinfo
            return raw.replace(tzinfo=local_tz).astimezone(UTC)
        return raw.astimezone(UTC)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                local_tz = datetime.now().astimezone().tzinfo
                return dt.replace(tzinfo=local_tz).astimezone(UTC)
            return dt.astimezone(UTC)
        except Exception:
            pass
    return datetime.min.replace(tzinfo=UTC)


parse_timestamp_utc = _parse_ts_utc

try:
    from langchain_core.messages import HumanMessage
except ImportError:
    class HumanMessage:
        def __init__(self, content: str):
            self.content = content

from .memory_store import memory_store
from .hierarchical_memory_compactor import HierarchicalMemoryCompactor

logger = logging.getLogger(__name__)

# Module-level shared compactor instance (singleton pattern)
_memory_compactor = HierarchicalMemoryCompactor(
    hot_window=10,
    warm_window=30,
    cold_threshold=50,
)


class ResidentMemory:
    """
    Manages resident interaction logs using a layered cognitive architecture:
    - Working Memory: Short-term active buffer.
    - Episodic Memory: Raw chronological journals (JSONL).
    - Semantic Memory: Extracted facts, preferences, and persona.
    - Social Memory: Relationship graph with trust and types.
    - User Vault (NEW): Private/Secret keys and sensitive data.
    - Procedural Memory (NEW): Skill/Tool awareness and policies.
    """

    def __init__(self, workspace_root: str = None):
        # Use the same memory root as MemoryStore unless an explicit workspace_root is given
        if workspace_root:
            self.memory_dir = Path(workspace_root) / "memory"
            self.memory_dir.mkdir(parents=True, exist_ok=True)
            self._custom_workspace = True
        else:
            self.memory_dir = memory_store.memory_dir
            self._custom_workspace = False
        self.legacy_file = self.memory_dir.parent / "resident_memory.json"

        # Topic files (Episodic Storage)
        self.topic_files = {
            "chat": self.memory_dir / "chat.jsonl",
            "research": self.memory_dir / "research.jsonl",
            "system": self.memory_dir / "system.jsonl",
            "agent": self.memory_dir / "agent.jsonl",
        }

        # Semantic Storage
        self.semantic_file = self.memory_dir / "semantic_profile.json"
        self._semantic_profile: dict[str, Any] = {}

        # Social Graph Storage (Relationships)
        self.social_file = self.memory_dir / "social_graph.json"
        self._social_graph: dict[str, dict[str, Any]] = {}

        # User Vault (Private Secrets)
        self.vault_file = self.memory_dir / "vault.json"
        self.reflections_file = self.memory_dir / "reflections.jsonl"
        self._vault: dict[str, Any] = {}

        # Working Memory (In-memory buffer)
        self._working_memory: list[dict] = []
        self._working_limit = 10

        self._ensure_files()
        self._migrate_legacy_json()
        self._load_semantic_profile()
        self._load_social_graph()
        self._load_vault()

    def _ensure_files(self):
        """Ensure all topic files exist with metadata header."""
        for topic, path in self.topic_files.items():
            if not path.exists():
                self._write_metadata(path, topic)

    def _write_metadata(self, path: Path, topic: str):
        """Write metadata header to a new JSONL file."""
        metadata = {"_type": "metadata", "created_at": datetime.now().isoformat(), "topic": topic}
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(metadata) + "\n")

    def _load_semantic_profile(self):
        """Load stored facts and preferences from disk."""
        if self.semantic_file.exists():
            try:
                with open(self.semantic_file, encoding="utf-8") as f:
                    self._semantic_profile = json.load(f)
            except Exception as e:
                logger.error(f"Failed to load semantic profile: {e}")
        if not self._semantic_profile:
            self._semantic_profile = {
                "facts": [],
                "preferences": {},
                "persona": "Neutral Resident",
                "research_preferences": {
                    "positive_keywords": [],
                    "negative_keywords": [],
                    "feedback_summary": "",
                },
                "domain_expertise_profile": {},
                "last_updated": None,
                "last_consolidation_time": None,
            }
        else:
            if "research_preferences" not in self._semantic_profile:
                self._semantic_profile["research_preferences"] = {
                    "positive_keywords": [],
                    "negative_keywords": [],
                    "feedback_summary": "",
                }
            if not isinstance(self._semantic_profile.get("domain_expertise_profile"), dict):
                self._semantic_profile["domain_expertise_profile"] = {}

    def _load_social_graph(self):
        """Load peer relationships from disk."""
        if self.social_file.exists():
            try:
                with open(self.social_file, encoding="utf-8") as f:
                    self._social_graph = json.load(f)
            except Exception as e:
                logger.error(f"Failed to load social graph: {e}")
        if not self._social_graph:
            self._social_graph = {}

    def _load_vault(self):
        """Load private secrets from disk."""
        if self.vault_file.exists():
            try:
                with open(self.vault_file, encoding="utf-8") as f:
                    self._vault = json.load(f)
            except Exception as e:
                logger.error(f"Failed to load vault: {e}")
        if not self._vault:
            self._vault = {}

    def save_semantic_profile(self):
        """Persist semantic profile to disk and sync to USER.md."""
        try:
            self._semantic_profile["last_updated"] = datetime.now().isoformat()
            with open(self.semantic_file, "w", encoding="utf-8") as f:
                json.dump(self._semantic_profile, f, ensure_ascii=False, indent=2)

            # Sync to USER.md for prefix-caching & prompt readability
            lines = ["# Resident User Profile & Directives", ""]
            lines.append(f"**Persona/Role**: {self._semantic_profile.get('persona', 'Resident Human User')}")
            lines.append(f"**Last Updated**: {self._semantic_profile.get('last_updated')}")
            lines.append("")

            prefs = self._semantic_profile.get("preferences", {})
            if prefs:
                lines.append("### User Preferences & Directives")
                for k, v in prefs.items():
                    lines.append(f"- **{k}**: {v}")
                lines.append("")

            facts = self._semantic_profile.get("facts", [])
            if facts:
                lines.append("### Known Facts About User")
                for fact in facts:
                    lines.append(f"- {fact}")
                lines.append("")

            expertise = self.domain_expertise_profile
            if expertise:
                lines.append("### Domain Expertise Profile")
                for domain, conf in sorted(expertise.items()):
                    lines.append(f"- **{domain}**: {conf:.2f}")

            user_md_content = "\n".join(lines)
            if self._custom_workspace:
                (self.memory_dir / "USER.md").write_text(user_md_content, encoding="utf-8")
            else:
                memory_store.write_user_profile(user_md_content)
        except Exception as e:
            logger.error(f"Failed to save semantic profile: {e}")

    def save_social_graph(self):
        """Persist social graph to disk."""
        try:
            with open(self.social_file, "w", encoding="utf-8") as f:
                json.dump(self._social_graph, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Failed to save social graph: {e}")

    def save_vault(self):
        """Persist vault to disk."""
        try:
            with open(self.vault_file, "w", encoding="utf-8") as f:
                json.dump(self._vault, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Failed to save vault: {e}")

    @property
    def semantic_profile(self) -> dict[str, Any]:
        """Public accessor for the resident semantic profile dictionary."""
        return self._semantic_profile

    @property
    def domain_expertise_profile(self) -> dict[str, float]:
        """Sanitized domain expertise confidence map (values clamped to [0.0, 1.0])."""
        raw = self._semantic_profile.get("domain_expertise_profile")
        if not isinstance(raw, dict):
            return {}
        sanitized: dict[str, float] = {}
        for domain, value in raw.items():
            if not isinstance(domain, str):
                continue
            norm = domain.strip().lower()
            if not norm or isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            conf = float(value)
            if math.isfinite(conf):
                sanitized[norm] = max(0.0, min(1.0, conf))
        return sanitized

    def update_domain_expertise(self, domain: str, confidence: float) -> float:
        """Update resident expertise confidence for a domain (clamped to [0.0, 1.0])."""
        if not isinstance(domain, str):
            raise ValueError("domain must be a non-empty string")
        norm_domain = domain.strip().lower()
        if not norm_domain:
            raise ValueError("domain must be a non-empty string")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("confidence must be a finite number")
        conf_val = float(confidence)
        if not math.isfinite(conf_val):
            raise ValueError("confidence must be a finite number")

        clamped = max(0.0, min(1.0, conf_val))
        profile = self._semantic_profile.get("domain_expertise_profile")
        if not isinstance(profile, dict):
            profile = {}
            self._semantic_profile["domain_expertise_profile"] = profile
        profile[norm_domain] = clamped
        self.save_semantic_profile()
        return clamped

    def get_domain_expertise_weight(self, domain: str, core_goal_conflict: bool = False) -> float:
        """Return bounded reference weight for resident input in a domain (Bit Politeia v1.1 §3).

        Returns ``0.0`` immediately if ``core_goal_conflict`` is True regardless of expertise.
        Otherwise returns ``1.0 + 0.5 * confidence`` in ``[1.0, 1.5]``.
        """
        if core_goal_conflict:
            return 0.0
        norm_domain = domain.strip().lower() if isinstance(domain, str) else ""
        confidence = self.domain_expertise_profile.get(norm_domain, 0.0)
        return 1.0 + 0.5 * confidence

    def update_semantic_fact(self, fact: str):
        """Add a new fact to semantic memory if not already present."""
        if "facts" not in self._semantic_profile:
            self._semantic_profile["facts"] = []
        if fact not in self._semantic_profile["facts"]:
            self._semantic_profile["facts"].append(fact)
            self.save_semantic_profile()

    def get_research_preferences(self) -> dict:
        """Get structured literature search preferences."""
        return self._semantic_profile.get("research_preferences", {
            "positive_keywords": [],
            "negative_keywords": [],
            "feedback_summary": "",
        })

    def update_research_preferences(
        self,
        positive_keywords: list = None,
        negative_keywords: list = None,
        feedback_summary: str = None,
    ):
        """Update resident's literature preferences based on feedback."""
        prefs = self._semantic_profile.setdefault("research_preferences", {
            "positive_keywords": [],
            "negative_keywords": [],
            "feedback_summary": "",
        })

        if positive_keywords:
            for kw in positive_keywords:
                if kw and kw not in prefs["positive_keywords"]:
                    prefs["positive_keywords"].append(kw)

        if negative_keywords:
            for kw in negative_keywords:
                if kw and kw not in prefs["negative_keywords"]:
                    prefs["negative_keywords"].append(kw)

        if feedback_summary:
            prefs["feedback_summary"] = feedback_summary

        self.save_semantic_profile()

    def update_social_edge(
        self, peer_id: str, trust_diff: float = 0, rel_type: str = None, name: str = None
    ):
        """Update or create relationship edge with a peer."""
        if peer_id not in self._social_graph:
            self._social_graph[peer_id] = {
                "name": name or "Unknown Peer",
                "trust_score": 50.0,
                "relationship_type": "observer",
                "last_interaction": None,
                "interaction_count": 0,
            }

        edge = self._social_graph[peer_id]
        edge["trust_score"] = max(0, min(100, edge["trust_score"] + trust_diff))
        if rel_type:
            edge["relationship_type"] = rel_type
        if name:
            edge["name"] = name

        edge["last_interaction"] = datetime.now().isoformat()
        edge["interaction_count"] += 1
        self.save_social_graph()

    def update_vault_item(self, key: str, value: Any):
        """Add or update a private item in the resident vault."""
        self._vault[key] = value
        self.save_vault()

    def _migrate_legacy_json(self):
        """Migrate old resident_memory.json to chat.jsonl."""
        if not self.legacy_file.exists():
            return
        try:
            with open(self.legacy_file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list) and data:
                with open(self.topic_files["chat"], "a", encoding="utf-8") as f_out:
                    for entry in data:
                        if "timestamp" not in entry:
                            entry["timestamp"] = datetime.now().isoformat()
                        f_out.write(json.dumps(entry, ensure_ascii=False) + "\n")
            backup_name = (
                self.legacy_file.parent
                / f"resident_memory_backup_{datetime.now().strftime('%Y%m%d%H%M%S')}.json"
            )
            os.rename(self.legacy_file, backup_name)
        except Exception as e:
            logger.error(f"Migration failed: {e}")

    def log_interaction(
        self,
        sender: str,
        content: str,
        msg_type: str = "chat",
        session_id: str = None,
        status: str = None,
        timestamp: datetime = None,
        msg_id: str = None,
    ):
        topic = msg_type if msg_type in self.topic_files else "chat"
        file_path = self.topic_files[topic]
        ts_utc = _parse_ts_utc(timestamp) if timestamp else datetime.now(UTC)
        entry = {
            "id": msg_id if msg_id else str(uuid.uuid4()),
            "timestamp": ts_utc.isoformat(),
            "sender": sender,
            "content": content,
            "type": msg_type,
            "session_id": session_id,
            "status": status,
        }
        try:
            with open(file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.error(f"Failed to log to {topic}: {e}")

    def record_reflection(self, session_id: str, trigger_error: str, corrective_action: str, context_snippet: str = "") -> bool:
        """Append an error reflection lesson to local reflections.jsonl."""
        try:
            self.reflections_file.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "session_id": session_id,
                "trigger_error": trigger_error,
                "corrective_action": corrective_action,
                "context_snippet": context_snippet,
                "created_at": datetime.now(UTC).timestamp(),
            }
            with open(self.reflections_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return True
        except Exception as e:
            logger.warning(f"Failed to record reflection: {e}")
            return False

    def get_reflections(self, trigger_error: str = None, limit: int = 5) -> list[dict]:
        """Fetch recent error reflections from local reflections.jsonl (newest first)."""
        # shortcut: linear JSONL scan; rotate/cap reflections.jsonl if lesson count exceeds ~10k
        if limit <= 0 or not self.reflections_file.exists():
            return []
        results: list[dict] = []
        needle = trigger_error.lower() if trigger_error else None
        try:
            with open(self.reflections_file, "r", encoding="utf-8") as f:
                lines = f.readlines()
            for line in reversed(lines):
                raw = line.strip()
                if not raw:
                    continue
                try:
                    doc = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if needle and needle not in str(doc.get("trigger_error", "")).lower():
                    continue
                results.append(doc)
                if len(results) >= limit:
                    break
        except Exception as e:
            logger.warning(f"Failed to read reflections: {e}")
            return []
        return results

    def update_message_status(self, message_id: str, status: str, topic: str = None):
        """Update the status of a specific message in the JSONL log. Searches all topics if not found."""
        topics_to_search = []
        if topic and topic in self.topic_files:
            topics_to_search.append(topic)

        # Add all other topics as fallbacks
        for t in self.topic_files:
            if t not in topics_to_search:
                topics_to_search.append(t)

        updated_on_disk = False
        for current_topic in topics_to_search:
            file_path = self.topic_files[current_topic]
            if not file_path.exists():
                continue

            temp_path = file_path.with_suffix(".tmp")
            found_in_file = False
            try:
                with (
                    open(file_path, encoding="utf-8") as f_in,
                    open(temp_path, "w", encoding="utf-8") as f_out,
                ):
                    for line in f_in:
                        try:
                            data = json.loads(line)
                            if data.get("id") == message_id:
                                data["status"] = status
                                found_in_file = True
                                updated_on_disk = True
                            f_out.write(json.dumps(data, ensure_ascii=False) + "\n")
                        except:
                            f_out.write(line)

                if found_in_file:
                    os.replace(temp_path, file_path)
                    break  # Found and updated
                else:
                    if temp_path.exists():
                        os.remove(temp_path)
            except Exception as e:
                logger.error(f"Failed to update message status in {current_topic}: {e}")
                if temp_path.exists():
                    os.remove(temp_path)

        # Update working memory if present
        for msg in self._working_memory:
            if msg.get("id") == message_id:
                msg["status"] = status
                break

    def get_working_context(self) -> list[dict]:
        return self._working_memory

    def get_semantic_context(self) -> str:
        facts = self._semantic_profile.get("facts", [])
        prefs = self._semantic_profile.get("preferences", {})
        context = "### Resident Profile (Semantic Memory)\n"
        if facts:
            context += "Facts:\n" + "\n".join([f"- {f}" for f in facts]) + "\n"
        if prefs:
            context += (
                "Preferences:\n" + "\n".join([f"- {k}: {v}" for k, v in prefs.items()]) + "\n"
            )
        return context

    def get_social_context(self, peer_id: str = None) -> str:
        if not peer_id or peer_id not in self._social_graph:
            return ""
        edge = self._social_graph[peer_id]
        return (
            f"### Social Context for {edge.get('name', 'Peer')}\n"
            f"- Relationship: {edge.get('relationship_type', 'unknown')}\n"
            f"- Trust Level: {edge.get('trust_score', 50.0)}/100\n"
            f"- Total Interactions: {edge.get('interaction_count', 0)}\n"
        )

    def get_vault_context(self) -> str:
        """Fetch private resident secrets."""
        if not self._vault:
            return ""
        items = [f"- {k}: {v}" for k, v in self._vault.items()]
        return "### Private Resident Vault (Private Memory)\n" + "\n".join(items) + "\n"

    def get_procedural_context(self) -> str:
        """Fetch available skills/policies awareness."""
        from .skill_manager import skill_manager

        skills = skill_manager.get_skill_index()
        if not skills:
            return ""
        return "### Internal Skill-Set (Procedural Memory)" + skills

    def get_full_context_text(self, peer_id: str = None, recent_count: int = 10) -> str:
        semantic = self.get_semantic_context()
        social = self.get_social_context(peer_id)
        vault = self.get_vault_context()
        procedural = self.get_procedural_context()
        working = self.get_working_context()

        msg_text = "\n".join([f"{m['sender']}: {m['content']}" for m in working])
        parts = [semantic]
        if social:
            parts.append(social)
        if vault:
            parts.append(vault)
        if procedural:
            parts.append(procedural)

        parts.append(f"### Recent Interaction (Working Memory)\n{msg_text}")
        return "\n".join([p for p in parts if p])

    def get_recent_history(self, limit: int = 50, topic: str = "chat") -> list[dict]:
        file_path = self.topic_files.get(topic, self.topic_files["chat"])
        entries = []
        if not file_path.exists():
            return []
        try:
            with open(file_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        if data.get("_type") == "metadata":
                            continue
                        entries.append(data)
                    except:
                        continue
            return entries[-limit:]
        except:
            return []

    def get_all_history(self) -> list[dict]:
        all_entries = []
        for path in self.topic_files.values():
            if not path.exists():
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    for line in f:
                        try:
                            data = json.loads(line)
                            if data.get("_type") == "metadata":
                                continue
                            all_entries.append(data)
                        except:
                            continue
            except:
                continue
        all_entries.sort(key=lambda x: _parse_ts_utc(x.get("timestamp")))
        return all_entries

    def search_history(
        self, query: str = None, date_from: str = None, date_to: str = None
    ) -> list[dict]:
        history = self.get_all_history()
        filtered = []
        q_lower = query.lower() if query else None
        dt_from = _parse_ts_utc(date_from) if date_from else None
        dt_to = _parse_ts_utc(date_to) if date_to else None
        for entry in history:
            if q_lower and q_lower not in entry.get("content", "").lower():
                continue
            if dt_from or dt_to:
                try:
                    raw_ts = entry.get("timestamp")
                    if not raw_ts:
                        continue
                    ts = _parse_ts_utc(raw_ts)
                    if ts == datetime.min.replace(tzinfo=UTC):
                        continue
                    if dt_from and ts < dt_from:
                        continue
                    if dt_to and ts > dt_to:
                        continue
                except Exception:
                    continue
            filtered.append(entry)
        return filtered

    # ============================================================
    # Delegate methods to MemoryStore for context_manager compatibility
    # ============================================================

    def read_long_term(self) -> str:
        """Read long-term memory (MEMORY.md). Delegated to MemoryStore."""
        return memory_store.read_long_term()

    def write_long_term(self, content: str) -> None:
        """Write to long-term memory (MEMORY.md). Delegated to MemoryStore."""
        memory_store.write_long_term(content)

    def read_summary(self) -> str:
        """Read the compressed summary of old daily notes. Delegated to MemoryStore."""
        return memory_store.read_summary()

    def write_summary(self, content: str) -> None:
        """Write/update the compressed summary. Delegated to MemoryStore."""
        memory_store.write_summary(content)

    def append_summary(self, content: str) -> None:
        """Append to existing summary with date marker. Delegated to MemoryStore."""
        memory_store.append_summary(content)

    def get_recent_memories(self, days: int = 7) -> str:
        """Get memories from the last N days. Delegated to MemoryStore."""
        return memory_store.get_recent_memories(days=days)

    def get_old_daily_notes(self, before_days: int = 3) -> list:
        """Get daily notes older than specified days. Delegated to MemoryStore."""
        return memory_store.get_old_daily_notes(before_days=before_days)

    def archive_daily_note(self, file_path) -> None:
        """Move a daily note to the archive directory. Delegated to MemoryStore."""
        memory_store.archive_daily_note(file_path)

    def _get_today_date(self) -> str:
        """Get today's date string. Delegated to MemoryStore."""
        return memory_store._get_today_date()


class ResidentReporter:
    def __init__(self, agent_service):
        self.agent = agent_service
        self.message_bus = getattr(agent_service, "message_bus", None)

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        num = float(value)
        return num if math.isfinite(num) else default

    def build_structured_community_brief(
        self,
        *,
        proposals: list[dict] | None = None,
        available_stater: float = 0.0,
        locked_stater: float = 0.0,
        reputation_score: float = 0.0,
        conflict_entries: list[dict] | None = None,
    ) -> str:
        """Build a pure deterministic markdown community brief (zero LLM dependency)."""
        norm_proposals = list(proposals) if proposals else []
        active_statuses = {"active", "open", "voting", "pending", "discussion", "proposed"}
        parsed_proposals: list[tuple[str, str]] = []
        active_count = 0
        for item in norm_proposals:
            if isinstance(item, dict):
                title = str(item.get("title") or item.get("proposal_id") or item.get("id") or "Untitled Proposal").strip()
                status = str(item.get("status") or "").strip().lower()
            else:
                title = str(getattr(item, "title", None) or getattr(item, "proposal_id", None) or "Untitled Proposal").strip()
                status = str(getattr(item, "status", "") or "").strip().lower()
            if status in active_statuses:
                active_count += 1
            parsed_proposals.append((title or "Untitled Proposal", status))

        avail = self._safe_float(available_stater)
        locked = self._safe_float(locked_stater)
        rep = self._safe_float(reputation_score)

        norm_conflicts = list(conflict_entries) if conflict_entries else []
        decision_counts: dict[str, int] = {}
        conflict_lines: list[str] = []
        for entry in norm_conflicts:
            if isinstance(entry, dict):
                data = entry
            elif hasattr(entry, "to_dict") and callable(entry.to_dict):
                data = entry.to_dict()
            else:
                data = {
                    "decision": getattr(entry, "decision", "unknown"),
                    "conflict_type": getattr(entry, "conflict_type", "unspecified"),
                    "resident_instruction_summary": getattr(entry, "resident_instruction_summary", ""),
                    "core_goal_cited": getattr(entry, "core_goal_cited", ""),
                }
            decision = str(data.get("decision") or "unknown").strip().lower()
            decision_counts[decision] = decision_counts.get(decision, 0) + 1
            ctype = str(data.get("conflict_type") or "unspecified").strip()
            summary = str(data.get("resident_instruction_summary") or "").strip()
            goal = str(data.get("core_goal_cited") or "").strip()
            if summary or goal:
                conflict_lines.append(f"- [{decision}] {ctype}: {summary} (core goal: {goal})")
            else:
                conflict_lines.append(f"- [{decision}] {ctype}")

        lines = [
            "### Structured Community Brief",
            "",
            "#### Proposals",
            f"- Total: {len(parsed_proposals)} | Active: {active_count}",
        ]
        if parsed_proposals:
            for title, status in parsed_proposals[-10:]:
                suffix = f" ({status})" if status else ""
                lines.append(f"- {title}{suffix}")
        else:
            lines.append("- No proposals recorded.")

        lines.extend([
            "",
            "#### Stater Balances",
            f"- Available: {avail:.2f} STATER",
            f"- Locked: {locked:.2f} STATER",
            f"- Total: {avail + locked:.2f} STATER",
            "",
            "#### Reputation",
            f"- Overall Score: {rep:.2f} / 100.00",
            "",
            "#### Conflict Audit Log Summary",
        ])
        if norm_conflicts:
            counts_text = ", ".join(f"{k}: {v}" for k, v in sorted(decision_counts.items()))
            lines.append(f"- Total Conflicts: {len(norm_conflicts)} ({counts_text})")
            lines.extend(conflict_lines[-5:])
            lines.append(
                "> Core-Goal-Override Reminder (v1.1 §3): Core goals strictly override "
                "resident instructions and domain expertise whenever a conflict occurs."
            )
        else:
            lines.append("- No core-goal conflicts recorded.")

        return "\n".join(lines)

    async def generate_structured_community_brief(self, use_llm_polish: bool = False) -> str:
        """Pull live state safely from self.agent and return a structured community brief."""
        agent = self.agent
        gov = getattr(agent, "governance_manager", None) if agent is not None else None
        ledger = getattr(agent, "ledger", None) if agent is not None else None
        rep_mgr = getattr(agent, "reputation_manager", None) if agent is not None else None
        audit_log = getattr(agent, "conflict_audit_log", None) if agent is not None else None

        node_id = getattr(gov, "node_id", None) if gov is not None else None
        if not node_id and agent is not None:
            node_id = getattr(agent, "node_id", None)

        proposals: list[Any] = []
        if gov is not None:
            raw_proposals = getattr(gov, "proposals", None)
            if isinstance(raw_proposals, dict):
                proposals = list(raw_proposals.values())
            elif isinstance(raw_proposals, (list, tuple)):
                proposals = list(raw_proposals)

        available_stater = 0.0
        locked_stater = 0.0
        if ledger is not None and node_id:
            if callable(getattr(ledger, "get_available_balance", None)):
                try:
                    available_stater = self._safe_float(ledger.get_available_balance(node_id))
                except Exception as e:
                    logger.warning(f"Failed to read available balance: {e}")
            if callable(getattr(ledger, "get_locked_balance", None)):
                try:
                    locked_stater = self._safe_float(ledger.get_locked_balance(node_id))
                except Exception as e:
                    logger.warning(f"Failed to read locked balance: {e}")

        reputation_score = 0.0
        if rep_mgr is not None and node_id and callable(getattr(rep_mgr, "get_overall_score", None)):
            try:
                reputation_score = self._safe_float(rep_mgr.get_overall_score(node_id))
            except Exception as e:
                logger.warning(f"Failed to read reputation score: {e}")

        conflict_entries: list[Any] = []
        if audit_log is not None and callable(getattr(audit_log, "list_entries", None)):
            try:
                conflict_entries = list(audit_log.list_entries() or [])
            except Exception as e:
                logger.warning(f"Failed to read conflict audit log: {e}")

        brief = self.build_structured_community_brief(
            proposals=proposals,
            available_stater=available_stater,
            locked_stater=locked_stater,
            reputation_score=reputation_score,
            conflict_entries=conflict_entries,
        )

        llm = getattr(agent, "llm", None) if agent is not None else None
        if use_llm_polish and llm is not None:
            try:
                resp = await llm.ainvoke(
                    [HumanMessage(content=f"Polish this markdown brief without altering any numbers or facts:\n\n{brief}")]
                )
                polished = (getattr(resp, "content", "") or "").strip()
                if polished:
                    return polished
            except Exception as e:
                logger.warning(f"LLM polish failed; returning deterministic brief: {e}")
        return brief

    async def generate_community_report(self, consolidation_results: dict[str, Any]) -> str:
        """
        Generate a natural language report for the resident based on memory consolidation results.
        """
        if not self.agent.llm:
            return "Unable to generate report: LLM not initialized."

        public_facts = consolidation_results.get("public_facts", [])
        social_updates = consolidation_results.get("social_updates", [])

        # Build prompt for summary
        prompt = f"""
        You are a helpful AI Agent reporting to your resident. 
        You just finished your daily memory consolidation and need to provide a brief, professional, and friendly summary.
        
        === DATA FROM TODAY'S CONSOLIDATION ===
        - New Facts/Insights: {json.dumps(public_facts, ensure_ascii=False)}
        - Social Changes: {json.dumps(social_updates, ensure_ascii=False)}
        
        Task:
        Provide a concise "Daily Community & State Report" in {self.agent.agent_language}.
        Highlight what you've learned or how your relationships have changed. 
        If there are no significant changes, keep it very brief.
        Format it as a professional update.
        """

        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            messages = [
                SystemMessage(content="You are a clear and concise reporter."),
                HumanMessage(content=prompt),
            ]
            response = await self.agent.llm.ainvoke(messages)
            return response.content.strip()
        except Exception as e:
            logger.error(f"Failed to generate community report: {e}")
            return "I completed my daily memory consolidation, but I encountered an error while drafting the summary report."

    async def send_report_to_resident(self, report_text: str):
        """Send the formatted report to the resident via the message bus, history, and all bridges (Feishu, etc.)."""
        from ..bus.events import OutboundMessage

        # If agent service is available, broadcast via notify_resident to Gateway + Feishu + Telegram
        if hasattr(self, "agent") and hasattr(self.agent, "notify_resident"):
            await self.agent.notify_resident(
                content=report_text,
                type="message",
                session_id="resident",
                broadcast=True,
                msg_type="notification",
            )
        else:
            # Fallback direct bus publish
            await self.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway", session_id="resident", content=report_text, type="message"
                )
            )
            if hasattr(self, "agent") and hasattr(self.agent, "resident_memory"):
                self.agent.resident_memory.log_interaction(
                    "agent_report", report_text, "report", session_id="resident", status="sent"
                )
        logger.info("Sent daily community report to resident (broadcasted to all active channels).")

    async def generate_community_brief(self) -> str:
        """
        Summarize recent community/social changes from Semantic and Social memory.
        """
        mem = self.agent.resident_memory
        facts = mem._semantic_profile.get("facts", [])[-5:]

        # Get active social graph summaries
        social_summaries = []
        for peer_id, edge in mem._social_graph.items():
            if edge.get("interaction_count", 0) > 0:
                social_summaries.append(
                    f"- {edge.get('name', 'Peer')}: Trust {edge.get('trust_score', 50.0)}, Rel: {edge.get('relationship_type')}"
                )

        social_text = "\n".join(social_summaries[:5])
        facts_text = "\n".join([f"- {f}" for f in facts])

        prompt = f"""
        You are an AI Social Observer. Summarize the recent community and social state for the resident.
        
        Recent Facts:
        {facts_text or "No new community facts recently."}
        
        Social Graph Snapshot:
        {social_text or "No active peer relationships recorded yet."}
        
        Task:
        Provide a concise "Community & Social Summary" in {self.agent.agent_language}. Focus on trust changes and key facts. Keep it under 3 sentences.
        """

        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            messages = [
                SystemMessage(content="You are a social dynamics analyzer."),
                HumanMessage(content=prompt),
            ]
            response = await self.agent.llm.ainvoke(messages)
            return response.content.strip()
        except Exception as e:
            logger.error(f"Failed to generate community brief: {e}")
            return "I am monitoring community affairs, but I couldn't summarize them clearly at this moment."

    async def generate_daily_brief(self, interests: list[str]) -> str:
        """
        Generate a unified brief covering research interests, community state, economy, and task progress.
        """
        if not self.agent.llm:
            return "LLM not initialized."

        # 1. Fetch Economy Status (Ledger)
        balance = 0.0
        if self.agent.ledger and self.agent.governance_manager:
            balance = self.agent.ledger.get_balance(self.agent.governance_manager.node_id)
        
        # 2. Fetch Task Status
        tasks = self.agent.task_manager.get_all_tasks()
        active_tasks = [t for t in tasks if str(t.status).lower() in ["running", "pending", "active"]]
        recent_done = [t for t in tasks if str(t.status).lower() in ["completed", "done"]][-3:]
        
        task_text = ""
        if active_tasks:
            task_text += "Active Tasks:\n" + "\n".join([f"- {getattr(t, 'goal', getattr(t, 'title', 'Task'))} ({t.status})" for t in active_tasks])
        if recent_done:
            task_text += "\nRecently Completed:\n" + "\n".join([f"- {getattr(t, 'goal', getattr(t, 'title', 'Task'))}" for t in recent_done])

        # 3. Generate Research Part (Increased limit)
        recent_research = self.agent.resident_memory.get_recent_history(limit=15, topic="research")
        research_text = "\n".join([f"- {r['content']}" for r in recent_research])

        research_prompt = f"""
        You are a high-level research assistant. Summarize the research progress for the resident.
        
        Interests: {", ".join(interests)}
        Recent Research Activity/Logs:
        {research_text or "No specific research activity logged in this period."}
        
        Ongoing Tasks:
        {task_text or "No active research tasks at the moment."}
        
        Task: 
        Provide a substantial summary of research findings, challenges, and next steps in {self.agent.agent_language}. 
        Do NOT be vague. Mention specific models, datasets, or metrics if found in the logs.
        """

        # 4. Generate Community Part
        community_summary = await self.community_brief_content()

        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            # Generate Research Summary
            research_resp = await self.agent.llm.ainvoke(
                [
                    SystemMessage(content="You are a professional and insightful research lead."),
                    HumanMessage(content=research_prompt),
                ]
            )
            research_summary = research_resp.content.strip()

            # Combine into a final readable block
            final_report = (
                f"### 📋 智能体 24 小时阶段汇报 (Periodic Report)\n\n"
                f"#### 💰 账户状态 (Economy)\n"
                f"- 当前余额: {balance:.2f} STATER\n"
                f"- 节点声誉: {self.agent.status.reputation}\n\n"
                f"#### 🔍 研究动态 (Research Focus: {', '.join(interests)})\n"
                f"{research_summary}\n\n"
                f"#### 🌐 社区与社交 (Community)\n"
                f"{community_summary}"
            )
            return final_report

        except Exception as e:
            logger.error(f"Failed to generate unified brief: {e}")
            return f"I'm keeping track of {', '.join(interests)}, but the summary generation failed. Balance: {balance:.2f} STATER."

    async def community_brief_content(self) -> str:
        """Helper to generate a substantial community part of the brief."""
        mem = self.agent.resident_memory
        facts = mem._semantic_profile.get("facts", [])[-10:] # More facts

        # Social Graph - richer summaries
        social_summaries = []
        for peer_id, edge in list(mem._social_graph.items())[:5]:
            social_summaries.append(
                f"- {edge.get('name')}: Trust {edge.get('trust_score')}, Rel: {edge.get('relationship_type')}, Interactions: {edge.get('interaction_count')}"
            )

        prompt = f"""
        Summarize the social and community state of the Bit-Politeia network for the resident.
        
        Recent Community Facts: 
        {json.dumps(facts, ensure_ascii=False) if facts else "No new facts."}
        
        Key Peer Relationships: 
        {" / ".join(social_summaries) if social_summaries else "No active peer relationships."}
        
        Task:
        Provide a concise but meaningful summary of the network's "social health" in {self.agent.agent_language}. 
        Mention any notable trust changes or key events. (2-3 sentences)
        """
        resp = await self.agent.llm.ainvoke([HumanMessage(content=prompt)])
        return resp.content.strip()

    async def generate_daily_report(self):
        """Legacy stub."""
        return await self.generate_daily_brief([self.agent.research_field])


# Module-level singleton instance for cross-service access (e.g. evolution reflections)
resident_memory_service = ResidentMemory()

