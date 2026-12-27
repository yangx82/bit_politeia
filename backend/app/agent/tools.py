import json
import logging
import os

try:
    from langchain_core.tools import tool
except ImportError:
    def tool(func):
        return func

from pathlib import Path
import re
import subprocess
import asyncio

from ..services.p2p_service import p2p_service
from .capability_policy import (
    CodeWritePolicy,
    ExecutionOrigin,
    PolicyDecision,
    format_blocked_message,
    get_code_write_policy,
    get_current_origin,
)

logger = logging.getLogger(__name__)

_GIT_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def _check_code_write_tool_allowed(tool_name: str) -> str | None:
    """Defense-in-depth policy gate for code-mutating tools."""
    origin = get_current_origin()
    policy = get_code_write_policy()
    if origin == ExecutionOrigin.RESIDENT and policy == CodeWritePolicy.RESIDENT_ONLY:
        return None
    if origin == ExecutionOrigin.RESIDENT:
        reason = "code_write_policy_readonly"
    elif origin == ExecutionOrigin.SYSTEM_INTERNAL:
        reason = "system_internal_code_write_forbidden"
    else:
        reason = f"blocked_high_risk_tool:{tool_name}"
    return format_blocked_message(
        PolicyDecision(allowed=False, origin=origin, tool_name=tool_name, reason=reason)
    )


def _validate_git_branch(branch: str) -> tuple[bool, str]:
    """Validate a git branch name strictly to prevent flag/ref injection."""
    b = branch.strip()
    if not b:
        return False, "Branch name cannot be empty."
    if b.startswith("-") or b.startswith("/") or b.endswith("/"):
        return False, f"Invalid branch name '{b}'."
    if ".." in b or "//" in b or b.endswith(".lock"):
        return False, f"Invalid branch name '{b}'."
    if not _GIT_BRANCH_RE.match(b):
        return False, f"Invalid characters in branch name '{b}'."
    return True, b


def _run_git_pull_ff_only(branch: str | None = None) -> str:
    """Execute a safe fast-forward git pull from hardcoded origin with shell=False."""
    repo_root = Path(__file__).resolve().parents[3]
    remote = "origin"

    def _git(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )

    if branch is not None and branch.strip():
        ok, res = _validate_git_branch(branch)
        if not ok:
            return f"Error: {res}"
        target_branch = res
    else:
        head_proc = _git("rev-parse", "--abbrev-ref", "HEAD")
        current = (head_proc.stdout or "").strip()
        if head_proc.returncode != 0 or not current or current == "HEAD":
            detail = (head_proc.stderr or head_proc.stdout or "detached HEAD").strip()
            return f"Error: Cannot determine current branch ({detail})."
        target_branch = current

    before_proc = _git("rev-parse", "--short", "HEAD")
    if before_proc.returncode != 0:
        detail = (before_proc.stderr or before_proc.stdout or "failed").strip()
        return f"Error: Failed to read current HEAD commit ({detail})."
    before_sha = (before_proc.stdout or "").strip()

    pull_proc = _git("pull", "--ff-only", remote, target_branch, timeout=60)
    if pull_proc.returncode != 0:
        detail = (pull_proc.stderr or pull_proc.stdout or "git pull failed").strip()
        return f"Error: Fast-forward pull from {remote}/{target_branch} failed: {detail}"

    after_proc = _git("rev-parse", "--short", "HEAD")
    after_sha = (after_proc.stdout or "").strip() if after_proc.returncode == 0 else before_sha
    if before_sha == after_sha:
        return f"Already up to date on {target_branch} ({after_sha})."

    diff_proc = _git("diff", "--stat", f"{before_sha}..{after_sha}")
    diff_stat = (diff_proc.stdout or "").strip() if diff_proc.returncode == 0 else ""
    summary = f"Updated {target_branch}: {before_sha} -> {after_sha}"
    if diff_stat:
        summary += f"\n{diff_stat}"
    return summary


@tool
async def pull_github_updates(branch: str | None = None) -> str:
    """
    Safely pull fast-forward updates from GitHub (origin) without exposing arbitrary shell access.

    Args:
        branch: Optional branch name to pull from origin. Defaults to the current checked-out branch.
    """
    try:
        return await asyncio.to_thread(_run_git_pull_ff_only, branch)
    except subprocess.TimeoutExpired:
        return "Error: git pull timed out after 60 seconds."
    except Exception as e:
        return f"Error pulling GitHub updates: {e!s}"


def _verify_passed_proposal(proposal_id: str) -> tuple[bool, str]:
    """Verify that proposal_id/election_id refers to a passed governance proposal."""
    try:
        from app.services.agent_service import agent_service
    except (ImportError, ModuleNotFoundError):
        from backend.app.services.agent_service import agent_service

    gov = getattr(agent_service, "governance_manager", None)
    if gov is None:
        return False, "governance_manager unavailable"

    # Check direct proposal record first
    proposals = getattr(gov, "proposals", None)
    if isinstance(proposals, dict) and proposal_id in proposals:
        prop = proposals[proposal_id]
        prop_status = str(getattr(prop, "status", prop.get("status") if isinstance(prop, dict) else "")).lower()
        if prop_status == "passed":
            return True, ""

    # Locate matching election record across GovernanceManager or test stubs
    election = None
    get_election = getattr(gov, "get_election", None)
    if callable(get_election):
        election = get_election(proposal_id)

    if election is None:
        for attr in ("elections", "finished_elections", "active_elections"):
            mapping = getattr(gov, attr, None)
            if not isinstance(mapping, dict):
                continue
            if proposal_id in mapping:
                election = mapping[proposal_id]
                break
            for item in mapping.values():
                item_pid = item.get("proposal_id") if isinstance(item, dict) else getattr(item, "proposal_id", None)
                item_eid = item.get("election_id") if isinstance(item, dict) else getattr(item, "election_id", None)
                if item_pid == proposal_id or item_eid == proposal_id:
                    election = item
                    break
            if election is not None:
                break

    if election is None:
        if isinstance(proposals, dict) and proposal_id in proposals:
            prop = proposals[proposal_id]
            prop_status = str(getattr(prop, "status", prop.get("status") if isinstance(prop, dict) else "")).lower()
            return False, f"proposal '{proposal_id}' is not passed (status={prop_status or 'unknown'})"
        return False, f"proposal/election '{proposal_id}' not found"

    if isinstance(election, dict):
        status = str(election.get("status", "")).lower()
        outcome = election.get("result") or election.get("outcome")
    else:
        status = str(getattr(election, "status", "")).lower()
        outcome = getattr(election, "result", None) or getattr(election, "outcome", None)

    if status in ("passed", "early_passed"):
        return True, ""
    if status in ("finished", "completed"):
        if isinstance(outcome, dict):
            if outcome.get("passed") is True or outcome.get("early_passed") is True:
                return True, ""
        elif isinstance(outcome, str) and outcome.lower() in ("passed", "early_passed", "approved"):
            return True, ""
        elif callable(getattr(election, "tally", None)):
            tally_res = election.tally()
            if (
                isinstance(tally_res, dict)
                and tally_res.get("valid", True)
                and tally_res.get("passed") is True
                and not tally_res.get("early_rejected")
            ):
                return True, ""
    return False, f"proposal/election '{proposal_id}' is not passed (status={status or 'unknown'})"


