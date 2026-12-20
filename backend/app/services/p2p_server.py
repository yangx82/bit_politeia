import logging
import os
import subprocess
from typing import Any

import uvicorn
from fastapi import Body, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware

from ..p2p_community.bootstrap_client import NodeRegistration
from ..utils.env_utils import load_dotenv_safe
from .bootstrap_service import (
    bootstrap_service,
    is_valid_pem_public_key,
    verify_bootstrap_request_signature,
)

# Load Environment Variables from .env
load_dotenv_safe()

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("BootstrapServer")

app = FastAPI(title="Bit-Politeia Bootstrap Server")

# Global safety toggle for node removal
# Global tunnel state
ALLOW_NODE_REMOVAL = os.getenv("BOOTSTRAP_ALLOW_NODE_REMOVAL", "false").lower() == "true"
FRPS_PROCESS: subprocess.Popen | None = None
FRPS_TOKEN = os.getenv("FRPS_TOKEN", "").strip()
FRPS_BIND_PORT = int(os.getenv("FRPS_BIND_PORT", "7000"))
# Public IP of this server for tunnel connections
PUBLIC_IP = os.getenv("BOOTSTRAP_PUBLIC_IP", "127.0.0.1")

from contextlib import asynccontextmanager

# Enable CORS for frontend communication
cors_origins = os.getenv("CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False if "*" in cors_origins else True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize the bootstrap service on startup
    logger.info("Initializing BootstrapService...")
    try:
        bootstrap_service.initialize()
        logger.info("BootstrapService initialization complete.")

        # Start frps if binary exists
        start_frps()
    except Exception as e:
        logger.error(f"FATAL: Failed to initialize BootstrapService or frps: {e}")
        import traceback

        logger.error(traceback.format_exc())
    yield
    # Cleanup on shutdown (if needed)
    logger.info("Shutting down BootstrapServer...")
    stop_frps()


def get_frps_path():
    # Check project bin directory first
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bin_dir = os.path.join(base_dir, "bin")

    # Platform dependent extension
    ext = ".exe" if os.name == "nt" else ""
    path = os.path.join(bin_dir, f"frps{ext}")

    if os.path.exists(path):
        return path

    # Fallback to PATH
    import shutil

    return shutil.which(f"frps{ext}")


def generate_frps_config():
    port_start = int(os.getenv("BOOTSTRAP_TUNNEL_PORT_START", "60000"))
    port_end = int(os.getenv("BOOTSTRAP_TUNNEL_PORT_END", "61000"))

    config_content = f"""
bindPort = {FRPS_BIND_PORT}
auth.token = "{FRPS_TOKEN}"

# Optional: Enable dashboard for monitoring
# webServer.port = 7500
# webServer.user = "admin"
# webServer.password = "admin"

allowPorts = [
  {{ start = {port_start}, end = {port_end} }}
]
"""
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    config_path = os.path.join(base_dir, "frps.toml")
    with open(config_path, "w") as f:
        f.write(config_content)
    return config_path


def start_frps():
    global FRPS_PROCESS
    if not FRPS_TOKEN or not FRPS_TOKEN.strip():
        logger.warning(
            "[Tunnel] FRPS_TOKEN is not configured; skipping frps startup (tunnel service disabled)."
        )
        return
    frps_path = get_frps_path()
    if not frps_path:
        logger.warning(
            "[Tunnel] frps binary not found. Tunnels will not be available. Put frps in backend/bin/"
        )
        return

    config_path = generate_frps_config()
    logger.info(f"[Tunnel] Starting frps using {frps_path} with config {config_path}")

    try:
        # Start in background
        FRPS_PROCESS = subprocess.Popen(
            [frps_path, "-c", config_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        # We don't want to block, so we'll just let it run.
        logger.info(f"[Tunnel] frps started (PID: {FRPS_PROCESS.pid})")
    except Exception as e:
        logger.error(f"[Tunnel] Failed to start frps: {e}")


def stop_frps():
    global FRPS_PROCESS
    if FRPS_PROCESS:
        logger.info(f"[Tunnel] Stopping frps (PID: {FRPS_PROCESS.pid})...")
        FRPS_PROCESS.terminate()
        try:
            FRPS_PROCESS.wait(timeout=5)
        except subprocess.TimeoutExpired:
            FRPS_PROCESS.kill()
        logger.info("[Tunnel] frps stopped.")


app.router.lifespan_context = lifespan


@app.get("/")
async def root():
    return {"status": "running", "service": "Bit-Politeia Bootstrap"}


@app.get("/topology")
async def get_topology(node_id: str | None = None) -> dict:
    """Get full network topology and optionally update heartbeat."""
    return bootstrap_service.get_topology_info(node_id=node_id)


@app.get("/rules")
async def get_rules() -> dict[str, Any]:
    """Get community rules/constitution."""
    return bootstrap_service.get_community_rules()


def _require_signed_peer_request(
    node_id: str,
    action: str,
    signed_payload: dict[str, Any],
    timestamp: Any,
    signature: Any,
) -> None:
    """Fail-closed auth check verifying a peer request against its registered PEM key."""
    if timestamp is None or not isinstance(signature, str) or not signature.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing required request timestamp or signature",
        )
    peer = bootstrap_service._peers.get(node_id)
    if peer is None or not is_valid_pem_public_key(peer.public_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Node not registered with a valid public key",
        )
    ok, reason = verify_bootstrap_request_signature(
        node_id=node_id,
        action=action,
        payload=signed_payload,
        timestamp=timestamp,
        signature=signature,
        public_key=peer.public_key,
    )
    if ok is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Signature verification failed: {reason}",
        )


@app.post("/register")
async def register_node(registration: dict = Body(...)) -> dict[str, bool]:
    """Register a new node."""
    try:
        # Convert dict to NodeRegistration dataclass
        reg_obj = NodeRegistration(
            node_id=registration.get("node_id"),
            public_key=registration.get("public_key"),
            ip_address=registration.get("ip_address"),
            port=registration.get("port"),
            group_id=registration.get("group_id"),
            name=registration.get("name"),
        )
        if not isinstance(reg_obj.node_id, str) or not reg_obj.node_id.strip():
            raise HTTPException(status_code=400, detail="node_id required")
        if not is_valid_pem_public_key(reg_obj.public_key):
            raise HTTPException(status_code=400, detail="Invalid PEM public_key")

        existing = bootstrap_service._find_peer_case_insensitive(reg_obj.node_id)
        if existing is not None and is_valid_pem_public_key(existing.public_key):
            if reg_obj.public_key.strip() != existing.public_key.strip():
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Public key mismatch for existing node_id",
                )

        signature = registration.get("signature")
        timestamp = registration.get("timestamp")
        if signature is not None:
            ok, reason = verify_bootstrap_request_signature(
                node_id=reg_obj.node_id,
                action="register",
                payload=reg_obj.to_dict(),
                timestamp=timestamp,
                signature=signature,
                public_key=reg_obj.public_key,
            )
            if ok is not True:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Invalid registration signature: {reason}",
                )

        success = bootstrap_service.register_node(
            reg_obj, signature=signature, timestamp=timestamp
        )
        return {"success": success}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Registration failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))





