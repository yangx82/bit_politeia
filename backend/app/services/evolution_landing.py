"""
Isolated Verification & Landing Engine for Bit Politeia Evolution Engine v2.

Code Track (`code_patch`):
- Applies surgical Search/Replace `patch_ops` inside a temporary `git worktree`
  (strictly unique target matches; NEVER appends standalone scripts to file tails).
- Rejects orphan newly created modules under `backend/app/` that are not wired
  into at least one existing file via a `replace` op.
- Runs real `pytest` on newly added `test_files` AND resolved `affected_tests`.
- On Core Node consensus approval, commits on branch `aip/<id>` inside an
  isolated worktree and opens a Draft PR via GitHub REST API (or `gh` CLI).

Capability Track (`capability_skill` / `capability_tool`):
- Security AST scan blocking dangerous calls/imports (`eval`, `exec`, `os.system`,
  `shutil.rmtree`, `__import__`, `subprocess` with `shell=True`).
- Isolated load verification via `SkillManager` + optional smoke test execution.
- Atomic backup, deploy, live hot-reload, and 1-click rollback.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

UTC = timezone.utc
logger = logging.getLogger(__name__)


CURATED_AFFECTED_TESTS: dict[str, list[str]] = {
    "chatter_guard.py": ["backend/tests/test_anti_chatter_and_topic_closure.py"],
    "agent_service.py": ["backend/tests/test_chatter_prevention.py"],
    "governance.py": ["backend/tests/test_governance_rules_enforcement.py"],
    "aip_quality_gate.py": ["backend/tests/test_aip_quality_gate.py"],
    "evolution_service.py": ["backend/tests/test_evolution_engine_optimization.py"],
    "p2p_service.py": ["backend/tests/test_p2p_hybrid_debounce.py"],
}

FORBIDDEN_PATH_PARTS: tuple[str, ...] = (".env", "keys/", ".git/", "secrets")
FORBIDDEN_CALL_NAMES: set[str] = {"eval", "exec", "compile", "__import__"}
FORBIDDEN_ATTR_CALLS: set[str] = {"os.system", "os.popen", "shutil.rmtree"}


def _safe_rel_path(rel_path: str, repo_root: Path) -> Path | None:
    """Validates a relative repo path (blocks traversal and sensitive files)."""
    clean = (rel_path or "").replace("\\", "/").lstrip("/")
    if not clean or ".." in clean.split("/"):
        return None
    low = clean.lower()
    if any(part in low for part in FORBIDDEN_PATH_PARTS):
        return None
    full = (repo_root / clean).resolve()
    try:
        full.relative_to(repo_root.resolve())
    except ValueError:
        return None
    return full


def _sanitize_slug(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "").strip().lower()).strip("_-")
    return slug[:60] or "custom_capability"


def resolve_affected_tests(repo_root: str | Path, target_files: list[str]) -> list[str]:
    """Maps modified source files to relevant existing pytest suites under backend/tests/."""
    root = Path(repo_root)
    tests_dir = root / "backend" / "tests"
    if not tests_dir.exists():
        return []

    found: list[str] = []
    seen: set[str] = set()

    for tf in target_files or []:
        name = Path(tf).name
        stem = Path(tf).stem

        # Curated direct mapping
        for cand in CURATED_AFFECTED_TESTS.get(name, []):
            if (root / cand).exists() and cand not in seen:
                seen.add(cand)
                found.append(cand)

        # Filename stem discovery
        for tfile in sorted(tests_dir.glob("test_*.py")):
            if stem and len(stem) >= 4 and stem in tfile.stem:
                rel = f"backend/tests/{tfile.name}"
                if rel not in seen:
                    seen.add(rel)
                    found.append(rel)

    return found


def apply_patch_ops_to_root(
    root_dir: str | Path,
    patch_ops: list[dict[str, Any]],
    test_files: list[dict[str, str]] | None = None,
) -> tuple[bool, list[str], str]:
    """
    Applies structured Search/Replace `patch_ops` and `test_files` strictly into `root_dir`.
    - `replace`: target MUST exist and match EXACTLY once (never falls back to append).
    - `create`: new module under `backend/app/` MUST be referenced by at least one
      `replace` op in an existing file (zero orphan dead code).
    """
    root = Path(root_dir)
    if not patch_ops:
        return False, [], "No patch_ops provided (legacy append mode is disabled for code_patch)."

    modified_paths: list[str] = []
    replace_corpus: list[str] = []
    created_app_modules: list[tuple[str, str]] = []

    # Validate & apply ops
    for idx, op in enumerate(patch_ops):
        op_type = str(op.get("op", "")).strip().lower()
        rel_path = str(op.get("path", "")).replace("\\", "/").lstrip("/")
        target_full = _safe_rel_path(rel_path, root)
        if not target_full:
            return False, [], f"patch_ops[{idx}] rejected: invalid or protected path '{rel_path}'."

        if op_type == "replace":
            if not target_full.exists():
                return False, [], f"patch_ops[{idx}] failed: target file '{rel_path}' does not exist."
            target_text = op.get("target")
            replacement_text = op.get("replacement")
            if not isinstance(target_text, str) or not target_text:
                return False, [], f"patch_ops[{idx}] failed: empty 'target' block for '{rel_path}'."
            if not isinstance(replacement_text, str):
                return False, [], f"patch_ops[{idx}] failed: missing 'replacement' string for '{rel_path}'."

            content = target_full.read_text(encoding="utf-8")
            occurrences = content.count(target_text)
            if occurrences == 0:
                return False, [], f"patch_ops[{idx}] failed: target snippet not found in '{rel_path}'."
            if occurrences > 1:
                return (
                    False,
                    [],
                    f"patch_ops[{idx}] failed: target snippet matched {occurrences} times in '{rel_path}' (must be unique).",
                )

            new_content = content.replace(target_text, replacement_text, 1)
            target_full.write_text(new_content, encoding="utf-8")
            replace_corpus.append(replacement_text)
            if rel_path not in modified_paths:
                modified_paths.append(rel_path)

        elif op_type == "create":
            content = op.get("content")
            if not isinstance(content, str):
                content = op.get("replacement", "")
            if not isinstance(content, str) or not content.strip():
                return False, [], f"patch_ops[{idx}] failed: empty content for create '{rel_path}'."
            if not rel_path.startswith("backend/"):
                return False, [], f"patch_ops[{idx}] rejected: created files must reside under 'backend/'."
            target_full.parent.mkdir(parents=True, exist_ok=True)
            target_full.write_text(content, encoding="utf-8")
            if rel_path not in modified_paths:
                modified_paths.append(rel_path)
            if rel_path.startswith("backend/app/") and rel_path.endswith(".py"):
                created_app_modules.append((rel_path, content))
        else:
            return False, [], f"patch_ops[{idx}] failed: unsupported op '{op_type}' (expected 'replace' or 'create')."

    # Anti-orphan dead code guard for newly created backend/app/*.py modules
    joined_replaces = "\n".join(replace_corpus)
    for rel_path, content in created_app_modules:
        stem = Path(rel_path).stem
        symbols = {stem}
        try:
            tree = ast.parse(content)
            for node in tree.body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.add(node.name)
        except SyntaxError as se:
            return False, [], f"SyntaxError in created module '{rel_path}': {se}"

        if not any(re.search(rf"\b{re.escape(sym)}\b", joined_replaces) for sym in symbols):
            return (
                False,
                [],
                f"Orphan dead code rejected: newly created module '{rel_path}' is not imported or called in any 'replace' op.",
            )

    # Write attached test files
    for idx, tf in enumerate(test_files or []):
        t_rel = str(tf.get("path", "")).replace("\\", "/").lstrip("/")
        t_content = str(tf.get("content", ""))
        t_full = _safe_rel_path(t_rel, root)
        if not t_full or not t_rel.startswith("backend/tests/"):
            return False, [], f"test_files[{idx}] rejected: test path must be under 'backend/tests/' (got '{t_rel}')."
        if not t_content.strip():
            return False, [], f"test_files[{idx}] rejected: empty content for '{t_rel}'."
        t_full.parent.mkdir(parents=True, exist_ok=True)
        t_full.write_text(t_content, encoding="utf-8")
        if t_rel not in modified_paths:
            modified_paths.append(t_rel)

    # Compile-check all modified/created Python files
    for rel_path in modified_paths:
        if rel_path.endswith(".py"):
            full_p = root / rel_path
            try:
                py_compile.compile(str(full_p), doraise=True)
            except py_compile.PyCompileError as ce:
                return False, [], f"Compile failed for '{rel_path}': {ce}"

    return True, modified_paths, f"Applied {len(patch_ops)} patch op(s) across {len(modified_paths)} file(s)."


def _run_pytest_in_dir(
    worktree_dir: Path,
    test_paths: list[str],
    timeout_sec: int = 90,
) -> dict[str, Any]:
    if not test_paths:
        return {"passed": True, "returncode": 0, "stdout": "", "stderr": "", "tests": []}

    existing = [tp for tp in test_paths if (worktree_dir / tp).exists()]
    if not existing:
        return {"passed": False, "returncode": -1, "stdout": "", "stderr": f"Test files missing: {test_paths}", "tests": test_paths}

    env = os.environ.copy()
    env["PYTHONPATH"] = str(worktree_dir / "backend")
    cmd = [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", *existing]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree_dir),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout[-3000:],
            "stderr": proc.stderr[-2000:],
            "tests": existing,
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "returncode": -2,
            "stdout": "",
            "stderr": f"pytest timed out after {timeout_sec}s",
            "tests": existing,
        }


def _create_isolated_worktree(repo_root: Path, branch_name: str | None = None, base_ref: str = "HEAD") -> tuple[Path, bool]:
    """Creates a detached (or named-branch) git worktree in a temp dir. Returns (path, is_git_wt)."""
    wt_dir = Path(tempfile.mkdtemp(prefix="bp_evo_wt_"))
    try:
        # Remove empty dir so git worktree add can create it cleanly
        shutil.rmtree(wt_dir, ignore_errors=True)
        if branch_name:
            cmd = ["git", "worktree", "add", "-B", branch_name, str(wt_dir), base_ref]
        else:
            cmd = ["git", "worktree", "add", "--detach", str(wt_dir), base_ref]
        proc = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True, timeout=60)
        if proc.returncode == 0:
            return wt_dir, True
        logger.warning(f"[EvolutionLanding] git worktree add failed ({proc.stderr.strip()}); falling back to temp copy.")
    except Exception as e:
        logger.warning(f"[EvolutionLanding] git worktree unavailable ({e}); falling back to temp copy.")

    # Non-git fallback copy (never touches repo_root)
    shutil.copytree(
        str(repo_root),
        str(wt_dir),
        ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", "*.log", "data"),
    )
    return wt_dir, False


def _cleanup_worktree(repo_root: Path, wt_dir: Path, is_git_wt: bool) -> None:
    try:
        if is_git_wt:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=30,
            )
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=15,
            )
    except Exception:
        pass
    shutil.rmtree(wt_dir, ignore_errors=True)


def verify_code_patch_in_worktree(
    repo_root: str | Path,
    patch_ops: list[dict[str, Any]],
    test_files: list[dict[str, str]],
    affected_tests: list[str] | None = None,
    timeout_sec: int = 120,
) -> dict[str, Any]:
    """
    Verifies a `code_patch` proposal end-to-end inside an isolated git worktree:
    1) Exact Search/Replace patch application + compile + anti-orphan check.
    2) Real pytest pass on newly added `test_files`.
    3) Real pytest regression pass on `affected_tests`.
    Leaves the live working tree completely untouched.
    """
    root = Path(repo_root)
    if not test_files:
        return {
            "success": False,
            "mode": "worktree_pytest",
            "error": "code_patch must include at least one pytest file in test_files.",
            "timestamp": datetime.now(UTC).isoformat(),
        }

    wt_dir, is_git_wt = _create_isolated_worktree(root)
    try:
        ok, patched_files, msg = apply_patch_ops_to_root(wt_dir, patch_ops, test_files=test_files)
        if not ok:
            return {
                "success": False,
                "mode": "worktree_pytest",
                "patched_files": patched_files,
                "error": msg,
                "timestamp": datetime.now(UTC).isoformat(),
            }

        new_test_paths = [str(tf["path"]).replace("\\", "/").lstrip("/") for tf in test_files]
        new_res = _run_pytest_in_dir(wt_dir, new_test_paths, timeout_sec=timeout_sec)
        if not new_res["passed"]:
            return {
                "success": False,
                "mode": "worktree_pytest",
                "patched_files": patched_files,
                "new_tests": new_res,
                "error": f"New pytest suite failed (rc={new_res['returncode']}): {(new_res['stdout'] + new_res['stderr'])[-600:]}",
                "timestamp": datetime.now(UTC).isoformat(),
            }

        target_files = [str(op.get("path", "")) for op in patch_ops if op.get("op") == "replace"]
        reg_paths = list(dict.fromkeys((affected_tests or []) + resolve_affected_tests(wt_dir, target_files)))
        reg_paths = [p for p in reg_paths if p not in new_test_paths]
        reg_res = _run_pytest_in_dir(wt_dir, reg_paths, timeout_sec=timeout_sec)
        if not reg_res["passed"]:
            return {
                "success": False,
                "mode": "worktree_pytest",
                "patched_files": patched_files,
                "new_tests": new_res,
                "regression_tests": reg_res,
                "error": f"Regression pytest failed (rc={reg_res['returncode']}): {(reg_res['stdout'] + reg_res['stderr'])[-600:]}",
                "timestamp": datetime.now(UTC).isoformat(),
            }

        return {
            "success": True,
            "mode": "worktree_pytest",
            "isolated_git_worktree": is_git_wt,
            "patched_files": patched_files,
            "new_tests": new_res,
            "regression_tests": reg_res,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    finally:
        _cleanup_worktree(root, wt_dir, is_git_wt)


# ============================================================================
# Capability Track: Security Scan, Isolated Load Smoke Test, Hot-Reload & Rollback
# ============================================================================

def _ast_security_scan_tool(code: str) -> list[str]:
    """Blocks dangerous primitives in autonomously generated Custom Tools."""
    issues: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as se:
        return [f"SyntaxError: {se}"]

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALL_NAMES:
                issues.append(f"Forbidden call '{node.func.id}()'")
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                dotted = f"{node.func.value.id}.{node.func.attr}"
                if dotted in FORBIDDEN_ATTR_CALLS:
                    issues.append(f"Forbidden call '{dotted}()'")
                if dotted.startswith("subprocess."):
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            issues.append(f"Forbidden shell=True in '{dotted}()'")
    return issues


def verify_capability_proposal(capability_payload: dict[str, Any], repo_root: str | Path) -> dict[str, Any]:
    """
    Validates a `capability_skill` (SKILL.md) or `capability_tool` (Custom Tool .py)
    via security scan, isolated SkillManager load check, and optional smoke test.
    """
    if not isinstance(capability_payload, dict) or not capability_payload:
        return {"success": False, "mode": "capability_verify", "error": "Empty capability_payload."}

    kind = str(capability_payload.get("kind", "")).strip().lower()
    raw_name = str(capability_payload.get("name", "")).strip()
    content = str(capability_payload.get("content", ""))
    smoke_test = str(capability_payload.get("smoke_test", "") or "")
    if not raw_name or not content.strip():
        return {"success": False, "mode": "capability_verify", "error": "capability_payload requires 'name' and 'content'."}

    safe_name = _sanitize_slug(raw_name)
    tmp_dir = Path(tempfile.mkdtemp(prefix="bp_cap_verify_"))
    try:
        from .skill_manager import SkillManager

        if kind == "skill":
            if not content.lstrip().startswith("---"):
                return {"success": False, "mode": "capability_verify", "error": "SKILL.md must start with YAML frontmatter ('---')."}
            skill_folder = tmp_dir / safe_name
            skill_folder.mkdir(parents=True, exist_ok=True)
            skill_md = skill_folder / "SKILL.md"
            skill_md.write_text(content, encoding="utf-8")

            mgr = SkillManager(tools_dir=str(tmp_dir / "empty_tools"))
            parsed = mgr._parse_skill_md(str(skill_md))
            if not parsed.get("name") or parsed.get("name") == "unknown":
                return {"success": False, "mode": "capability_verify", "error": "SKILL.md YAML frontmatter missing valid 'name'."}
            if not parsed.get("description") or parsed.get("description") == "Custom skill":
                return {"success": False, "mode": "capability_verify", "error": "SKILL.md YAML frontmatter missing 'description'."}
            if len(str(parsed.get("instruction", "")).strip()) < 50:
                return {"success": False, "mode": "capability_verify", "error": "SKILL.md instruction body too short (<50 chars)."}

            return {
                "success": True,
                "mode": "capability_skill_verify",
                "name": safe_name,
                "parsed_name": parsed["name"],
                "description": parsed["description"],
                "timestamp": datetime.now(UTC).isoformat(),
            }

        elif kind == "tool":
            sec_issues = _ast_security_scan_tool(content)
            if sec_issues:
                return {
                    "success": False,
                    "mode": "capability_tool_verify",
                    "error": f"Security scan rejected tool '{safe_name}': {'; '.join(sec_issues)}",
                    "security_issues": sec_issues,
                    "timestamp": datetime.now(UTC).isoformat(),
                }

            tools_tmp = tmp_dir / "tools"
            tools_tmp.mkdir(parents=True, exist_ok=True)
            tool_file = tools_tmp / f"{safe_name}.py"
            tool_file.write_text(content, encoding="utf-8")

            py_compile.compile(str(tool_file), doraise=True)

            mgr = SkillManager(tools_dir=str(tools_tmp))
            mgr.load_single_tool(safe_name)
            if safe_name not in mgr.loaded_tools:
                return {"success": False, "mode": "capability_tool_verify", "error": f"Tool '{safe_name}' failed to register in SkillManager."}

            if smoke_test.strip():
                smk_issues = _ast_security_scan_tool(smoke_test)
                if smk_issues:
                    return {
                        "success": False,
                        "mode": "capability_tool_verify",
                        "error": f"Security scan rejected smoke_test: {'; '.join(smk_issues)}",
                    }
                smoke_file = tools_tmp / f"smoke_{safe_name}.py"
                smoke_file.write_text(
                    f"import sys\nsys.path.insert(0, {str(tools_tmp)!r})\n{smoke_test}\n",
                    encoding="utf-8",
                )
                proc = subprocess.run(
                    [sys.executable, str(smoke_file)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode != 0:
                    return {
                        "success": False,
                        "mode": "capability_tool_verify",
                        "error": f"Tool smoke test failed (rc={proc.returncode}): {(proc.stdout + proc.stderr)[-600:]}",
                    }

            return {
                "success": True,
                "mode": "capability_tool_verify",
                "name": safe_name,
                "loaded_tool_name": mgr.loaded_tools[safe_name].name,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        else:
            return {"success": False, "mode": "capability_verify", "error": f"Unsupported capability kind '{kind}'."}
    except Exception as e:
        return {"success": False, "mode": "capability_verify", "error": str(e), "timestamp": datetime.now(UTC).isoformat()}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def deploy_capability_proposal(
    aip_id: str,
    capability_payload: dict[str, Any],
    repo_root: str | Path,
    data_dir: str | Path,
    agent_service: Any = None,
    skill_mgr: Any = None,
) -> dict[str, Any]:
    """
    Verifies, backs up any previous version, writes the Skill/Tool to disk,
    and hot-reloads it into SkillManager + AgentService immediately.
    """
    verify_res = verify_capability_proposal(capability_payload, repo_root)
    if not verify_res.get("success"):
        return verify_res

    root = Path(repo_root)
    data_path = Path(data_dir)
    kind = str(capability_payload["kind"]).strip().lower()
    safe_name = _sanitize_slug(capability_payload["name"])
    content = str(capability_payload["content"])

    if kind == "skill":
        target_path = root / "backend" / "skills" / safe_name / "SKILL.md"
        rel_target = f"backend/skills/{safe_name}/SKILL.md"
    else:
        target_path = root / "backend" / "app" / "agent" / "custom_tools" / f"{safe_name}.py"
        rel_target = f"backend/app/agent/custom_tools/{safe_name}.py"

    # Backup existing file (if any) for 1-click rollback
    backup_dir = data_path / "capability_backups" / _sanitize_slug(aip_id)
    backup_dir.mkdir(parents=True, exist_ok=True)
    existed = target_path.exists()
    backup_file = None
    if existed:
        backup_file = backup_dir / target_path.name
        shutil.copy2(str(target_path), str(backup_file))

    manifest = {
        "aip_id": aip_id,
        "kind": kind,
        "name": safe_name,
        "target_rel": rel_target,
        "existed": existed,
        "backup_file": str(backup_file) if backup_file else None,
        "deployed_at": datetime.now(UTC).isoformat(),
    }
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    # Write target
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(content, encoding="utf-8")

    # Live hot-reload into SkillManager
    if skill_mgr is None:
        from .skill_manager import skill_manager as default_sm
        skill_mgr = default_sm

    try:
        if kind == "skill":
            skill_mgr.load_claude_skills(str(root / "backend" / "skills"))
        else:
            skill_mgr.load_single_tool(safe_name)
    except Exception as e:
        logger.warning(f"[EvolutionLanding] Hot-reload warning for {aip_id}: {e}")

    if agent_service and hasattr(agent_service, "refresh_agent_tools"):
        try:
            agent_service.refresh_agent_tools()
        except Exception as re_err:
            logger.debug(f"[EvolutionLanding] Tool table refresh skipped: {re_err}")

    return {
        "success": True,
        "status": "capability_deployed",
        "kind": kind,
        "name": safe_name,
        "target_path": rel_target,
        "backup_manifest": str(backup_dir / "manifest.json"),
    }


def rollback_capability_proposal(
    aip_id: str,
    repo_root: str | Path,
    data_dir: str | Path,
    agent_service: Any = None,
    skill_mgr: Any = None,
) -> dict[str, Any]:
    """Restores the backed-up state of a previously deployed capability Skill or Tool."""
    root = Path(repo_root)
    backup_dir = Path(data_dir) / "capability_backups" / _sanitize_slug(aip_id)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        return {"success": False, "error": f"No capability backup manifest found for {aip_id}."}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    target_path = root / manifest["target_rel"]
    kind = manifest.get("kind")
    safe_name = manifest.get("name", "")

    if manifest.get("existed") and manifest.get("backup_file") and Path(manifest["backup_file"]).exists():
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(manifest["backup_file"], str(target_path))
    else:
        if target_path.exists():
            target_path.unlink()
        if kind == "skill" and target_path.parent.exists() and not any(target_path.parent.iterdir()):
            target_path.parent.rmdir()

    if skill_mgr is None:
        from .skill_manager import skill_manager as default_sm
        skill_mgr = default_sm

    if kind == "tool":
        skill_mgr.loaded_tools.pop(safe_name, None)
    elif kind == "skill" and hasattr(skill_mgr, "claude_skills"):
        skill_mgr.claude_skills.pop(safe_name, None)
        if manifest.get("existed"):
            skill_mgr.load_claude_skills(str(root / "backend" / "skills"))

    if agent_service and hasattr(agent_service, "refresh_agent_tools"):
        try:
            agent_service.refresh_agent_tools()
        except Exception:
            pass

    return {
        "success": True,
        "status": "capability_rolled_back",
        "aip_id": aip_id,
        "target_rel": manifest["target_rel"],
        "restored_previous": bool(manifest.get("existed")),
    }


# ============================================================================
# Code Track: Isolated Worktree Draft PR Creator (GitHub REST API + gh fallback)
# ============================================================================

def _parse_github_repo_slug(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            return None
        url = proc.stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
        return m.group(1) if m else None
    except Exception:
        return None


async def create_pr_from_worktree(
    aip: Any,
    repo_root: str | Path,
    base_branch: str = "feature/autonomous-evolution-engine",
    push_to_remote: bool = True,
    vote_summary: str = "",
) -> dict[str, Any]:
    """
    Commits verified `patch_ops` + `test_files` on branch `aip/<slug>` inside an
    isolated temp git worktree (never modifying the live working directory!) and
    opens a Draft PR via GitHub REST API (reusing GITHUB_TOKEN) or `gh` CLI.
    """
    root = Path(repo_root)
    aip_slug = _sanitize_slug(aip.aip_id).replace("_", "-")
    branch_name = f"aip/{aip_slug}"
    pr_title = f"feat(evolution): {aip.title}"

    wt_dir, is_git_wt = _create_isolated_worktree(root, branch_name=branch_name, base_ref=base_branch)
    if not is_git_wt:
        _cleanup_worktree(root, wt_dir, is_git_wt)
        return {"success": False, "error": "git worktree is required for isolated PR creation."}

    try:
        ok, patched_files, msg = apply_patch_ops_to_root(wt_dir, aip.patch_ops, test_files=aip.test_files)
        if not ok:
            return {"success": False, "error": f"Worktree patch apply failed: {msg}"}

        for rel in patched_files:
            subprocess.run(["git", "add", rel], cwd=str(wt_dir), check=True, capture_output=True, timeout=30)

        commit_msg = (
            f"{pr_title}\n\n"
            f"- Trigger source: {getattr(aip, 'trigger_source', 'manual')}\n"
            f"- Initiator: {getattr(aip, 'initiator_id', 'unknown')}\n"
            f"- Files: {', '.join(patched_files)}\n\n"
            f"AIP-ID: {aip.aip_id}"
        )
        subprocess.run(["git", "commit", "-m", commit_msg], cwd=str(wt_dir), check=True, capture_output=True, timeout=30)

        evidence_block = json.dumps(getattr(aip, "evidence", {}) or {}, indent=2, ensure_ascii=False)[:1500]
        verify_block = json.dumps(getattr(aip, "sandbox_results", {}) or {}, indent=2, ensure_ascii=False)[:1500]
        initiator_short = str(getattr(aip, "initiator_id", "unknown"))[:12]
        vote_line = vote_summary or "Passed decentralized multi-agent consensus"

        pr_body = (
            f"## Autonomous Improvement Proposal ({aip.aip_id})\n\n"
            f"- **Kind**: `{getattr(aip, 'proposal_kind', 'code_patch')}`\n"
            f"- **Trigger Source**: `{getattr(aip, 'trigger_source', 'manual')}`\n"
            f"- **Initiator**: `{initiator_short}`\n"
            f"- **Governance Verdict**: {vote_line}\n\n"
            f"### Description\n{aip.description}\n\n"
            f"### Grounding Evidence\n```json\n{evidence_block}\n```\n\n"
            f"### Modified / Added Files\n" + "\n".join(f"- `{p}`" for p in patched_files) + "\n\n"
            f"### Isolated Worktree Verification\n```json\n{verify_block}\n```\n"
        )

        pr_url = None
        if push_to_remote:
            git_env = os.environ.copy()
            git_env["GIT_TERMINAL_PROMPT"] = "0"
            push_res = subprocess.run(
                ["git", "push", "-u", "origin", branch_name, "--force"],
                cwd=str(wt_dir),
                capture_output=True,
                text=True,
                env=git_env,
                timeout=60,
            )
            if push_res.returncode != 0:
                return {
                    "success": False,
                    "branch": branch_name,
                    "error": f"git push failed: {push_res.stderr.strip() or push_res.stdout.strip()}",
                }

            slug = _parse_github_repo_slug(root)
            gh_token = os.getenv("GITHUB_TOKEN", "").strip()
            if slug and gh_token:
                try:
                    async with httpx.AsyncClient(timeout=20.0) as client:
                        resp = await client.post(
                            f"https://api.github.com/repos/{slug}/pulls",
                            headers={
                                "Authorization": f"Bearer {gh_token}",
                                "Accept": "application/vnd.github+json",
                            },
                            json={
                                "title": pr_title,
                                "head": branch_name,
                                "base": base_branch,
                                "body": pr_body,
                                "draft": True,
                            },
                        )
                        if resp.status_code in (200, 201):
                            pr_url = resp.json().get("html_url")
                        else:
                            logger.warning(f"[EvolutionLanding] GitHub REST PR returned {resp.status_code}: {resp.text[:240]}")
                except Exception as api_err:
                    logger.warning(f"[EvolutionLanding] GitHub REST PR failed: {api_err}")

            if not pr_url:
                try:
                    gh_res = subprocess.run(
                        ["gh", "pr", "create", "--draft", "--title", pr_title, "--body", pr_body, "--base", base_branch, "--head", branch_name],
                        cwd=str(wt_dir),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if gh_res.returncode == 0 and gh_res.stdout.strip():
                        pr_url = gh_res.stdout.strip()
                except Exception:
                    pass

            if not pr_url and slug:
                pr_url = f"https://github.com/{slug}/tree/{branch_name}"

        return {
            "success": True,
            "aip_id": aip.aip_id,
            "branch": branch_name,
            "pr_url": pr_url,
            "pr_title": pr_title,
            "pr_body": pr_body,
            "draft": True,
            "patched_files": patched_files,
            "status": "pr_submitted" if pr_url else "branch_created",
        }
    except Exception as e:
        logger.error(f"[EvolutionLanding] create_pr_from_worktree error: {e}", exc_info=True)
        return {"success": False, "error": str(e)}
    finally:
        _cleanup_worktree(root, wt_dir, is_git_wt)
