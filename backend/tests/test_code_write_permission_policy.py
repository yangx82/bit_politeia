# -*- coding: utf-8 -*-
"""
Test Suite: Code Write Permission Policy, Hardened Config & GitHub FF-Sync
==========================================================================
100% offline and deterministic: mocks subprocess for git commands and uses
tmp_path for all filesystem / community_rules.json mutations (never mutates
the live repository or backend/app/agent/protocol/community_rules.json).
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

import app.agent.tools as tools_mod
import app.agent.tools_fs as tools_fs_mod
import app.services.community_config as cc_mod
from app.agent.capability_policy import (
    CodeWritePolicy,
    ExecutionOrigin,
    check_file_write_allowed,
    evaluate_tool_access,
    format_blocked_message,
    get_code_write_policy,
    get_current_origin,
    is_workspace_writable_path,
    reset_current_origin,
    set_current_origin,
)
from app.agent.context import ContextBuilder
from app.agent.prompts import AGENT_SYSTEM_PROMPT
from app.agent.tools import (
    AGENT_TOOLS,
    pull_github_updates,
    repair_code,
    submit_code_fix,
    update_system_parameter,
)
from app.agent.tools_exec import _guard_protected_write_command, execute_shell_command
from app.agent.tools_meta import create_tool
from app.services.agent_service import agent_service
from app.services.community_config import community_config


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated_rules_file(tmp_path, monkeypatch):
    """Redirect community_config to a temp copy of rules JSON and restore on teardown."""
    orig_rules = copy.deepcopy(community_config.rules)
    orig_mtime = community_config._last_mtime_ns
    orig_size = community_config._last_size
    orig_err = community_config.last_error

    rules_file = tmp_path / "community_rules.json"
    seed = {
        "version": "1.2",
        "last_updated": "2026-01-01",
        "basic_rules": [
            {
                "id": "basic_1",
                "title": "民主平等原则",
                "description": "所有成员享有平等投票权。",
                "immutable": True,
            }
        ],
        "general_rules": [
            {
                "id": "general_1",
                "title": "群组规模",
                "description": "初始群组上限为10人。",
                "immutable": False,
                "amendable": True,
            }
        ],
        "organization": {
            "max_levels": 11,
            "merger_threshold": 5,
            "split_threshold": 15,
            "group_size": {"min": 3, "max": 10, "optimal_min": 5, "optimal_max": 8},
        },
        "election": {
            "quorum_ratio": 0.5,
            "win_ratio": 0.6,
            "term_months": 6,
            "host_fallback": "oldest_member",
            "proposer_implicit_approve": True,
            "quorum_denominator": "effective_voters",
        },
        "core_nodes": {
            "selection_ratios": [{"range": [1, 10], "count": 1}],
        },
    }
    rules_file.write_text(json.dumps(seed, indent=4, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(cc_mod, "RULES_FILE_PATH", str(rules_file))
    assert community_config.load_rules() is True

    yield rules_file

    community_config.rules = orig_rules
    community_config._last_mtime_ns = orig_mtime
    community_config._last_size = orig_size
    community_config.last_error = orig_err


# ---------------------------------------------------------------------------
# 1. Policy Env Parsing & Origin Matrix
# ---------------------------------------------------------------------------

def test_code_write_policy_env_fail_closed(monkeypatch):
    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)
    assert get_code_write_policy() == CodeWritePolicy.READONLY

    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "readonly")
    assert get_code_write_policy() == CodeWritePolicy.READONLY

    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "resident_only")
    assert get_code_write_policy() == CodeWritePolicy.RESIDENT_ONLY

    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "  RESIDENT_ONLY  ")
    assert get_code_write_policy() == CodeWritePolicy.RESIDENT_ONLY

    for bad_val in ("", "allow_all", "true", "1", "write", "p2p_allowed"):
        monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", bad_val)
        assert get_code_write_policy() == CodeWritePolicy.READONLY, f"Must fail closed on {bad_val!r}"


def test_origin_contextvar_default_and_reset():
    assert get_current_origin() == ExecutionOrigin.SYSTEM_INTERNAL
    tok = set_current_origin(ExecutionOrigin.RESIDENT)
    try:
        assert get_current_origin() == ExecutionOrigin.RESIDENT
    finally:
        reset_current_origin(tok)
    assert get_current_origin() == ExecutionOrigin.SYSTEM_INTERNAL


def test_origin_and_policy_write_matrix(monkeypatch):
    ws_path = "data/resident/draft.py"
    code_path = "backend/app/services/agent_service.py"

    # Default readonly
    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)
    assert check_file_write_allowed(ws_path, ExecutionOrigin.RESIDENT)[0] is True
    assert check_file_write_allowed(code_path, ExecutionOrigin.RESIDENT) == (False, "code_write_policy_readonly")
    assert check_file_write_allowed(ws_path, ExecutionOrigin.SYSTEM_INTERNAL)[0] is True
    assert check_file_write_allowed(code_path, ExecutionOrigin.SYSTEM_INTERNAL) == (
        False,
        "system_internal_workspace_only",
    )
    assert check_file_write_allowed(ws_path, ExecutionOrigin.P2P_PEER) == (False, "p2p_write_forbidden")
    assert check_file_write_allowed(code_path, ExecutionOrigin.P2P_PEER) == (False, "p2p_write_forbidden")

    # resident_only
    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "resident_only")
    assert check_file_write_allowed(code_path, ExecutionOrigin.RESIDENT) == (True, "allowed_resident_only")
    assert check_file_write_allowed(code_path, ExecutionOrigin.SYSTEM_INTERNAL) == (
        False,
        "system_internal_workspace_only",
    )
    assert check_file_write_allowed(ws_path, ExecutionOrigin.P2P_PEER) == (False, "p2p_write_forbidden")
    assert check_file_write_allowed(code_path, ExecutionOrigin.P2P_PEER) == (False, "p2p_write_forbidden")


# ---------------------------------------------------------------------------
# 2. Workspace Allowlist vs Protected Paths
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "writable_path",
    [
        "data/resident/analysis.py",
        "backend/data/resident/out.txt",
        "data/downloads/paper.pdf",
        "backend/data/downloads/file.csv",
        "backend/memory/MEMORY.md",
        os.path.join(tempfile.gettempdir(), "agent_sandbox_test123", "run.py"),
    ],
)
def test_workspace_allowlist_permits_safe_paths(writable_path):
    assert is_workspace_writable_path(writable_path) is True


@pytest.mark.parametrize(
    "protected_path",
    [
        "backend/app/agent/pipeline.py",
        "frontend_web/src/App.jsx",
        "bootstrap_server/main.py",
        "docs/Bit_Politeia_proposal_rule.md",
        "backend/data/governance_store.json",
        "backend/app/agent/protocol/community_rules.json",
        ".git/config",
        "data/resident/.git/HEAD",
        "data/resident/.env",
        "data/resident/id_rsa",
        "data/resident/a\x00b.txt",
    ],
)
def test_workspace_allowlist_blocks_protected_and_sensitive_paths(protected_path):
    assert is_workspace_writable_path(protected_path) is False


def test_symlink_escape_from_workspace_blocked(monkeypatch):
    repo_root = Path(__file__).resolve().parents[2]
    escaped_target = str((repo_root / "backend" / "app" / "main.py").resolve())
    orig_realpath = os.path.realpath

    def fake_realpath(p, *args, **kwargs):
        if "escape_link.py" in str(p):
            return escaped_target
        return orig_realpath(p, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    assert is_workspace_writable_path("data/resident/escape_link.py") is False
    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)
    allowed, reason = check_file_write_allowed("data/resident/escape_link.py", ExecutionOrigin.RESIDENT)
    assert allowed is False and reason == "code_write_policy_readonly"


# ---------------------------------------------------------------------------
# 3. Closed P2P Leaks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "tool_name",
    [
        "update_system_parameter",
        "copy_files",
        "move_files",
        "create_tool",
        "delegate_coding_task",
        "submit_code_fix",
        "repair_code",
    ],
)
def test_p2p_leaks_closed_even_in_resident_only_mode(monkeypatch, tool_name):
    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "resident_only")
    decision = evaluate_tool_access(ExecutionOrigin.P2P_PEER, tool_name, {"path": "data/resident/a.txt"})
    assert decision.allowed is False
    msg = format_blocked_message(decision)
    assert "[PolicyBlocked]" in msg
    assert "pull_github_updates" in msg
    assert "Do NOT repeatedly ask" in msg


# ---------------------------------------------------------------------------
# 4. pull_github_updates (Mocked Subprocess — Zero Live Git Mutation)
# ---------------------------------------------------------------------------

def test_pull_github_updates_allowed_all_origins_and_registered(monkeypatch):
    tool_names = {getattr(t, "name", getattr(t, "__name__", "")) for t in AGENT_TOOLS}
    assert "pull_github_updates" in tool_names

    for policy in ("readonly", "resident_only"):
        monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", policy)
        for origin in (ExecutionOrigin.P2P_PEER, ExecutionOrigin.SYSTEM_INTERNAL, ExecutionOrigin.RESIDENT):
            dec = evaluate_tool_access(origin, "pull_github_updates", {"branch": "main"})
            assert dec.allowed is True, f"pull_github_updates should be allowed for {origin} in {policy}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_branch",
    [
        "--upload-pack=evil",
        "../evil",
        "-f",
        "main..dev",
        "foo.lock",
        "/leading",
        "trailing/",
        "a//b",
        "main;whoami",
    ],
)
async def test_pull_github_updates_rejects_malicious_branches(monkeypatch, bad_branch):
    spy = MagicMock()
    monkeypatch.setattr(tools_mod.subprocess, "run", spy)
    res = await pull_github_updates.ainvoke({"branch": bad_branch})
    assert res.startswith("Error:")
    spy.assert_not_called()


@pytest.mark.asyncio
async def test_pull_github_updates_rejects_detached_head(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert kwargs.get("shell") is False
        assert cmd == ["git", "rev-parse", "--abbrev-ref", "HEAD"]
        return subprocess.CompletedProcess(cmd, 0, stdout="HEAD\n", stderr="")

    monkeypatch.setattr(tools_mod.subprocess, "run", fake_run)
    res = await pull_github_updates.ainvoke({})
    assert res.startswith("Error:") and "HEAD" in res


@pytest.mark.asyncio
async def test_pull_github_updates_ff_only_hardcoded_origin_shell_false(monkeypatch):
    calls: list[tuple[list[str], dict]] = []

    def fake_run_updated(cmd, **kwargs):
        calls.append((cmd, kwargs))
        assert kwargs.get("shell") is False
        if cmd == ["git", "rev-parse", "--short", "HEAD"]:
            sha = "1111aaa\n" if sum(1 for c, _ in calls if c == cmd) == 1 else "2222bbb\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=sha, stderr="")
        if cmd == ["git", "pull", "--ff-only", "origin", "main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Updating 1111aaa..2222bbb\n", stderr="")
        if cmd == ["git", "diff", "--stat", "1111aaa..2222bbb"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=" backend/app/main.py | 2 +-\n", stderr="")
        raise AssertionError(f"Unexpected git command: {cmd}")

    monkeypatch.setattr(tools_mod.subprocess, "run", fake_run_updated)
    res = await pull_github_updates.ainvoke({"branch": "main"})
    assert "Updated main: 1111aaa -> 2222bbb" in res
    assert "backend/app/main.py" in res
    pull_cmds = [c for c, _ in calls if len(c) >= 2 and c[1] == "pull"]
    assert pull_cmds == [["git", "pull", "--ff-only", "origin", "main"]]

    # Already up to date case
    def fake_run_noop(cmd, **kwargs):
        assert kwargs.get("shell") is False
        if cmd == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dev\n", stderr="")
        if cmd == ["git", "rev-parse", "--short", "HEAD"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="3333ccc\n", stderr="")
        if cmd == ["git", "pull", "--ff-only", "origin", "dev"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Already up to date.\n", stderr="")
        raise AssertionError(f"Unexpected git command: {cmd}")

    monkeypatch.setattr(tools_mod.subprocess, "run", fake_run_noop)
    res_noop = await pull_github_updates.ainvoke({})
    assert res_noop == "Already up to date on dev (3333ccc)."


# ---------------------------------------------------------------------------
# 5. Defense-in-Depth Direct Tool Calls (Outside ExecuteStage)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tools_fs_defense_in_depth_and_sensitive_order(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_fs_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)

    ws_file = tmp_path / "data" / "resident" / "note.txt"
    app_file = tmp_path / "backend" / "app" / "x.py"
    app_file.parent.mkdir(parents=True, exist_ok=True)
    app_file.write_text("orig = 1\n", encoding="utf-8")

    # RESIDENT in readonly: workspace allowed, protected blocked
    tok = set_current_origin(ExecutionOrigin.RESIDENT)
    try:
        ok_w = await tools_fs_mod.write_file.ainvoke({"path": str(ws_file), "content": "hello"})
        assert "Successfully wrote" in ok_w
        deny_w = await tools_fs_mod.write_file.ainvoke({"path": str(app_file), "content": "bad"})
        assert "code_write_policy_readonly" in deny_w
        deny_e = await tools_fs_mod.edit_file.ainvoke(
            {"path": str(app_file), "old_text": "orig = 1", "new_text": "orig = 2"}
        )
        assert "code_write_policy_readonly" in deny_e
        assert app_file.read_text(encoding="utf-8") == "orig = 1\n"

        # copy_files checks sensitive files in source dir BEFORE write-policy check
        sens_dir = tmp_path / "src_with_secret"
        sens_dir.mkdir()
        (sens_dir / ".env").write_text("SECRET=1\n", encoding="utf-8")
        copy_res = await tools_fs_mod.copy_files.ainvoke(
            {"source": str(sens_dir), "destination": str(tmp_path / "backend" / "app" / "copied")}
        )
        assert "sensitive file blocked" in copy_res.lower()
        move_res = await tools_fs_mod.move_files.ainvoke(
            {"source": str(sens_dir), "destination": str(tmp_path / "backend" / "app" / "moved")}
        )
        assert "sensitive file blocked" in move_res.lower()

        # resident_only allows RESIDENT to edit backend/app/x.py
        monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "resident_only")
        ok_e = await tools_fs_mod.edit_file.ainvoke(
            {"path": str(app_file), "old_text": "orig = 1", "new_text": "orig = 2"}
        )
        assert "Successfully edited" in ok_e
    finally:
        reset_current_origin(tok)

    # SYSTEM_INTERNAL (default origin, e.g. coding subagent) still blocked even in resident_only
    tok_sys = set_current_origin(ExecutionOrigin.SYSTEM_INTERNAL)
    try:
        sys_deny = await tools_fs_mod.write_file.ainvoke({"path": str(app_file), "content": "x"})
        assert "system_internal_workspace_only" in sys_deny
    finally:
        reset_current_origin(tok_sys)

    # P2P_PEER blocked even on workspace
    tok_p2p = set_current_origin(ExecutionOrigin.P2P_PEER)
    try:
        p2p_deny = await tools_fs_mod.write_file.ainvoke({"path": str(ws_file), "content": "x"})
        assert "p2p_write_forbidden" in p2p_deny
    finally:
        reset_current_origin(tok_p2p)


@pytest.mark.asyncio
async def test_meta_and_code_fix_tools_defense_in_depth(monkeypatch):
    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)
    monkeypatch.setenv("ENABLE_SELF_HEALING", "true")

    # RESIDENT in readonly -> all 3 blocked
    tok = set_current_origin(ExecutionOrigin.RESIDENT)
    try:
        res_ct = create_tool.invoke(
            {"tool_name": "demo_t", "description": "demo", "python_code": "def execute(x): return x"}
        )
        assert "[PolicyBlocked]" in res_ct and "code_write_policy_readonly" in res_ct

        res_fix = await submit_code_fix.ainvoke(
            {"file_path": "backend/app/x.py", "new_content": "pass", "explanation": "test"}
        )
        assert "[PolicyBlocked]" in res_fix and "code_write_policy_readonly" in res_fix

        res_rep = await repair_code.ainvoke({"issue_description": "test bug"})
        assert "[PolicyBlocked]" in res_rep and "code_write_policy_readonly" in res_rep
    finally:
        reset_current_origin(tok)

    # SYSTEM_INTERNAL even in resident_only -> blocked
    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "resident_only")
    tok_sys = set_current_origin(ExecutionOrigin.SYSTEM_INTERNAL)
    try:
        assert "[PolicyBlocked]" in create_tool.invoke(
            {"tool_name": "demo_t", "description": "demo", "python_code": "def execute(x): return x"}
        )
        assert "[PolicyBlocked]" in await submit_code_fix.ainvoke(
            {"file_path": "backend/app/x.py", "new_content": "pass", "explanation": "test"}
        )
        assert "[PolicyBlocked]" in await repair_code.ainvoke({"issue_description": "test bug"})
    finally:
        reset_current_origin(tok_sys)

    # execute_shell_command direct P2P block
    tok_p2p = set_current_origin(ExecutionOrigin.P2P_PEER)
    try:
        res_sh = execute_shell_command.invoke({"command": "echo hi"})
        assert "[PolicyBlocked]" in res_sh
    finally:
        reset_current_origin(tok_p2p)

    # Autonomous repair subagent skips immediately in readonly
    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)
    assert await agent_service._run_autonomous_repair_subagent("boom") is None


# ---------------------------------------------------------------------------
# 6. tools_exec._guard_protected_write_command
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "blocked_cmd",
    [
        "sed -i 's/foo/bar/' backend/app/main.py",
        "echo x > backend/app/x.py",
        'python -c "open(\'backend/app/x.py\',\'w\').write(\'x\')"',
        'python -c "from pathlib import Path; Path(\'backend/app/x.py\').write_text(\'x\')"',
        "git apply fix.patch",
        "git reset --hard",
        "git clean -fd",
        "git checkout -- backend/app/main.py",
        "cp data/resident/a.py backend/app/y.py",
        "mv data/resident/a.py backend/app/y.py",
        "echo note | tee docs/a.md",
        "rm backend/app/main.py",
        "touch backend/data/governance_store.json",
        "echo ok & cp data/resident/a.py backend/app/y.py",
    ],
)
def test_guard_protected_write_command_blocks_mutations(blocked_cmd):
    err = _guard_protected_write_command(blocked_cmd)
    assert err is not None and err.startswith("Error:"), f"Expected block for: {blocked_cmd!r}"


@pytest.mark.parametrize(
    "allowed_cmd",
    [
        "pytest",
        "git log -n 5",
        "git diff",
        "git pull --ff-only",
        "python data/resident/s.py",
        "echo ok > data/resident/out.txt",
        "pytest 2>&1",
        "echo ok >/dev/null",
        "echo ok > NUL",
        'python -c "from pathlib import Path; Path(\'data/resident/ok.txt\').write_text(\'hello\')"',
    ],
)
def test_guard_protected_write_command_allows_safe_commands(allowed_cmd):
    assert _guard_protected_write_command(allowed_cmd) is None, f"False positive on: {allowed_cmd!r}"


# ---------------------------------------------------------------------------
# 7. community_config Hardening & update_system_parameter Tool
# ---------------------------------------------------------------------------

def test_community_config_locks_allowlist_utf8_and_external_reload(isolated_rules_file):
    rules_file = isolated_rules_file

    # Immutable paths locked
    for locked_path in ("basic_rules", "basic_rules.0.title", "version", "last_updated"):
        assert community_config.update_parameter(locked_path, "hacked") is False
        assert community_config.last_error

    # Unknown / probe keys rejected
    assert community_config.update_parameter("probe_bp_hot_reload_1227", "1") is False
    assert "probe_bp_hot_reload_1227" not in community_config.rules

    # Invalid types rejected without mutating rules
    assert community_config.update_parameter("organization.group_size.max", True) is False
    assert community_config.update_parameter("election.quorum_ratio", 1.5) is False
    assert community_config.update_parameter(
        "general_rules", {"id": "basic_99", "title": "bad", "description": "bad"}
    ) is False
    assert community_config.rules["organization"]["group_size"]["max"] == 10

    # Simulate external disk edit (must be preserved by reload_if_changed on next update)
    on_disk = json.loads(rules_file.read_text(encoding="utf-8"))
    on_disk["general_rules"].append(
        {
            "id": "general_2",
            "title": "外部编辑规则",
            "description": "手动写入磁盘的中文规则",
            "immutable": False,
            "amendable": True,
        }
    )
    rules_file.write_text(json.dumps(on_disk, indent=4, ensure_ascii=False), encoding="utf-8")

    # Now update an allowlisted key via update_parameter
    assert community_config.update_parameter("organization.max_levels", 9) is True

    raw_text = rules_file.read_text(encoding="utf-8")
    # Native UTF-8 Chinese preserved (no \uXXXX escaping)
    assert "外部编辑规则" in raw_text
    assert "民主平等原则" in raw_text
    assert "\\u6c11\\u4e3b" not in raw_text

    saved = json.loads(raw_text)
    assert saved["organization"]["max_levels"] == 9
    assert any(r["id"] == "general_2" for r in saved["general_rules"])
    assert saved["last_updated"] == datetime.now().strftime("%Y-%m-%d")


@pytest.mark.asyncio
async def test_update_system_parameter_origin_and_proposal_gating(isolated_rules_file, monkeypatch):
    # P2P_PEER always denied
    tok_p2p = set_current_origin(ExecutionOrigin.P2P_PEER)
    try:
        res_p2p = await update_system_parameter.ainvoke(
            {"parameter_path": "organization.max_levels", "value": "8"}
        )
        assert "[PolicyBlocked]" in res_p2p
    finally:
        reset_current_origin(tok_p2p)

    # SYSTEM_INTERNAL requires a passed proposal_id
    fake_gov = SimpleNamespace(
        proposals={
            "prop_passed": SimpleNamespace(status="passed"),
            "prop_pending": SimpleNamespace(status="voting"),
        },
        elections={},
    )
    monkeypatch.setattr(agent_service, "governance_manager", fake_gov)

    tok_sys = set_current_origin(ExecutionOrigin.SYSTEM_INTERNAL)
    try:
        res_no_pid = await update_system_parameter.ainvoke(
            {"parameter_path": "organization.max_levels", "value": "8"}
        )
        assert "require" in res_no_pid.lower() and "proposal_id" in res_no_pid

        res_pending = await update_system_parameter.ainvoke(
            {"parameter_path": "organization.max_levels", "value": "8", "proposal_id": "prop_pending"}
        )
        assert "rejected" in res_pending.lower()

        res_ok = await update_system_parameter.ainvoke(
            {"parameter_path": "organization.max_levels", "value": "8", "proposal_id": "prop_passed"}
        )
        assert "Successfully updated" in res_ok
        assert community_config.rules["organization"]["max_levels"] == 8
    finally:
        reset_current_origin(tok_sys)

    # RESIDENT allowed directly on allowlisted key, rejected on probe key
    tok_res = set_current_origin(ExecutionOrigin.RESIDENT)
    try:
        res_ok = await update_system_parameter.ainvoke(
            {"parameter_path": "organization.group_size.max", "value": "12"}
        )
        assert "Successfully updated" in res_ok
        res_probe = await update_system_parameter.ainvoke(
            {"parameter_path": "probe_bp_hot_reload_1227", "value": "1"}
        )
        assert "Failed to update" in res_probe
    finally:
        reset_current_origin(tok_res)


# ---------------------------------------------------------------------------
# 8. Dynamic System Prompt Policy Injection
# ---------------------------------------------------------------------------

def test_build_system_prompt_reflects_policy_and_origin(monkeypatch):
    cb = ContextBuilder()

    # Static prompt no longer claims unconditional full source-code write access
    assert "FULL ACCESS to the local file system, including YOUR OWN SOURCE CODE" not in AGENT_SYSTEM_PROMPT
    assert "YOU HAVE ABSOLUTE PERMISSION" not in AGENT_SYSTEM_PROMPT

    monkeypatch.delenv("AGENT_CODE_WRITE_POLICY", raising=False)
    head_res_ro, _, _ = cb.build_system_prompt(channel="resident")
    assert "# RUNTIME PERMISSION POLICY" in head_res_ro
    assert "`readonly`" in head_res_ro
    assert "`resident`" in head_res_ro
    assert "data/resident/" in head_res_ro
    assert "pull_github_updates" in head_res_ro

    monkeypatch.setenv("AGENT_CODE_WRITE_POLICY", "resident_only")
    head_res_rw, _, _ = cb.build_system_prompt(channel="resident")
    assert "`resident_only`" in head_res_rw
    assert "Resident-Only Mode Directive" in head_res_rw

    head_p2p, _, _ = cb.build_system_prompt(channel="p2p")
    assert "`p2p_peer`" in head_p2p
    assert "pull_github_updates" in head_p2p
    assert "Do NOT repeatedly ask the resident" in head_p2p