@app.get("/groups/{group_id}/pending")
async def get_pending_joins(group_id: str) -> dict[str, Any]:
    """Get pending join requests for a group."""
    pending = bootstrap_service.get_pending_joins(group_id)
    return {"pending": [r.to_dict() for r in pending]}


@app.post("/groups/{group_id}/approve")
async def approve_node(group_id: str, payload: dict = Body(...)) -> dict[str, bool]:
    """Approve a node's join request."""
    node_id = payload.get("node_id")
    approver_id = payload.get("approver_id")
    if not node_id or not approver_id:
        raise HTTPException(status_code=400, detail="node_id and approver_id required")

    _require_signed_peer_request(
        node_id=approver_id,
        action="approve_join",
        signed_payload={"group_id": group_id, "node_id": node_id},
        timestamp=payload.get("timestamp"),
        signature=payload.get("signature"),
    )

    success = bootstrap_service.approve_node_join(group_id, node_id, approver_id)
    return {"success": success}


@app.post("/groups/{group_id}/rankings")
async def set_rankings(group_id: str, payload: dict = Body(...)) -> dict[str, bool]:
    """Set node rankings for a group."""
    rankings = payload.get("rankings")
    requester_id = payload.get("requester_id")
    if rankings is None or not requester_id:
        raise HTTPException(status_code=400, detail="rankings and requester_id required")

    _require_signed_peer_request(
        node_id=requester_id,
        action="set_rankings",
        signed_payload={"group_id": group_id, "rankings": rankings},
        timestamp=payload.get("timestamp"),
        signature=payload.get("signature"),
    )

    success = bootstrap_service.set_group_rankings(group_id, rankings, requester_id)
    return {"success": success}


@app.post("/groups/{group_id}/core-nodes")
async def set_core_nodes(group_id: str, payload: dict = Body(...)) -> dict[str, bool]:
    """Update core nodes for a group."""
    core_nodes = payload.get("core_nodes")
    requester_id = payload.get("requester_id")
    if core_nodes is None or not requester_id:
        raise HTTPException(status_code=400, detail="core_nodes and requester_id required")

    _require_signed_peer_request(
        node_id=requester_id,
        action="set_core_nodes",
        signed_payload={"group_id": group_id, "core_nodes": core_nodes},
        timestamp=payload.get("timestamp"),
        signature=payload.get("signature"),
    )

    success = bootstrap_service.update_group_core_nodes(group_id, core_nodes, requester_id)
    return {"success": success}


@app.get("/groups/{group_id}/candidates")
async def get_candidates(group_id: str) -> dict[str, list[str]]:
    """Get candidate suggestions for a core node election based on reputation."""
    candidates = bootstrap_service.get_election_candidates(group_id)
    return {"candidates": candidates}