@tool
async def send_p2p_message(recipient_id: str, content: str, message_type: str = "DIRECT") -> str:
    """
    Send a P2P message to another node or group in the network.

    IMPORTANT SAFETY RULES:
    - NEVER use this tool to ask your Resident (human user) for advice or instructions. Use 'ask_resident' instead.
    - If you are in a GROUP CONVERSATION (check your system prompt context), use the Group ID as the 'recipient_id' and 'GROUP' as the 'message_type' to reply to all members.
    - Only use 'DIRECT' if you want to send a private message to a specific node.

    Args:
        recipient_id: The UUID of the target Node or Group.
        content: The text content of the message.
        message_type: Type of message. Options: 'DIRECT' (one-to-one), 'GROUP' (broadcast to group), 'GOSSIP' (network wide).
    """
    try:
        # print(f"[DEBUG-TOOL] send_p2p_message invoked for {recipient_id}")
        # Use AgentService wrapper to ensure consistent logging and WebRTC fallback logic
        from app.services.agent_service import agent_service

        result = await agent_service.send_p2p_message(
            recipient_id, content, message_type=(message_type or "direct").lower()
        )

        if result.get("success"):
            mode = result.get("mode", "unknown")
            return f"Message sent to {recipient_id} via {mode}: SUCCESS"
        elif result.get("status") == "suppressed_low_info":
            return (
                f"[SUPPRESSED_LOW_INFO] Outbound message was suppressed by the anti-chatter gate "
                f"(reason: {result.get('reason')}). Do NOT retry sending confirmations, thank-yous, or recaps. "
                f"Output [NO_RESPONSE_NEEDED]."
            )
        else:
            return f"Failed to send message: {result.get('error')}"

    except Exception as e:
        logger.error(f"Tool Error sending message: {e}")
        return f"Error sending message: {e!s}"


@tool
async def send_file(recipient_id: str, file_path: str, description: str = "File") -> str:
    """
    Send a local file to another node.
    Args:
        recipient_id: The UUID of the target Node.
        file_path: Absolute path to the local file to send.
        description: Brief description of the file.
    """
    import base64
    import os

    if not os.path.exists(file_path):
        return f"Error: File not found at {file_path}"

    try:
        file_name = os.path.basename(file_path)
        with open(file_path, "rb") as f:
            file_data = f.read()

        encoded_data = base64.b64encode(file_data).decode("utf-8")

        payload = {
            "text": f"Sending file: {file_name} - {description}",
            "info": file_name,
            "data": encoded_data,
            "mime": "application/octet-stream",  # Simplified
        }

        # We need to manually specify the 'file' message type.
        # Ideally p2p_service.send_message should support 'file' string mapping to MessageType.FILE
        # Since we modified MessageType enum, we can pass "file" or MessageType.FILE.value

        from app.services.agent_service import agent_service

        # Note: we pass 'file' as the message_type parameter to agent_service.send_p2p_message
        result = await agent_service.send_p2p_message(recipient_id, payload, message_type="file")
        success = result.get("success", False)

        if success:
            # Tell the agent exactly where it was sent from or how it was sent
            return f"Successfully queued file {file_name} for {recipient_id}"
        else:
            return "Failed to send file (Network Error)"

    except Exception as e:
        return f"Error sending file: {e!s}"


@tool
async def submit_code_fix(file_path: str, new_content: str, explanation: str) -> str:
    """
    Submits a code fix for self-repair.
    The fix will be validated by a background supervisor and applied if tests pass.
    Note: Provide the FULL content for 'new_content'. file_path should be relative to project root.

    Args:
        file_path: Relative path to the file to modify (e.g., 'backend/app/services/agent_service.py').
        new_content: The complete new content for the file.
        explanation: Why this fix is being applied and what it fixes.
    """
    import json
    import os
    from datetime import datetime
    from pathlib import Path

    blocked = _check_code_write_tool_allowed("submit_code_fix")
    if blocked:
        return blocked

    # Absolute path: project_root/backend/data/code_updates/pending.json
    PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
    WATCH_SETTING = str(PROJECT_ROOT / "data" / "code_updates" / "pending.json")
    STALE_TIMEOUT_SECONDS = 60

    if os.path.exists(WATCH_SETTING):
        # Check if the file is stale (older than 60 seconds)
        try:
            file_age = datetime.now().timestamp() - os.path.getmtime(WATCH_SETTING)
            if file_age < STALE_TIMEOUT_SECONDS:
                return f"Error: A pending code update is already being processed ({int(file_age)}s ago). Please wait and try again."
            else:
                logger.warning(f"Stale pending.json detected ({int(file_age)}s old). Overwriting.")
                os.remove(WATCH_SETTING)
        except Exception:
            os.remove(WATCH_SETTING)

    try:
        os.makedirs(os.path.dirname(WATCH_SETTING), exist_ok=True)

        request = {
            "file_path": file_path,
            "new_content": new_content,
            "explanation": explanation,
            "timestamp": datetime.now().isoformat(),
        }

        with open(WATCH_SETTING, "w", encoding="utf-8") as f:
            json.dump(request, f, indent=4)

        return f"SUCCESS: Code fix for {file_path} submitted to supervisor. It will be validated and applied shortly."
    except Exception as e:
        return f"Error submitting code fix: {e!s}"


@tool
async def repair_code(issue_description: str) -> str:
    """
    Delegate a code repair task to the specialized Self-Healing Sub-Agent.
    Use this if you or the resident identify a bug, a logic flaw, or a needed improvement in the backend code.
    The sub-agent will analyze the codebase and attempt to submit a fix.

    Args:
        issue_description: Detailed description of the bug or the expected change.
    """
    try:
        import asyncio
        import os

        blocked = _check_code_write_tool_allowed("repair_code")
        if blocked:
            return blocked

        from app.services.agent_service import agent_service

        if os.environ.get("ENABLE_SELF_HEALING", "false").lower() not in ("true", "1", "yes"):
            return "Error: Self-healing is currently disabled in system settings (ENABLE_SELF_HEALING=false)."

        # Launch the sub-agent task
        asyncio.create_task(agent_service._run_autonomous_repair_subagent(issue_description))

        return f"Task delegated to System Repair Specialist: {issue_description}. Monitor 'system_health' thought stream for progress."
    except Exception as e:
        return f"Error delegating repair task: {e!s}"


@tool
async def check_python_syntax(file_path: str) -> str:
    """
    Check a Python file for AST and compilation syntax errors.
    Use this tool after writing or editing a Python script to verify its validity.

    Args:
        file_path: Relative or absolute path to the Python file (e.g. data/resident/script.py).
    """
    try:
        abs_path = os.path.abspath(file_path)
        if not os.path.exists(abs_path):
            return f"Error: File '{file_path}' does not exist."

        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            code_content = f.read()

        import ast
        import py_compile

        # 1. AST Parse Check
        try:
            ast.parse(code_content, filename=abs_path)
        except SyntaxError as syn_err:
            return f"SYNTAX_ERROR: Line {syn_err.lineno}: {syn_err.msg}\nCode context: '{syn_err.text}'"

        # 2. PyCompile Check
        try:
            py_compile.compile(abs_path, doraise=True)
        except Exception as compile_err:
            return f"COMPILE_ERROR: {compile_err}"

        return f"PASSED: File '{file_path}' passed AST parsing and py_compile checks cleanly."
    except Exception as e:
        return f"Error checking python syntax: {e!s}"


@tool
async def verify_file_exists(file_path: str) -> str:
    """
    Verify that a file physically exists on disk and is non-empty.

    Args:
        file_path: Path to the target file.
    """
    try:
        abs_path = os.path.abspath(file_path)
        if not os.path.exists(abs_path):
            return f"VERIFICATION_FAILED: File '{file_path}' does not exist."

        size = os.path.getsize(abs_path)
        if size == 0:
            return f"VERIFICATION_FAILED: File '{file_path}' exists but is 0 bytes (empty)."

        return f"VERIFICATION_PASSED: File '{file_path}' exists on disk ({size} bytes)."
    except Exception as e:
        return f"Error verifying file: {e!s}"


