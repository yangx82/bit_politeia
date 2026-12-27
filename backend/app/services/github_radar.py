"""
Core-Node GitHub Agent Architecture Radar for Bit Politeia Evolution Engine v2.

Periodically (weekly, Core Node only) inspects trending open-source AI agent
frameworks & recent releases on GitHub, compares them against Bit Politeia's
actual repository modules and installed skills, and produces a Gap Diagnosis
Brief. Only converts a finding into an `EvolutionSignal` when a concrete,
grounded gap exists in this codebase — otherwise emits a brief only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from .evolution_signals import EvolutionSignal

UTC = timezone.utc
logger = logging.getLogger(__name__)

DEFAULT_WATCHLIST: list[str] = [
    "langchain-ai/langgraph",
    "microsoft/autogen",
    "crewAIInc/crewAI",
    "SWE-agent/SWE-agent",
    "anthropics/claude-code",
    "openclaw/openclaw",
]


class GitHubRadarService:
    """Weekly Core-Node radar turning real GitHub agent advances into grounded gap diagnoses."""

    def __init__(self, data_dir: str | None = None, repo_root: str | None = None):
        backend_dir = Path(__file__).resolve().parent.parent.parent
        self.repo_root = Path(repo_root) if repo_root else backend_dir.parent
        self.data_dir = Path(data_dir) if data_dir else (backend_dir / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "github_radar_config.json"
        self.state_path = self.data_dir / "github_radar_state.json"

    def get_watchlist(self) -> list[str]:
        env_list = os.getenv("EVOLUTION_GITHUB_WATCHLIST", "").strip()
        if env_list:
            return [x.strip() for x in env_list.split(",") if x.strip() and "/" in x]
        if self.config_path.exists():
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                repos = data.get("watchlist")
                if isinstance(repos, list) and repos:
                    return [str(r).strip() for r in repos if "/" in str(r)]
            except Exception as e:
                logger.debug(f"[GitHubRadar] Failed loading config: {e}")
        return list(DEFAULT_WATCHLIST)

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("seen_ids", [])
                    return data
            except Exception as e:
                logger.debug(f"[GitHubRadar] Failed loading state: {e}")
        return {"last_run_at": None, "seen_ids": [], "latest_brief": ""}

    def _save_state(self, state: dict[str, Any]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            # Cap seen_ids size
            if len(state.get("seen_ids", [])) > 500:
                state["seen_ids"] = state["seen_ids"][-300:]
            self.state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            logger.warning(f"[GitHubRadar] Failed saving state: {e}")

    def is_due(self, interval_days: int = 7) -> bool:
        state = self._load_state()
        last_iso = state.get("last_run_at")
        if not last_iso:
            return True
        try:
            last_dt = datetime.fromisoformat(last_iso)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=UTC)
            return (datetime.now(UTC) - last_dt) >= timedelta(days=interval_days)
        except Exception:
            return True

    async def fetch_recent_updates(self, limit_trending: int = 5) -> list[dict[str, Any]]:
        """
        Fetches latest releases from watchlist repos plus trending recently-pushed
        AI agent repos on GitHub. Gracefully degrades without raising on rate limits.
        """
        state = self._load_state()
        seen = set(state.get("seen_ids", []))
        token = os.getenv("GITHUB_TOKEN", "").strip()
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "BitPoliteia-EvolutionRadar/2.0",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        updates: list[dict[str, Any]] = []
        watchlist = self.get_watchlist()

        try:
            async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
                # 1. Watchlist latest releases
                for repo in watchlist:
                    try:
                        resp = await client.get(f"https://api.github.com/repos/{repo}/releases/latest")
                        if resp.status_code == 200:
                            rel = resp.json()
                            item_id = f"rel:{repo}:{rel.get('tag_name') or rel.get('id')}"
                            if item_id in seen:
                                continue
                            updates.append({
                                "id": item_id,
                                "source": "watchlist_release",
                                "repo": repo,
                                "title": f"{repo} {rel.get('tag_name', '')} — {rel.get('name', '')}".strip(" —"),
                                "url": rel.get("html_url", f"https://github.com/{repo}"),
                                "summary": str(rel.get("body") or "")[:600],
                                "published_at": rel.get("published_at", ""),
                            })
                    except Exception as re_err:
                        logger.debug(f"[GitHubRadar] Release fetch skipped for {repo}: {re_err}")

                # 2. Trending AI Agent frameworks pushed recently
                try:
                    since_date = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")
                    resp = await client.get(
                        "https://api.github.com/search/repositories",
                        params={
                            "q": f'topic:ai-agent pushed:>={since_date} stars:>500',
                            "sort": "stars",
                            "order": "desc",
                            "per_page": max(1, min(10, int(limit_trending))),
                        },
                    )
                    if resp.status_code == 200:
                        for item in resp.json().get("items", []):
                            full_name = item.get("full_name", "")
                            if not full_name:
                                continue
                            item_id = f"trend:{full_name}:{item.get('pushed_at', '')[:10]}"
                            if item_id in seen:
                                continue
                            updates.append({
                                "id": item_id,
                                "source": "trending_repo",
                                "repo": full_name,
                                "title": f"{full_name} ({item.get('stargazers_count', 0)}★)",
                                "url": item.get("html_url", f"https://github.com/{full_name}"),
                                "summary": str(item.get("description") or "")[:400],
                                "published_at": item.get("pushed_at", ""),
                            })
                except Exception as tr_err:
                    logger.debug(f"[GitHubRadar] Trending search skipped: {tr_err}")
        except Exception as e:
            logger.warning(f"[GitHubRadar] HTTP client error: {e}")

        return updates

    def build_repo_capability_inventory(self, repo_root: Path | str | None = None) -> str:
        """Builds a compact snapshot of Bit Politeia's existing modules & installed skills."""
        root = Path(repo_root) if repo_root else self.repo_root
        sections: list[str] = []

        for label, rel in [
            ("Services", "backend/app/services"),
            ("Agent Core", "backend/app/agent"),
            ("Custom Tools", "backend/app/agent/custom_tools"),
            ("P2P & Governance", "backend/app/p2p_community"),
        ]:
            d = root / rel
            if d.exists():
                files = sorted(p.name for p in d.glob("*.py") if p.is_file() and not p.name.startswith("__"))
                if files:
                    sections.append(f"- **{label}** (`{rel}/`): {', '.join(files[:40])}")

        skills_dir = root / "backend" / "skills"
        if skills_dir.exists():
            skills = sorted(
                p.name for p in skills_dir.iterdir()
                if p.is_dir() and (p / "SKILL.md").exists() and p.name != "auto_learned"
            )
            if skills:
                sections.append(f"- **Installed Skills** (`backend/skills/`): {', '.join(skills[:30])}")

        return "\n".join(sections) if sections else "(inventory unavailable)"

    async def diagnose_gaps_and_propose_signal(
        self,
        llm_client: Any,
        updates: list[dict[str, Any]],
        repo_root: Path | str | None = None,
    ) -> dict[str, Any]:
        """
        Compares fetched GitHub agent updates against Bit Politeia's actual codebase.
        Enforces strict grounding: `code_patch` signals MUST anchor to an existing repo file,
        otherwise the finding is downgraded to brief-only (`has_actionable_gap = False`).
        """
        root = Path(repo_root) if repo_root else self.repo_root
        if not updates:
            return {
                "has_actionable_gap": False,
                "gap_brief_md": "本周未获取到新的 GitHub 智能体架构更新。",
                "signal": None,
            }

        inventory = self.build_repo_capability_inventory(root)
        updates_text = "\n".join(
            f"{i}. [{u.get('source')}] {u.get('title')} ({u.get('url')})\n   {u.get('summary', '')[:320]}"
            for i, u in enumerate(updates[:10], 1)
        )

        if not llm_client:
            brief = "### 📡 GitHub 智能体架构周报（无 LLM 诊断模式）\n" + "\n".join(
                f"- [{u.get('title')}]({u.get('url')})" for u in updates[:8]
            )
            return {"has_actionable_gap": False, "gap_brief_md": brief, "signal": None}

        prompt = (
            "You are the Principal Architecture Radar for Bit Politeia (a decentralized P2P AI Agent platform).\n"
            "Compare the recent GitHub AI agent updates below against Bit Politeia's ACTUAL existing modules.\n\n"
            f"### Bit Politeia Existing Codebase Inventory\n{inventory}\n\n"
            f"### Recent GitHub AI Agent Updates\n{updates_text}\n\n"
            "RULES:\n"
            "1. Be strictly skeptical. Do NOT invent toy classes or force a proposal if updates are minor/irrelevant.\n"
            "2. Set `has_actionable_gap` to `true` ONLY if there is ONE concrete, high-value feature or pattern "
            "that Bit Politeia genuinely lacks AND can be integrated directly into an existing module "
            "(`code_patch`) OR delivered as a reusable `capability_skill` / `capability_tool`.\n"
            "3. For `code_patch`, `target_files` MUST list real existing paths from the inventory above "
            "(e.g. `backend/app/services/chatter_guard.py`).\n\n"
            "Output strictly valid JSON:\n"
            "{\n"
            '  "has_actionable_gap": true/false,\n'
            '  "gap_brief_md": "Concise Chinese Markdown brief summarizing the updates and gap analysis",\n'
            '  "recommended_proposal_kind": "code_patch" | "capability_skill" | "capability_tool" | "none",\n'
            '  "title": "Concise proposal title (if has_actionable_gap is true)",\n'
            '  "concrete_gap_description": "Exact missing capability and how to modify target_files or add Skill/Tool",\n'
            '  "target_files": ["backend/app/..."],\n'
            '  "source_repo_url": "https://github.com/...",\n'
            '  "source_title": "Repo/Release title"\n'
            "}\n"
            "Output ONLY raw JSON."
        )

        from .evolution_service import _invoke_llm_json

        diag = await _invoke_llm_json(llm_client, prompt)
        has_gap = bool(diag.get("has_actionable_gap", False))
        kind = str(diag.get("recommended_proposal_kind", "none"))
        brief_md = str(diag.get("gap_brief_md") or "本周已完成 GitHub 智能体架构对比诊断。")
        targets = [str(t).replace("\\", "/").lstrip("/") for t in (diag.get("target_files") or []) if t]

        if kind not in ("code_patch", "capability_skill", "capability_tool"):
            has_gap = False

        # Hard grounding check: code_patch must anchor at least one real existing file
        if has_gap and kind == "code_patch":
            existing_targets = [t for t in targets if (root / t).exists()]
            if not existing_targets:
                logger.info(
                    f"[GitHubRadar] Downgrading radar finding to brief-only: no existing target_files in {targets}"
                )
                has_gap = False
            else:
                targets = existing_targets

        signal: EvolutionSignal | None = None
        if has_gap:
            src_url = str(diag.get("source_repo_url") or updates[0].get("url", ""))
            src_title = str(diag.get("source_title") or updates[0].get("title", ""))
            fp = hashlib.sha256(
                f"github_radar|{src_url}|{diag.get('title', '')}".encode("utf-8")
            ).hexdigest()[:16]
            signal = EvolutionSignal(
                signal_id=f"RDR-{fp[:8].upper()}",
                source="github_radar",
                proposal_kind=kind,
                severity="medium",
                title=str(diag.get("title") or f"Adopt pattern from {src_title}"),
                summary=str(diag.get("concrete_gap_description") or brief_md)[:600],
                target_files=targets,
                evidence={
                    "source_repo_url": src_url,
                    "source_title": src_title,
                    "gap_brief_md": brief_md[:1200],
                    "updates_scanned": len(updates),
                },
                fingerprint=fp,
            )

        return {
            "has_actionable_gap": has_gap,
            "gap_brief_md": brief_md,
            "signal": signal,
        }

    async def run_weekly_radar(
        self,
        llm_client: Any = None,
        agent_service: Any = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """
        Executes the weekly GitHub Architecture Radar.
        Strictly runs ONLY on elected Core Nodes unless `force=True` (manual trigger).
        """
        is_core = False
        if agent_service and getattr(agent_service, "governance_manager", None):
            is_core = bool(agent_service.governance_manager.is_core_node())

        if not force and not is_core:
            logger.info("[GitHubRadar] Skipping weekly radar: local node is not an elected Core Node.")
            return {"status": "skipped_not_core", "brief_md": "", "signal": None}

        if not force and not self.is_due(interval_days=7):
            logger.debug("[GitHubRadar] Skipping weekly radar: not yet due (< 7 days).")
            return {"status": "skipped_not_due", "brief_md": "", "signal": None}

        updates = await self.fetch_recent_updates()
        diag = await self.diagnose_gaps_and_propose_signal(llm_client, updates)

        state = self._load_state()
        state["last_run_at"] = datetime.now(UTC).isoformat()
        state["latest_brief"] = diag["gap_brief_md"]
        seen = set(state.get("seen_ids", []))
        for u in updates:
            if u.get("id"):
                seen.add(u["id"])
        state["seen_ids"] = list(seen)[-300:]
        self._save_state(state)

        if agent_service and diag.get("gap_brief_md"):
            try:
                await agent_service.notify_resident(
                    content=f"📡 **[每周 GitHub 智能体架构雷达]**\n\n{diag['gap_brief_md']}",
                    broadcast=True,
                    msg_type="notification",
                )
            except Exception as ne:
                logger.debug(f"[GitHubRadar] Failed to notify resident: {ne}")

        return {
            "status": "gap_found" if diag["has_actionable_gap"] else "brief_only",
            "updates_count": len(updates),
            "brief_md": diag["gap_brief_md"],
            "signal": diag["signal"],
        }


github_radar = GitHubRadarService()