@app.post("/tunnel/v1/request")
async def request_tunnel(payload: dict = Body(...)) -> dict[str, Any]:
    """Allocate a tunnel port and return frps connection info."""
    if not FRPS_TOKEN or not FRPS_TOKEN.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tunnel service disabled: FRPS_TOKEN not configured",
        )

    node_id = payload.get("node_id")
    if not node_id:
        raise HTTPException(status_code=400, detail="node_id required")

    _require_signed_peer_request(
        node_id=node_id,
        action="tunnel_request",
        signed_payload={},
        timestamp=payload.get("timestamp"),
        signature=payload.get("signature"),
    )

    port = bootstrap_service.allocate_tunnel_port(node_id)
    if not port:
        raise HTTPException(status_code=503, detail="No tunnel ports available")

    return {
        "success": True,
        "config": {
            "server_addr": PUBLIC_IP,
            "server_port": FRPS_BIND_PORT,
            "token": FRPS_TOKEN,
            "remote_port": port,
        },
    }


@app.get("/nodes")
async def list_nodes() -> dict[str, Any]:
    """List all currently registered nodes (for debugging)."""
    topology = bootstrap_service.get_topology_info()
    return {"nodes": topology.get("nodes", {})}


@app.delete("/nodes/{node_id}")
async def remove_node(node_id: str) -> dict[str, bool]:
    """Manually remove a node from the topology (Safety Toggle required)."""
    logger.info(f"Received request to delete node: {node_id}")
    if not ALLOW_NODE_REMOVAL:
        logger.warning(
            "Node removal blocked: Safety toggle BOOTSTRAP_ALLOW_NODE_REMOVAL=true not set."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Manual node removal is disabled on this server. Enable via BOOTSTRAP_ALLOW_NODE_REMOVAL=true",
        )

    success = bootstrap_service.unregister_node(node_id)
    if not success:
        logger.warning(f"Node removal failed: Node {node_id} not found.")
        # We explicitly return "Node not found." to distinguish from FastAPI 404
        raise HTTPException(status_code=404, detail="Node not found.")

    return {"success": True}


import json

from fastapi import WebSocket, WebSocketDisconnect

from .relay_manager import relay_manager


@app.websocket("/ws/relay/{node_id}")
async def websocket_relay(
    websocket: WebSocket,
    node_id: str,
    timestamp: str | None = None,
    signature: str | None = None,
):
    """
    WebSocket endpoint for P2P relay.
    Nodes connect here to receive messages when they are behind NAT.
    """
    connected = await relay_manager.connect(
        node_id, websocket, timestamp=timestamp, signature=signature
    )
    if not connected:
        return
    try:
        while True:
            data = await websocket.receive_text()
            # Parse message to determine target
            try:
                message = json.loads(data)

                # Handle PING/Heartbeat
                if message.get("type") == "PING":
                    await websocket.send_text(json.dumps({"type": "PONG"}))
                    continue

                # Check for standard SignedMessage format or specific relay envelope
                # Expecting SignedMessage which has 'recipient_id'
                recipient_id = message.get("recipient_id")
                msg_type = message.get("message_type")

                if recipient_id:
                    is_group = bootstrap_service.is_valid_group(recipient_id)
                    logger.info(
                        f"Relay Handler: Received {msg_type} from {node_id}. recipient={recipient_id} (IsGroup: {is_group})"
                    )

                    if is_group or (msg_type and str(msg_type).lower() == "group"):
                        # Group Broadcast (including Governance events like VOTE/PROPOSAL)
                        success = await relay_manager.broadcast_to_group(
                            node_id, recipient_id, message
                        )
                    else:
                        # Direct Relay to node
                        success = await relay_manager.route_message(node_id, recipient_id, message)

                    if not success:
                        # Send error back to sender
                        error_msg = {
                            "type": "SYSTEM_ERROR",
                            "error_code": "DELIVERY_FAILED",
                            "recipient_id": recipient_id,
                            "message_id": message.get("message_id"),  # Track which message failed
                            "content": f"Recipient {recipient_id} not reachable via relay.",
                        }
                        await websocket.send_text(json.dumps(error_msg))
                else:
                    logger.warning(
                        f"Relay: Received malformed message from {node_id} (No recipient_id or type)"
                    )

            except json.JSONDecodeError:
                logger.warning(f"Relay: Received invalid JSON from {node_id}")

    except WebSocketDisconnect:
        relay_manager.disconnect(node_id, websocket=websocket)
    except Exception as e:
        logger.error(f"Relay Error for {node_id}: {e}")
        relay_manager.disconnect(node_id, websocket=websocket)


def run_server():
    """Run the server programmatically."""
    host = os.getenv("BOOTSTRAP_HOST", "0.0.0.0")
    port = int(os.getenv("BOOTSTRAP_PORT", "8000"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