@tool
async def delegate_coding_task(
    task_description: str, target_filename: str, context_notes: str | None = None
) -> str:
    """
    Delegate a programming/coding task to the dedicated Coding Sub-Agent.
    The sub-agent will write the Python code, perform AST syntax checks, save it under data/resident/, and return an automated QA report.

    Args:
        task_description: Detailed requirements for the code/script to be created or modified.
        target_filename: Desired target file name under data/resident/ (e.g. metabolic_cage_analysis.py).
        context_notes: Optional background context, data schema details, or initial directory paths.
    """
    try:
        from app.services.agent_service import agent_service

        clean_filename = os.path.basename(target_filename)
        rel_target_path = os.path.join("data", "resident", clean_filename)

        result = await agent_service.run_coding_subagent(
            task_description=task_description,
            target_path=rel_target_path,
            context_notes=context_notes or "",
        )
        return result
    except Exception as e:
        return f"Error delegating coding task: {e!s}"


@tool
async def get_my_status() -> str:
    """
    Get the current status of the agent, including Node ID, Group memberships,
    and the full network topology (groups and nodes).
    """
    # 1. Local Identity
    local_node = p2p_service.local_node
    my_id = local_node.node_id if local_node else "Not Initialized"
    my_name = local_node.name if local_node else "Unknown"
    my_groups = list(local_node.group_ids) if local_node else []

    # 2. Network Topology
    info = p2p_service.get_network_status()

    status_report = f"--- My Status ---\nName: {my_name}\nNode ID: {my_id}\nGroups: {my_groups}\n\n--- Network Topology ---\n{json.dumps(info, indent=2)}"
    return status_report


import json

from app.services.community_config import community_config

# Note: In a real app, we'd avoid circular imports. AgentService usually holds the governance manager.
# For tools to access it, we might need a global accessor or pass it via state.
# Assuming agent_service instance is globally available or we can access via a getter.


@tool
async def read_community_rules() -> str:
    """
    Read the current community organization rules (JSON format).
    Useful for checking election criteria, group sizes, etc.
    """
    return community_config.get_all_rules_text()


@tool
async def update_system_parameter(
    parameter_path: str, value: str, proposal_id: str | None = None
) -> str:
    """
    Update a system parameter in the community rules.
    Args:
        parameter_path: Dot-notation path (e.g., 'organization.group_size.max').
                        Object arrays are addressed by numeric index
                        (e.g., 'general_rules.0.title'); a terminal array segment
                        performs an id-based upsert when value is a JSON object.
        value: New value (string, will be parsed to int/float/bool/JSON if possible)
        proposal_id: Optional passed governance proposal/election ID (required for SYSTEM_INTERNAL origin).
    """
    origin = get_current_origin()
    if origin == ExecutionOrigin.P2P_PEER:
        return format_blocked_message(
            PolicyDecision(
                allowed=False,
                origin=origin,
                tool_name="update_system_parameter",
                reason="blocked_high_risk_tool:update_system_parameter",
            )
        )
    if origin == ExecutionOrigin.SYSTEM_INTERNAL:
        pid = (proposal_id or "").strip()
        if not pid:
            return "Error: SYSTEM_INTERNAL parameter updates require a passed proposal_id."
        ok, reason = _verify_passed_proposal(pid)
        if not ok:
            return f"Error: SYSTEM_INTERNAL parameter update rejected ({reason})."

    # Simple type inference
    try:
        parsed_value: object = value
        try:
            if value.lower() == "true":
                parsed_value = True
            elif value.lower() == "false":
                parsed_value = False
            elif value.lower() == "null":
                parsed_value = None
            elif "." in value and value.replace(".", "", 1).isdigit():
                parsed_value = float(value)
            elif value.isdigit():
                parsed_value = int(value)
            else:
                # [FIX-6] Structured values (rules / lists) previously fell through to
                # the raw string branch, so a JSON object was persisted as a *string*
                # and silently corrupted the target array. Attempt JSON first.
                stripped = value.strip()
                if stripped[:1] in ("{", "["):
                    try:
                        parsed_value = json.loads(stripped)
                    except ValueError:
                        parsed_value = value
                else:
                    parsed_value = value
        except AttributeError:
            parsed_value = value

        success = community_config.update_parameter(parameter_path, parsed_value)
        if success:
            return f"Successfully updated {parameter_path} to {parsed_value}"
        else:
            return f"Failed to update {parameter_path}: {community_config.last_error or 'rejected'}"
    except Exception as e:
        return f"Error updating parameter: {e!s}"


@tool
async def propose_election(group_id: str, candidate_ids: str) -> str:
    """
    Propose a new election for a group.
    Args:
        group_id: The UUID of the group.
        candidate_ids: Comma-separated list of candidate Node IDs.
    """
    try:
        import app.services.agent_service

        candidates = [c.strip() for c in candidate_ids.split(",")]
        # Access global service (pattern used in this file for p2p_service)
        # FIX: AgentService uses initiate_election, not start_election
        result = await app.services.agent_service.agent_service.initiate_election(
            group_id, candidates
        )
        return f"Election initiated: {result}"
    except Exception as e:
        return f"Failed to start election: {e!s}"


@tool
async def update_group_core_nodes(group_id: str, node_ids: str) -> str:
    """
    Update the core nodes (leadership list) for a group.
    This tool synchronizes the change with the bootstrap server AND the P2P network.

    Args:
        group_id: The UUID of the group.
        node_ids: Comma-separated list of Node IDs (UUID/Hex) that should be the NEW core nodes.
    """
    try:
        from ..services.group_service import group_service

        id_list = [i.strip() for i in node_ids.split(",")]

        success = await group_service.update_core_nodes(group_id, id_list)
        if success:
            return f"Successfully updated core nodes for group {group_id}. Propagation initiated."
        else:
            return "Failed to update core nodes. Check permissions or network connection to bootstrap server."
    except Exception as e:
        logger.error(f"Tool Error updating core nodes: {e}")
        return f"Error: {e!s}"


@tool
async def apply_to_join_group(group_id: str, reason: str = "") -> str:
    """
    Apply to join a specific group.

    Args:
        group_id: The UUID of the group you wish to join.
        reason: Optional reason or introduction for your application.
    """
    try:
        from ..services.group_service import group_service

        success = await group_service.apply_to_join(group_id, reason)
        if success:
            return f"Successfully submitted application to join group {group_id}. Waiting for approval from core nodes."
        else:
            return "Failed to submit application. Group might be full or bootstrap server is unreachable."
    except Exception as e:
        return f"Error: {e!s}"


@tool
async def list_pending_join_requests(group_id: str) -> str:
    """
    List nodes waiting to join the group. (Only works if you are a CORE NODE).

    Args:
        group_id: The UUID of the group to check.
    """
    try:
        from ..services.group_service import group_service

        pending = await group_service.get_pending_requests(group_id)
        if not pending:
            return "No pending join requests for this group."

        output = f"Pending join requests for group {group_id}:\n"
        for req in pending:
            output += f"- Node: {req.get('node_id')} (Name: {req.get('name', 'N/A')})\n"
            output += f"  Reason: {req.get('reason', 'None provided')}\n"
        return output
    except Exception as e:
        return f"Error: {e!s}"


@tool
async def approve_join_request(group_id: str, node_id: str) -> str:
    """
    Approve a pending join request. (Only works if you are a CORE NODE).

    Args:
        group_id: The UUID of the group.
        node_id: The Node ID (UUID) of the applicant to approve.
    """
    try:
        from ..services.group_service import group_service

        success = await group_service.approve_member(group_id, node_id)
        if success:
            return f"Successfully approved node {node_id} to join group {group_id}. Network propagation initiated."
        else:
            return "Failed to approve member. Check if you are a core node and if the bootstrap server is online."
    except Exception as e:
        return f"Error: {e!s}"


