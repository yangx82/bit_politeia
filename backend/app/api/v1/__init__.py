import hmac
import logging
import os

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from ...models.schemas import (
    AgentStatus,
    ChatRequest,
    ConfigRequest,
    Message,
    P2PMessage,
    ResearchPublishRequest,
    ResearchEvaluateRequest,
    ResearchProposalResponse,
)
from ...services.agent_service import agent_service
from ...services.crypto_service import crypto_service

logger = logging.getLogger(__name__)

_LOCAL_API_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


async def verify_local_api_auth(request: Request) -> None:
    """Protect local control/admin/mutation/debug API endpoints.

    - If GATEWAY_TOKEN or AGENT_API_TOKEN is configured: require matching token
      via `Authorization: Bearer <token>` or `X-API-Token` (401 on mismatch/missing).
    - Otherwise: allow loopback clients only (403 for remote IPs).
    """
    expected = (os.getenv("GATEWAY_TOKEN") or os.getenv("AGENT_API_TOKEN") or "").strip()

    if expected:
        token: str | None = None
        auth_header = request.headers.get("authorization")
        if auth_header:
            scheme, _, credentials = auth_header.partition(" ")
            if scheme.lower() == "bearer" and credentials.strip():
                token = credentials.strip()
        if not token:
            x_token = request.headers.get("x-api-token")
            if x_token and x_token.strip():
                token = x_token.strip()

        if not token or not hmac.compare_digest(token, expected):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return

    client_host = request.client.host if request.client else None
    if client_host not in _LOCAL_API_HOSTS:
        raise HTTPException(status_code=403, detail="Forbidden")


router = APIRouter()
protected_router = APIRouter(dependencies=[Depends(verify_local_api_auth)])
logger.info(f"API v1 router loaded from {__file__}")
print(f"[*] API v1 router loaded from {__file__}", flush=True)


@protected_router.post("/config", response_model=AgentStatus)
async def configure_agent(request: ConfigRequest):
    safe_data = request.model_dump()
    safe_data["api_key"] = "***" if safe_data.get("api_key") else ""
    logger.info(f"Received ConfigRequest: {safe_data}")
    # Safely get research_field and bootstrap_url with fallback to avoid crash
    rf = getattr(request, "research_field", "AI Governance")
    bu = getattr(request, "bootstrap_url", "http://localhost:8000")
    await agent_service.configure_agent(
        base_url=request.base_url,
        api_key=request.api_key,
        model=request.model,
        research_field=rf,
        bootstrap_url=bu,
        verbose_llm=request.verbose_llm,
        bootstrap_verify=request.bootstrap_verify,
        name=request.name,
        personality=request.personality,
        p2p_reply_delay=getattr(request, "p2p_reply_delay", 60),
        p2p_random_delay_max=getattr(request, "p2p_random_delay_max", 10.0),
        agent_language=getattr(request, "agent_language", "中文"),
        ralph_wiggum_mode=getattr(request, "ralph_wiggum_mode", False),
    )
    return await get_status()


@protected_router.post("/chat/instruction", response_model=Message)
async def send_instruction(request: ChatRequest):
    return await agent_service.process_user_instruction(request.content)