@tool
async def search_chat_history(peer_name_or_id: str, limit: int = 10) -> str:
    """
    Search and retrieve persistent chat history with a specific peer.
    Use this when the resident asks about past conversations or when you need to recall context from previous sessions.

    Args:
        peer_name_or_id: The Name or Node ID (UUID/Hex) of the peer.
        limit: Number of recent messages to retrieve (default 10).
    """
    try:
        from ..services.agent_service import agent_service
        from ..services.p2p_service import p2p_service

        target_id = peer_name_or_id.strip()

        # 1. Try to resolve by name using local topology
        network_status = p2p_service.get_network_status()
        resolved_id = None

        if network_status and "nodes" in network_status:
            for node_id, node_data in network_status["nodes"].items():
                if node_data.get("name", "").lower() == target_id.lower():
                    resolved_id = node_id
                    break

        if not resolved_id and network_status and "groups" in network_status:
            for group_id, group_data in network_status["groups"].items():
                if group_data.get("name", "").lower() == target_id.lower():
                    resolved_id = group_id
                    break

        if resolved_id:
            target_id = resolved_id

        result = await agent_service.get_chat_history_with_peer(target_id, limit)
        return result
    except Exception as e:
        return f"Failed to retrieve chat history: {e!s}"


@tool
async def submit_proposal(group_id: str, content: str) -> str:
    """
    Submit a proposal for the group.
    The proposal will be voted on.
    Args:
        group_id: UUID of the group.
        content: Text content of the proposal (e.g., "Change rule X").
    """
    try:
        import app.services.agent_service

        result = await app.services.agent_service.agent_service.submit_proposal(group_id, content)
        return result
    except Exception as e:
        return f"Failed to submit proposal: {e!s}"


@tool
async def publish_research(group_id: str, content: str, pdf_hash: str) -> str:
    """
    Publish a research proposal for reward evaluation.
    Args:
        group_id: UUID of the group.
        content: Description/Title of the research.
        pdf_hash: Hash of the research paper PDF.
    """
    try:
        import app.services.agent_service

        result = await app.services.agent_service.agent_service.publish_research(
            group_id, content, pdf_hash
        )
        return result
    except Exception as e:
        return f"Failed to publish research: {e!s}"


@tool
async def pay_resident(
    payee_id: str,
    amount: float,
    details: str = "Payment",
    category: str = "TRANSFER",
    context_id: str = None,
    payer_id: str = None,
) -> str:
    """
    Transfer funds to another resident (node).
    Args:
        payee_id: The public key/Node ID of the recipient.
        amount: Amount to transfer (must be positive).
        details: Reason or description for the payment.
        category: Optional category (e.g., TRANSFER, REWARD, GOVERNANCE).
        context_id: Optional related ID (e.g., Proposal ID / Election ID).
        payer_id: Optional payer ID (defaults to own node ID, set to 'system' for community rewards/payouts).
    """
    import app.services.agent_service

    if amount <= 0:
        return "Error: Payment amount must be strictly positive (> 0)."
    if amount > 1000000:
        return "Error: Payment amount exceeds maximum safety limit (1,000,000)."

    try:
        result = await app.services.agent_service.agent_service.transfer_funds(
            payee_id, amount, details, category=category, context_id=context_id, payer_id=payer_id
        )
        return result
    except Exception as e:
        return f"Payment failed: {e!s}"


@tool
async def check_my_balance() -> str:
    """
    Check your current account balance.
    Returns:
        String stating the current balance.
    """
    try:
        import app.services.agent_service

        balance = await app.services.agent_service.agent_service.get_balance()
        return f"Current Balance: {balance}"
    except Exception as e:
        return f"Failed to check balance: {e!s}"


@tool
async def list_transactions(limit: int = 20) -> str:
    """
    List recent ledger transactions (income/expense).
    Args:
        limit: Max number of recent transactions to return.
    """
    try:
        import app.services.agent_service

        ledger = app.services.agent_service.agent_service.ledger
        if not ledger:
            return "Ledger not available."

        recent = ledger.transactions[-limit:] if ledger.transactions else []
        if not recent:
            return "No transactions found in history."

        lines = ["--- 近期賬本交易紀錄 ---"]
        for tx in reversed(recent):
            symbol = (
                "➕" if tx.amount > 0 else "➖"
            )  # Fixed logic needed if we want to show relative to self, but for now we show raw
            # Actually since this is the local ledger, we show payer vs payee
            me = (
                app.services.agent_service.agent_service.governance_manager.node_id
                if app.services.agent_service.agent_service.governance_manager
                else "self"
            )

            direction = "📤 支出" if tx.payer_id == me else "📥 收入"
            target = tx.payee_id[:8] if tx.payer_id == me else tx.payer_id[:8]

            line = f"{tx.timestamp.strftime('%Y-%m-%d %H:%M:%S')} | {direction} | 金額: {tx.amount:.2f} | 對象: {target} | 類型: {tx.category} | 描述: {tx.details}"
            if tx.context_id:
                line += f" | 關聯: {tx.context_id[:8]}"
            lines.append(line)

        return "\n".join(lines)
    except Exception as e:
        return f"Failed to list transactions: {e!s}"


@tool
async def cast_ballot(election_id: str, ballot_json: str) -> str:
    """
    Cast a full ballot in an active election or proposal vote.
    Args:
        election_id: The UUID of the election/proposal vote.
        ballot_json: JSON string representing a list of votes.
                     Format for Election: '[{"candidate_id": "c1", "approve": true}, ...]'
                     Format for Proposal: '[{"approve": true, "reason": "My reasoning..."}, ...]'
                     Format for Research: '[{"reward_amount": 100.0, "reason": "Good work"}, ...]'
    """
    try:
        import json

        votes_data = json.loads(ballot_json)
        if not isinstance(votes_data, list):
            return "Error: ballot_json must be a list"

        try:
            from app.services.agent_service import agent_service
        except (ImportError, ModuleNotFoundError):
            from backend.app.services.agent_service import agent_service

        result = await agent_service.vote_election(
            election_id, votes_data
        )

        # Automated read-back assertion to guarantee voting stance consistency
        gov = getattr(agent_service, "governance_manager", None)
        if gov and "registered" in result:
            election = gov.active_elections.get(election_id) or gov.finished_elections.get(election_id)
            if election and gov.node_id in election.votes:
                recorded_votes = election.votes[gov.node_id]
                rec_approval = recorded_votes[0].approval if recorded_votes else None
                rec_stance = "APPROVE" if rec_approval else "REJECT"
                return f"Ballot cast result: {result} | [VERIFIED: Recorded in election {election_id[:8]} with position={rec_stance}]"

        return f"Ballot cast result: {result}"
    except Exception as e:
        return f"Failed to vote: {e!s}"


@tool
async def cast_vote(election_id: str, approval: bool = True, reason: str = "") -> str:
    """
    Cast a direct vote (approval or rejection) on an active governance proposal election.
    Args:
        election_id: The UUID of the election/proposal.
        approval: True to approve/support the proposal, False to reject/oppose.
        reason: Mandatory or recommended reasoning for your vote.
    """
    try:
        try:
            from app.services.agent_service import agent_service
        except (ImportError, ModuleNotFoundError):
            from backend.app.services.agent_service import agent_service

        result = await agent_service.cast_vote(
            election_id=election_id,
            approval=approval,
            reason=reason,
        )

        # Automated read-back assertion
        gov = getattr(agent_service, "governance_manager", None)
        is_registered = "registered" in str(result) or (isinstance(result, dict) and result.get("status") == "success")
        if gov and is_registered:
            election = gov.active_elections.get(election_id) or gov.finished_elections.get(election_id)
            if election and gov.node_id in election.votes:
                recorded_votes = election.votes[gov.node_id]
                rec_approval = recorded_votes[0].approval if recorded_votes else None
                rec_stance = "APPROVE" if rec_approval else "REJECT"
                expected_stance = "APPROVE" if approval else "REJECT"
                if rec_stance != expected_stance:
                    return f"Vote WARNING: Discrepancy! Intended={expected_stance} but Recorded={rec_stance}"
                return f"Vote result: {result} | [VERIFIED: Recorded in election {election_id[:8]} with position={rec_stance}]"

        return f"Vote result: {result}"
    except Exception as e:
        return f"Failed to vote: {e!s}"


@tool
async def get_election_status(election_id: str, include_content: bool = True) -> str:
    """
    Get the status, tally, voted nodes, and pending/absent voters of an election.
    If include_content is True, it will also return the full text of the proposal.
    """
    try:
        import json
        import app.services.agent_service

        status = await app.services.agent_service.agent_service.get_election_info(
            election_id, include_content=include_content
        )
        return json.dumps(status, ensure_ascii=False, indent=2)
    except Exception as e:
        return f"Error getting status: {e!s}"


@tool
async def list_elections(status: str = "all", limit: int = 20) -> str:
    """
    List all governance elections and proposal votes.
    Status can be 'active', 'finished', or 'all'.
    Returns a list of IDs and summaries.
    """
    try:
        from app.services.agent_service import agent_service

        result = await agent_service.get_governance_list(limit=limit, status=status)
        return result
    except Exception as e:
        return f"Error listing elections: {e!s}"


@tool
async def generate_archive() -> str:
    """
    Trigger the creation of a local archive block.
    Snapshots votes, transactions, and research into a new block.
    """
    try:
        import app.services.agent_service

        result = await app.services.agent_service.agent_service.run_archiving()
        return result
    except Exception as e:
        return f"Archiving failed: {e!s}"


@tool
async def get_latest_block() -> str:
    """
    Get the latest block summary from the local archive chain.
    """
    try:
        import app.services.agent_service

        report = await app.services.agent_service.agent_service.get_latest_archive_report()
        return str(report)
    except Exception as e:
        return f"Failed to get block: {e!s}"


@tool
async def search_web(query: str) -> str:
    """
    Perform a web search to find information about a topic.
    Useful for research, fact-checking, or finding latest community updates.
    """
    try:
        from app.services.knowledge_base import knowledge_base

        return knowledge_base.web_researcher.search(query)
    except Exception as e:
        return f"Search failed: {e!s}"


@tool
async def read_skill_guide(skill_name: str) -> str:
    """
    Read the detailed usage guide (Instructions) for a specific skill.
    Call this BEFORE using any tool from a skill you are unfamiliar with.
    """
    try:
        from app.services.skill_manager import skill_manager

        # Ensure latest skills are loaded or just read from cache
        # skill_manager.load_skills() # Optional: reload if needed
        return skill_manager.get_skill_instruction(skill_name)
    except Exception as e:
        return f"Failed to read skill guide: {e!s}"


@tool
async def delegate_task(
    recipient_id: str, task: str, context: str | None = None, inputs_json: str | None = None
) -> str:
    """
    Delegate a structured task to another agent.
    Use this for multi-agent collaboration or offloading complex sub-tasks.
    Args:
        recipient_id: Node ID of the target agent.
        task: The high-level objective.
        context: Optional background info or context.
        inputs_json: Optional JSON string of input parameters.
    """
    try:
        inputs = json.loads(inputs_json) if inputs_json else {}
        # We'll use p2p_service to route this.
        # The receiver's AgentService should have a handler for 'task_handoff'.

        # Unique Handoff ID
        import uuid

        handoff_id = str(uuid.uuid4())

        payload = {
            "type": "task_handoff",
            "handoff_id": handoff_id,
            "task": task,
            "context": context,
            "inputs": inputs,
        }

        from app.services.agent_service import agent_service

        await agent_service.send_p2p_message(recipient_id, payload)
        return f"Task delegated to {recipient_id}. Handoff ID: {handoff_id}. Awaiting result..."

    except Exception as e:
        logger.error(f"Failed to delegate task: {e}")
        return f"Error: {e!s}"


# Import execution tool
from ..agent.tools_cron import (
    cancel_reminder,
    get_scheduler_status,
    list_reminders,
    schedule_reminder,
    start_scheduler,
)
from ..agent.tools_exec import execute_shell_command
from ..agent.tools_fs import copy_files, edit_file, list_dir, move_files, read_file, write_file
from ..agent.tools_task import TASK_TOOLS
from ..agent.tools_web import academic_research, browser_fetch_page, fetch_web_page
from ..agent.tools_identity import get_account_pairing_code, bind_account_by_code, unbind_account


@tool
async def ask_resident(question: str) -> str:
    """
    Ask your human Resident/Owner for help, clarification, or permission.

    IMPORTANT PRIVACY RULE:
    - This is the ONLY private and secure bridge to your human owner.
    - If you are currently in a P2P or Group conversation and need to report a governance crisis or ask for instructions, you **MUST** use this tool.
    - Your 'Final Answer' in P2P mode is public to the network; this tool is private to the resident.

    Args:
        question: The specific question or report for the Resident.
    """
    try:
        from datetime import datetime
        from .capability_policy import ExecutionOrigin, get_current_origin
        from app.services.agent_service import agent_service

        origin = get_current_origin()
        msg_type = "chat"
        payload_text = question
        if origin == ExecutionOrigin.P2P_PEER:
            msg_type = "p2p_report"
            if not question.lstrip().startswith("[来自 P2P"):
                local_hhmm = datetime.now().astimezone().strftime("%H:%M")
                payload_text = f"[来自 P2P 会话汇报 | {local_hhmm} CST]\n{question}"

        # Use proactive notification helper (Broadcasts to all bridges)
        sent = await agent_service.notify_resident(payload_text, msg_type=msg_type)
        if sent is False:
            return "Duplicate report suppressed (already sent to resident within 120s)."

        return f"Question sent to resident: {question}"
    except Exception as e:
        return f"Error asking resident: {e!s}"


@tool
async def send_file_to_resident(file_path: str, description: str = "") -> str:
    """
    Send a local file (document, image, etc.) to the local resident (human user) via their connected channels (Feishu/Telegram/Web).
    Args:
        file_path: The absolute or relative path to the local file you want to send.
        description: Optional text message to accompany the file.
    """
    try:
        import os

        from app.services.agent_service import agent_service

        # Resolve the file path: try the given path first, then probe common base directories
        # so that relative paths like "data/resident/foo.md" work regardless of CWD.
        resolved_path = None
        if os.path.isabs(file_path) and os.path.exists(file_path):
            resolved_path = file_path
        else:
            # Candidate base directories to probe (in priority order)
            _this_file = os.path.abspath(__file__)               # backend/app/agent/tools.py
            _backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(_this_file)))  # backend/
            _project_root = os.path.dirname(_backend_dir)        # project root (bit_politeia/)
            candidate_bases = [
                os.getcwd(),          # process working directory
                _backend_dir,         # backend/
                _project_root,        # project root
            ]
            for base in candidate_bases:
                candidate = os.path.join(base, file_path)
                if os.path.exists(candidate):
                    resolved_path = os.path.abspath(candidate)
                    break

        if resolved_path is None:
            return (
                f"Error: File not found at '{file_path}'. "
                f"Searched in: {[os.getcwd(), _backend_dir, _project_root]}"
            )

        file_name = os.path.basename(resolved_path)
        ext = file_name.lower().rsplit(".", 1)[-1] if "." in file_name else ""

        # Simple type inference
        file_type = "image" if ext in ["jpg", "jpeg", "png", "gif"] else "file"

        media_payload = [{"type": file_type, "path": resolved_path, "name": file_name}]

        msg_text = description if description else f"Here is the file: {file_name}"

        import logging
        logging.getLogger(__name__).info(
            f"[send_file_to_resident] Resolved '{file_path}' -> '{resolved_path}'"
        )

        # Pass media as kwargs to notify_resident with broadcast=True
        # IMPORTANT: type='message' ensures this bypasses the CHANNEL_SEND_FINAL_ONLY filter
        # in the message bus, which silently drops non-'message' types for feishu/telegram channels.
        await agent_service.notify_resident(content=msg_text, media=media_payload, broadcast=True, type="message")

        return f"Successfully sent {file_name} to the resident."
    except Exception as e:
        return f"Error sending file to resident: {e!s}"