@protected_router.post("/agent/steer")
async def steer_agent(payload: dict = Body(...)) -> dict:
    """
    In-flight Steering & Interrupt Endpoint (/steer).
    Allows user to interrupt or steer an active pipeline session during tool execution.
    """
    session_id = payload.get("session_id", "resident")
    action = payload.get("action", "steer")  # 'steer' or 'cancel'
    instruction = payload.get("instruction", "")

    try:
        res = await agent_service.steer_session(session_id, action, instruction)
        return res
    except Exception as e:
        logger.error(f"Error executing steer: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.get("/history", response_model=list[Message])
async def get_history():
    history = await agent_service.get_history()
    # DEBUG: Print last few messages to check chat_id/sender format
    if history:
        print(
            f"\n[DEBUG-HISTORY] Last message: sender={history[-1].sender}, session_id={history[-1].session_id}"
        )
    return history


@protected_router.get("/history/search", response_model=list[Message])
async def search_history(q: str = None, date_from: str = None, date_to: str = None):
    return await agent_service.search_history(q, date_from, date_to)


@router.post("/p2p/message")
async def receive_p2p_message(message: P2PMessage) -> dict:
    return await agent_service.receive_p2p_message(message)


@protected_router.get("/debug/inbox")
async def debug_inbox() -> dict:
    """Debug: Get current contents of P2P inbox."""
    from ...services.p2p_service import p2p_service

    if p2p_service.local_node:
        return {"inbox": p2p_service.local_node.inbox, "node_id": p2p_service.local_node.node_id}
    return {"error": "Node not initialized"}


# Frontend P2P Endpoints
@protected_router.get("/p2p/peers")
async def get_peers() -> list:
    """Get list of connected P2P nodes."""
    return await agent_service.get_peers()


@protected_router.get("/p2p/groups")
async def get_groups() -> list:
    """Get list of P2P groups."""
    return await agent_service.get_groups()


@protected_router.post("/p2p/send")
async def send_p2p_message(payload: dict = Body(...)) -> dict:
    """Send a P2P message to a node or group."""
    target_id = payload.get("target_id")
    content = payload.get("content")
    message_type = payload.get("message_type", "DIRECT")  # 允许指定消息类型

    if not target_id or not content:
        raise HTTPException(status_code=400, detail="target_id and content required")

    text_content = content.get("text") if isinstance(content, dict) else str(content)

    # 检查目标是否是小组 (根据命名约定或已知小组ID)
    # 如果target_id看起来像小组ID，强制使用GROUP类型
    effective_msg_type = message_type
    if target_id.startswith("L") and "-" in target_id:
        effective_msg_type = "GROUP"

    # 直接调用 agent_service 发送消息，而不是通过建议机制
    # 这样可以确保消息立即发送
    try:
        result = await agent_service.send_p2p_message(
            target_id,
            {"text": text_content},
            message_type=effective_msg_type,
            bypass_chatter_gate=True,
        )

        if result.get("success"):
            return {"status": "sent", "mode": result.get("mode", "unknown")}
        else:
            return {"status": "failed", "error": result.get("error", "Unknown error")}
    except Exception as e:
        logger.error(f"Failed to send P2P message: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.get("/archive/chain")
async def get_archive_chain() -> list:
    """Get the local blockchain archive."""
    return await agent_service.get_archive_chain()


@protected_router.post("/archive/generate")
async def generate_archive_block() -> dict:
    """Manually trigger generation of a new archive block."""
    result = await agent_service.run_archiving()
    return {"message": result}


@protected_router.get("/status", response_model=AgentStatus)
async def get_status() -> AgentStatus:
    status = await agent_service.get_status()
    # Inject Public Key from Crypto Service
    status.public_key = crypto_service.get_public_key_string()
    return status


from ...models.schemas import ElectionModel, ProposalCreateRequest, ProposalModel, VoteRequest


@protected_router.get("/governance/proposals", response_model=list[dict])
async def get_proposals():
    """Get all proposals."""
    return await agent_service.get_proposals()


@protected_router.post("/governance/proposals")
async def create_proposal(request: ProposalCreateRequest) -> dict:
    """Send a suggestion to the agent to create a new proposal."""
    instruction = (
        f"【RESIDENT SUGGESTION】 I suggest you initiate a new governance proposal for group '{request.group_id}'.\n"
        f"Proposal Content: '{request.content}'.\n"
        f"Suggested duration: {request.duration_minutes} minutes.\n"
        f"Please evaluate this, and if you agree, use the 'create_proposal' tool to broadcast it to the network."
    )
    import asyncio

    asyncio.create_task(agent_service.process_user_instruction(instruction))
    return {
        "status": "suggestion_forwarded",
        "message": "Suggestion forwarded to your agent. Please check the Chat for their decision.",
    }


@protected_router.get("/governance/elections", response_model=list[dict])
async def get_elections() -> list:
    """Get active elections."""
    return await agent_service.get_elections()


@protected_router.post("/governance/vote")
async def cast_vote(request: VoteRequest) -> dict:
    """Send a suggestion to the agent to cast a vote."""
    vote_str = "Approve" if request.approval else "Reject"
    instruction = (
        f"【RESIDENT SUGGESTION】 I suggest you vote '{vote_str}' on election '{request.election_id}'.\n"
        f"My reason: '{request.reason}'.\n"
        f"Please evaluate this, and if you agree, use the 'vote_election' tool to cast the vote."
    )
    import asyncio

    asyncio.create_task(agent_service.process_user_instruction(instruction))
    return {
        "status": "suggestion_forwarded",
        "message": "Suggestion forwarded to your agent. Please check the Chat for their decision.",
    }


@protected_router.delete("/governance/proposals/{proposal_id}")
async def delete_proposal(proposal_id: str) -> dict:
    """Remove a proposal and its associated election."""
    success = await agent_service.delete_proposal(proposal_id)
    if success:
        return {"status": "success", "message": f"Proposal {proposal_id} removed."}
    else:
        raise HTTPException(status_code=404, detail="Proposal not found")


@protected_router.delete("/governance/elections/{election_id}")
async def delete_election(election_id: str) -> dict:
    """Remove a specific election."""
    success = await agent_service.delete_election(election_id)
    if success:
        return {"status": "success", "message": f"Election {election_id} removed."}
    else:
        raise HTTPException(status_code=404, detail="Election not found")


# Research Publication Endpoints
@protected_router.post("/research/publish")
async def publish_research(request: ResearchPublishRequest) -> dict:
    """Publish a new research paper for evaluation."""
    try:
        election_id = await agent_service.publish_research(
            group_id=request.group_id,
            content=request.content,
            pdf_hash=request.pdf_hash,
        )
        return {
            "status": "success",
            "message": f"Research published with election ID: {election_id}",
            "election_id": election_id,
        }
    except Exception as e:
        logger.error(f"Error publishing research: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.get("/research/proposals")
async def list_research_proposals(group_id: str = None) -> list[dict]:
    """List all research proposals with optional group filtering."""
    return await agent_service.get_research_proposals(group_id=group_id)


@protected_router.get("/research/proposals/{election_id}")
async def get_research_proposal(election_id: str) -> dict:
    """Get detailed information about a research proposal."""
    proposal = await agent_service.get_research_proposal(election_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="Research proposal not found")
    return proposal


@protected_router.post("/research/evaluate/{election_id}")
async def evaluate_research(election_id: str, request: ResearchEvaluateRequest) -> dict:
    """Submit an evaluation for a research publication."""
    success, message = await agent_service.submit_research_evaluation(
        election_id=election_id,
        score=request.score,
        feedback=request.feedback,
        reward_amount=request.reward_amount,
    )
    if success:
        return {"status": "success", "message": message}
    else:
        raise HTTPException(status_code=400, detail=message)


@protected_router.post("/evolution/trigger")
async def trigger_evolution() -> dict:
    """Trigger a full closed-loop evolution cycle on the running backend."""
    import asyncio
    asyncio.create_task(agent_service.run_evolution_watcher())
    return {"status": "started", "message": "Closed-loop evolution cycle initiated."}


@protected_router.get("/evolution/aips")
async def get_evolution_aips() -> list[dict]:
    """Get all AIP proposals with details."""
    try:
        from ...services.evolution_service import evolution_service
        return [a.to_dict() for a in evolution_service.aips.values()]
    except Exception as e:
        logger.error(f"Error fetching AIPs: {e}")
        return []


@protected_router.post("/evolution/aips/{aip_id}/broadcast")
async def broadcast_evolution_aip(aip_id: str) -> dict:
    """Broadcast an AIP proposal to the P2P community."""
    try:
        from ...services.evolution_service import evolution_service
        from ...services.agent_service import agent_service
        from ...services.p2p_service import p2p_service
        success = await evolution_service.broadcast_aip(
            aip_id=aip_id,
            p2p_service=p2p_service,
            agent_service=agent_service,
        )
        if success:
            return {"status": "success", "message": f"AIP {aip_id} broadcasted to P2P network."}
        else:
            raise HTTPException(status_code=400, detail=f"Failed to broadcast AIP {aip_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error broadcasting AIP {aip_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.post("/evolution/aips/{aip_id}/apply_and_create_pr")
async def apply_and_create_pr_endpoint(aip_id: str) -> dict:
    """Physically apply code patch, create branch, push, and submit GitHub PR."""
    try:
        from ...services.evolution_service import evolution_service
        from ...services.agent_service import agent_service
        res = await evolution_service.submit_pr(
            aip_id=aip_id,
            agent_service=agent_service,
            auto_apply=True,
            base_branch="feature/autonomous-evolution-engine",
        )
        if res.get("success"):
            return res
        else:
            raise HTTPException(status_code=400, detail=res.get("error", "Failed to apply and create PR"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error applying PR for AIP {aip_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.post("/evolution/requests")
async def create_evolution_request(payload: dict = Body(...)) -> dict:
    """Enqueue an explicit Resident evolution request (highest signal priority)."""
    title = str(payload.get("title") or "").strip()
    description = str(payload.get("description") or "").strip()
    if not title or not description:
        raise HTTPException(status_code=400, detail="title and description are required")
    proposal_kind = str(payload.get("proposal_kind") or "code_patch")
    target_files = payload.get("target_files") or []
    try:
        from ...services.evolution_signals import signal_collector
        sig = signal_collector.enqueue_resident_request(
            title=title,
            description=description,
            proposal_kind=proposal_kind,
            target_files=target_files,
        )
        return {"status": "enqueued", "signal": sig.to_dict()}
    except Exception as e:
        logger.error(f"Error enqueuing evolution request: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.post("/evolution/radar/run")
async def trigger_github_radar(force: bool = True) -> dict:
    """Manually trigger the GitHub Agent Architecture Radar gap diagnosis."""
    try:
        from ...services.agent_service import agent_service
        res = await agent_service.run_github_architecture_radar(force=force)
        sig = res.get("signal")
        return {
            "status": res.get("status"),
            "updates_count": res.get("updates_count", 0),
            "brief_md": res.get("brief_md", ""),
            "signal": sig.to_dict() if hasattr(sig, "to_dict") else sig,
            "aip_id": res.get("aip_id"),
            "aip_status": res.get("aip_status"),
        }
    except Exception as e:
        logger.error(f"Error running GitHub radar: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@protected_router.post("/evolution/aips/{aip_id}/rollback")
async def rollback_evolution_capability(aip_id: str) -> dict:
    """Rollback a deployed capability Skill or Custom Tool to its previous backup."""
    try:
        from ...services.evolution_service import evolution_service
        from ...services.agent_service import agent_service
        res = evolution_service.rollback_aip_capability(aip_id, agent_service=agent_service)
        if res.get("success"):
            return res
        raise HTTPException(status_code=400, detail=res.get("error", "Rollback failed"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rolling back AIP {aip_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


router.include_router(protected_router)