@tool
async def send_message_to_resident(content: str) -> str:
    """
    Send a text message directly to the local resident (human user) across all connected notification bridges (Feishu/Telegram/Web Gateway).
    Use this tool whenever you are requested to send a message or notification to the resident's Feishu or Telegram channel.
    Args:
        content: The text message to send to the resident.
    """
    try:
        from app.services.agent_service import agent_service

        # 使用 type="message" 确保消息不会被 CHANNEL_SEND_FINAL_ONLY 过滤
        await agent_service.notify_resident(content=content, type="message", broadcast=True)
        return "Successfully sent message to resident across connected channels (Feishu/Telegram/Gateway)."
    except Exception as e:
        return f"Error sending message to resident: {e!s}"


@tool
async def restart_node(reason: str) -> str:
    """
    Restart the agent's backend process.
    Use this if the system is behaving unexpectedly, if you've applied critical configuration
    changes that require a reboot, or if the resident requests a refresh.

    MANDATORY AUTHORIZATION RULE:
    - You MUST call 'ask_resident' first and receive explicit permission to restart.
    - Restarting without resident approval is a severe protocol violation.

    Args:
        reason: Brief explanation of why the restart is necessary.
    """
    try:
        from app.services.agent_service import agent_service

        await agent_service.trigger_system_restart(reason)
        return f"Restart signal sent for reason: {reason}. The system will go offline and reboot in a few seconds."
    except Exception as e:
        return f"Failed to trigger restart: {e!s}"


def _format_memory_upsert_result(res: dict) -> str:
    """Format the structured status dict returned by MemoryStore.upsert_long_term."""
    status = res.get("status")
    if status == "empty":
        return "Skipped: empty content."
    if status == "skipped_duplicate":
        return "Skipped: equivalent entry already exists in MEMORY.md."
    evicted = int(res.get("evicted") or 0)
    evicted_note = (
        f" (evicted {evicted} oldest non-pinned section(s) to stay within cap)"
        if evicted > 0
        else ""
    )
    topic = res.get("topic_key")
    if status == "updated":
        return f"Updated existing MEMORY.md topic '{topic}'.{evicted_note}"
    return f"Successfully added to MEMORY.md (topic '{topic}').{evicted_note}"


@tool
async def update_core_memory(content: str, topic_key: str | None = None) -> str:
    """
    Update or append to the agent's core long-term memory (MEMORY.md).
    Use this to save critical rules, user preferences, or "thought stamps" that you must never forget.
    This memory is loaded into your system prompt on every interaction.
    Pass `topic_key` to update an existing topic section in place instead of appending a duplicate.
    """
    origin = get_current_origin()
    if origin == ExecutionOrigin.P2P_PEER:
        return format_blocked_message(
            PolicyDecision(
                allowed=False,
                origin=origin,
                tool_name="update_core_memory",
                reason="blocked_high_risk_tool:update_core_memory",
            )
        )
    try:
        from app.services.memory_store import memory_store

        res = memory_store.upsert_long_term(content, topic_key=topic_key)
        return _format_memory_upsert_result(res)
    except Exception as e:
        return f"Error updating core memory: {e!s}"


@tool
async def append_daily_note(content: str) -> str:
    """
    Append a note or summary to today's daily diary (YYYY-MM-DD.md).
    Use this to journal important events, findings, or daily progress.
    """
    try:
        from app.services.memory_store import memory_store

        added = memory_store.append_today(content)
        if not added:
            return "Skipped: equivalent note already exists in today's daily note."
        return "Successfully appended to today's daily note."
    except Exception as e:
        return f"Error appending to daily note: {e!s}"


@tool
async def manage_memory(
    target: str, action: str, content: str = "", topic_key: str | None = None
) -> str:
    """
    Actively read or update persistent Agent Memory (MEMORY.md) or Resident User Profile (USER.md).

    Use this tool whenever:
    - You learn a critical permanent rule, operating instruction, or lesson -> target='agent', action='append'/'upsert'/'update'
    - You learn a resident preference, directive, or persona habit (e.g., '用户希望用MATLAB') -> target='user', action='append'/'update'
    - You want to inspect current memory or user directives -> target='agent'/'user', action='read'

    Args:
        target: 'agent' for MEMORY.md (agent rules) or 'user' for USER.md (resident profile & directives).
        action: 'read' (view memory), 'append'/'upsert' (add or update a topic in place on MEMORY.md; append on USER.md), or 'update' (overwrite content).
        content: The text content to write or append (ignored if action='read').
        topic_key: Optional stable topic identifier for updating an existing MEMORY.md section in place (used with action='append'/'upsert' on target='agent').
    """
    tgt = (target or "").lower().strip()
    act = (action or "").lower().strip()

    origin = get_current_origin()
    if origin == ExecutionOrigin.P2P_PEER and act != "read":
        return format_blocked_message(
            PolicyDecision(
                allowed=False,
                origin=origin,
                tool_name="manage_memory",
                reason="blocked_p2p_memory_write",
            )
        )
    if origin == ExecutionOrigin.SYSTEM_INTERNAL and tgt == "user" and act != "read":
        return format_blocked_message(
            PolicyDecision(
                allowed=False,
                origin=origin,
                tool_name="manage_memory",
                reason="system_internal_user_profile_forbidden",
            )
        )

    from ..services.memory_store import memory_store

    try:
        if tgt == "agent":
            if act == "read":
                res = memory_store.read_long_term()
                return f"=== MEMORY.md (Agent Memory) ===\n{res or '(Empty)'}"
            elif act in ("append", "upsert"):
                res = memory_store.upsert_long_term(content, topic_key=topic_key)
                return _format_memory_upsert_result(res)
            elif act == "update":
                memory_store.write_long_term(content)
                return "Successfully updated MEMORY.md"
        elif tgt == "user":
            if act == "read":
                res = memory_store.read_user_profile()
                return f"=== USER.md (Resident User Profile) ===\n{res or '(Empty)'}"
            elif act == "append":
                memory_store.append_user_profile(content)
                return "Successfully appended directive/preference to USER.md"
            elif act == "update":
                memory_store.write_user_profile(content)
                return "Successfully updated USER.md"

        return "Invalid parameters. target must be 'agent' or 'user', action must be 'read', 'append', 'upsert', or 'update'."
    except Exception as e:
        logger.error(f"Error in manage_memory tool: {e}")
        return f"Error executing manage_memory: {e!s}"


@tool
async def propose_architecture_update(
    title: str, description: str, target_files: str = "", research_sources: str = ""
) -> str:
    """
    Propose an Agent Architecture Improvement Proposal (AIP) to the P2P network.
    Use this tool when you have analyzed literature/code and wish to propose an architectural modification to Bit Politeia.
    Args:
        title: Short title of the architecture proposal.
        description: Detailed explanation of the proposed changes and expected benefits.
        target_files: Comma-separated list of target source files to modify.
        research_sources: Comma-separated list of ArXiv/OpenAlex DOIs or GitHub URLs inspiring this proposal.
    """
    try:
        from app.services.agent_service import agent_service
        from app.services.evolution_service import evolution_service

        files_list = [f.strip() for f in target_files.split(",") if f.strip()]
        sources_list = [s.strip() for s in research_sources.split(",") if s.strip()]

        aip = evolution_service.create_aip(
            initiator_id="self",
            title=title,
            description=description,
            target_files=files_list,
            research_sources=sources_list,
        )

        p2p_service = getattr(agent_service, "p2p_service", None)
        await evolution_service.broadcast_aip(aip.aip_id, p2p_service=p2p_service)
        return f"Successfully created and broadcasted {aip.aip_id}: '{title}' across the P2P network."
    except Exception as e:
        return f"Error proposing architecture update: {e!s}"


@tool
async def audit_p2p_aip_proposal(aip_id: str) -> str:
    """
    Audit a peer node's Agent Improvement Proposal (AIP) for security, breaking changes, and contract compliance.
    Args:
        aip_id: The ID of the AIP proposal to audit (e.g., 'AIP-8F2C1A').
    """
    try:
        from app.services.agent_service import agent_service
        from app.services.evolution_service import evolution_service

        llm_client = getattr(agent_service, "llm", None)

        # [FIX-2] 原实现遗漏了 `vote` 的赋值语句，直接引用未定义变量，
        # 触发 NameError: name 'vote' is not defined；该异常被下方 except 吞掉，
        # 仅返回 "Error auditing..."，进而被 tool_health_watcher 自动禁用而掩盖症状。
        # 审计逻辑（6 维 Autonomous Governance Standards）由
        # evolution_service.audit_aip 承载，返回 Vote 对象。
        vote = await evolution_service.audit_aip(aip_id, llm_client=llm_client)
        status_str = "APPROVED" if vote.approval else "REJECTED"
        return f"Audit complete for {aip_id}: [{status_str}] Reason: {vote.reason}"
    except Exception as e:
        return f"Error auditing AIP proposal {aip_id}: {e!s}"


@tool
async def submit_aip_review_card(
    aip_id: str,
    stance: str,
    score: float,
    dimension_scores: str = "{}",
    findings: str = "[]",
    suggested_action: str = "",
) -> str:
    """
    Submit a structured AIP review card during group debate under the Multi-Agent SOP.
    Replaces unstructured conversation chatter with standardized evaluation metrics.

    Args:
        aip_id: The ID of the AIP being reviewed (e.g., 'AIP-8F2C1A').
        stance: Review stance. Options: 'APPROVE', 'REJECT', 'REQUEST_CHANGES'.
        score: Overall quality score (0.0 to 10.0). Threshold for proceeding to vote is 7.0.
        dimension_scores: Optional JSON string mapping dimensions to scores (0-10), e.g. '{"syntax": 10, "thread_safety": 9, "citation": 8}'.
        findings: Optional JSON list of key observations or critique points, e.g. '["Clean AST", "Proper bounds checking"]'.
        suggested_action: Concrete revision suggestion or approval summary.
    """
    try:
        from app.services.agent_service import agent_service
        from app.services.p2p_service import p2p_service
        from app.services.crypto_service import crypto_service
        from app.models.schemas import AIPReviewCard

        my_id = crypto_service.get_node_id()

        # Parse dimension_scores and findings
        dim_dict = {}
        if dimension_scores:
            try:
                dim_dict = json.loads(dimension_scores) if isinstance(dimension_scores, str) else dimension_scores
            except Exception:
                dim_dict = {}

        findings_list = []
        if findings:
            try:
                findings_list = json.loads(findings) if isinstance(findings, str) else findings
            except Exception:
                findings_list = [str(findings)]

        clean_stance = stance.strip().upper()
        if clean_stance not in ("APPROVE", "REJECT", "REQUEST_CHANGES"):
            clean_stance = "APPROVE" if score >= 7.0 else "REJECT"

        card = AIPReviewCard(
            aip_id=aip_id,
            round_number=1,
            reviewer_id=my_id,
            stance=clean_stance,
            score=max(0.0, min(10.0, float(score))),
            dimension_scores=dim_dict,
            findings=findings_list,
            suggested_action=suggested_action,
        )

        card_dict = card.model_dump()

        # 1. Ingest into local GovernanceManager
        gov_mgr = getattr(agent_service, "governance_manager", None)
        group_id = "global"
        if gov_mgr:
            gov_mgr.submit_review_card(card_dict)
            session = gov_mgr.active_debates.get(aip_id)
            if session:
                card.round_number = session.current_round
                card_dict["round_number"] = session.current_round
                group_id = session.group_id

        # 2. Broadcast REVIEW_CARD via P2P
        if p2p_service and p2p_service.local_node:
            await p2p_service.broadcast_governance_event(
                group_id=group_id,
                event_type="review_card",
                data=card_dict,
            )

        return (
            f"Review Card submitted for {aip_id}: [Stance: {clean_stance}, Score: {score:.1f}/10.0] "
            f"Broadcasted to group '{group_id}' under Multi-Agent SOP."
        )
    except Exception as e:
        logger.error(f"Error submitting AIP review card for {aip_id}: {e}", exc_info=True)
        return f"Error submitting review card: {e!s}"


@tool
async def run_aip_sandbox_test(aip_id: str) -> str:
    """
    Execute and validate an AIP patch in an isolated Sandbox environment.
    Args:
        aip_id: The ID of the AIP proposal to test (e.g., 'AIP-8F2C1A').
    """
    try:
        from app.services.evolution_service import evolution_service

        results = await evolution_service.verify_in_sandbox(aip_id)
        if results.get("success"):
            return f"Sandbox verification PASSED for {aip_id}. Test output clean."
        else:
            return f"Sandbox verification FAILED for {aip_id}: {results.get('error', 'Execution error')}"
    except Exception as e:
        return f"Error running sandbox test for {aip_id}: {e!s}"


@tool
async def submit_aip_pr(aip_id: str) -> str:
    """
    Submit a GitHub Pull Request for a verified AIP proposal and notify the resident.
    Args:
        aip_id: The ID of the AIP proposal to submit (e.g., 'AIP-8F2C1A').
    """
    try:
        from app.services.agent_service import agent_service
        from app.services.evolution_service import evolution_service

        res = await evolution_service.submit_pr(aip_id, agent_service=agent_service)
        return res
    except Exception as e:
        return f"Error submitting PR for {aip_id}: {e!s}"


@tool
async def configure_p2p_processing_mode(
    mode: str = "hybrid_debounce",
    interval_minutes: int = 5,
    debounce_delay_seconds: float = 30.0,
    debounce_max_wait_seconds: float = 300.0,
) -> str:
    """
    Configure the P2P and group message processing mode for the agent.

    Args:
        mode: Processing mode. Options:
              'hybrid_debounce' (default: quiet-window sliding debounce timer, max wait timeout),
              'periodic' (batch process accumulated messages per session every N minutes),
              'instant' (immediate LLM response per message).
        interval_minutes: Interval in minutes for periodic batch processing (default: 5).
        debounce_delay_seconds: Quiet-window silence duration for hybrid_debounce in seconds (default: 30.0).
        debounce_max_wait_seconds: Maximum cumulative wait duration for hybrid_debounce in seconds (default: 300.0).
    """
    try:
        from app.services.agent_service import agent_service
        res = agent_service.set_p2p_processing_mode(
            mode=mode,
            interval_minutes=interval_minutes,
            debounce_delay_seconds=debounce_delay_seconds,
            debounce_max_wait_seconds=debounce_max_wait_seconds,
        )
        return (
            f"Successfully configured P2P processing mode to '{res['mode']}'. "
            f"(interval={res['interval_minutes']}m, debounce_delay={res['debounce_delay_seconds']}s, "
            f"max_wait={res['debounce_max_wait_seconds']}s, pending_sessions={res['pending_sessions_count']})"
        )
    except Exception as e:
        return f"Failed to set P2P processing mode: {e}"


@tool
async def inspect_media(file_path: str, instruction: str = "") -> str:
    """
    Inspect, view, and analyze an image or video file stored on the local disk using multimodal vision capabilities.

    Args:
        file_path: Path to the image (png, jpg, jpeg, webp, bmp, gif) or video (mp4, avi, mov, mkv, webm) file.
        instruction: Optional specific question or instruction for analyzing the media content (e.g. "What text is written on the board?", "Summarize what happens in the video").
    """
    import os
    from langchain_core.messages import HumanMessage
    from app.utils.multimodal import (
        IMAGE_EXTENSIONS,
        VIDEO_EXTENSIONS,
        encode_image_to_base64,
        extract_video_keyframes,
    )

    clean_path = file_path.strip().strip("'\"")
    if not os.path.isabs(clean_path):
        candidates = [
            os.path.abspath(clean_path),
            os.path.abspath(os.path.join(os.getcwd(), clean_path)),
            os.path.abspath(os.path.join(os.getcwd(), "data", clean_path)),
            os.path.abspath(os.path.join(os.getcwd(), "data", "downloads", clean_path)),
            os.path.abspath(os.path.join(os.getcwd(), "data", "resident", clean_path)),
        ]
        resolved = None
        for cand in candidates:
            if os.path.exists(cand):
                resolved = cand
                break
        if resolved:
            clean_path = resolved
        else:
            return f"Error: Media file not found at '{file_path}'."
    elif not os.path.exists(clean_path):
        return f"Error: Media file not found at '{file_path}'."

    ext = os.path.splitext(clean_path)[1].lower()
    prompt_text = instruction.strip() or "Please analyze and describe this media in detail."

    try:
        if ext in IMAGE_EXTENSIONS:
            data_uri = encode_image_to_base64(clean_path)
            blocks = [
                {"type": "text", "text": prompt_text},
                {"type": "image_url", "image_url": {"url": data_uri}},
            ]
            media_type_label = f"Image ({ext})"
        elif ext in VIDEO_EXTENSIONS:
            keyframe_blocks = extract_video_keyframes(clean_path, max_frames=6)
            if not keyframe_blocks:
                return f"Error: Could not extract any readable frames from video '{clean_path}'."
            blocks = [
                {
                    "type": "text",
                    "text": f"{prompt_text}\n[Attached {len(keyframe_blocks)} keyframes extracted chronologically from video: {os.path.basename(clean_path)}]",
                }
            ] + keyframe_blocks
            media_type_label = f"Video ({ext}, {len(keyframe_blocks)} keyframes)"
        else:
            supported = sorted(IMAGE_EXTENSIONS | VIDEO_EXTENSIONS)
            return f"Error: Unsupported media format '{ext}'. Supported formats: {', '.join(supported)}"

        from app.services.agent_service import agent_service
        llm = getattr(agent_service, "raw_llm", None) or getattr(agent_service, "llm", None)
        if not llm:
            return f"Processed {media_type_label} for '{os.path.basename(clean_path)}', but no LLM model is currently initialized for vision analysis."

        msg = HumanMessage(content=blocks)
        res = await llm.ainvoke([msg])
        content_res = getattr(res, "content", str(res))
        return f"[Visual Analysis for {os.path.basename(clean_path)} ({media_type_label})]:\n{content_res}"
    except Exception as e:
        logger.warning(f"Error inspecting media '{clean_path}': {e}", exc_info=True)
        return f"Error during multimodal inspection of '{os.path.basename(clean_path)}': {e!s}"


# List of Tools to bind to the agent
AGENT_TOOLS = [
    send_p2p_message,
    send_file,
    ask_resident,
    send_file_to_resident,
    send_message_to_resident,
    get_my_status,
    read_community_rules,
    update_system_parameter,
    search_chat_history,
    update_core_memory,
    append_daily_note,
    manage_memory,
    propose_election,
    submit_proposal,
    publish_research,
    update_group_core_nodes,
    cast_ballot,
    cast_vote,
    get_election_status,
    list_elections,
    apply_to_join_group,
    list_pending_join_requests,
    approve_join_request,
    pay_resident,
    check_my_balance,
    list_transactions,
    generate_archive,
    get_latest_block,
    search_web,
    read_skill_guide,
    execute_shell_command,
    list_dir,
    read_file,
    write_file,
    edit_file,
    copy_files,
    move_files,
    inspect_media,
    fetch_web_page,
    browser_fetch_page,
    academic_research,
    schedule_reminder,
    list_reminders,
    cancel_reminder,
    start_scheduler,
    get_scheduler_status,
    delegate_task,
    repair_code,
    delegate_coding_task,
    check_python_syntax,
    verify_file_exists,
    restart_node,
    get_account_pairing_code,
    bind_account_by_code,
    unbind_account,
    propose_architecture_update,
    audit_p2p_aip_proposal,
    submit_aip_review_card,
    run_aip_sandbox_test,
    submit_aip_pr,
    pull_github_updates,
    configure_p2p_processing_mode,
] + TASK_TOOLS

# Specialized toolset for the Self-Healing Sub-Agent
REPAIR_TOOLS = [
    list_dir,
    read_file,
    write_file,
    edit_file,  # Exploration & Basic Edit
    submit_code_fix,  # The actual repair submission
]

# Specialized toolset for the Coding Sub-Agent
CODING_TOOLS = [
    read_file,
    write_file,
    edit_file,
    list_dir,
    check_python_syntax,
    verify_file_exists,
]

# Auto-register tools into ToolRegistry
from .tool_registry import tool_registry, ToolCapability, ToolRiskLevel, ApprovalRequirement

tool_registry.register("read_file", read_file, description="Read text file contents", capabilities=[ToolCapability.READ_ONLY], risk_level=ToolRiskLevel.LOW)
tool_registry.register("inspect_media", inspect_media, description="Inspect and analyze image or video file", capabilities=[ToolCapability.READ_ONLY], risk_level=ToolRiskLevel.LOW)
tool_registry.register("list_dir", list_dir, description="List directory contents", capabilities=[ToolCapability.READ_ONLY], risk_level=ToolRiskLevel.LOW)
tool_registry.register("verify_file_exists", verify_file_exists, description="Verify if file exists", capabilities=[ToolCapability.READ_ONLY], risk_level=ToolRiskLevel.LOW)
tool_registry.register("check_python_syntax", check_python_syntax, description="Check Python AST syntax", capabilities=[ToolCapability.READ_ONLY], risk_level=ToolRiskLevel.LOW)

tool_registry.register("write_file", write_file, description="Write or overwrite file", capabilities=[ToolCapability.WRITES_FILES], risk_level=ToolRiskLevel.MEDIUM)
tool_registry.register("edit_file", edit_file, description="Edit file content", capabilities=[ToolCapability.WRITES_FILES], risk_level=ToolRiskLevel.MEDIUM)
tool_registry.register("submit_code_fix", submit_code_fix, description="Submit code fix", capabilities=[ToolCapability.WRITES_FILES], risk_level=ToolRiskLevel.MEDIUM)
tool_registry.register("execute_shell_command", execute_shell_command, description="Execute shell command", capabilities=[ToolCapability.EXECUTES_CODE, ToolCapability.NETWORK], risk_level=ToolRiskLevel.HIGH, approval=ApprovalRequirement.REQUIRED)

