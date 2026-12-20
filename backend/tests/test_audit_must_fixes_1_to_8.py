"""
Offline security verification tests for Audit Must-Fix #1 through #8.

Proves every single fix blocks its exact exploit/bug while preserving legitimate
behavior. Uses real RSA CryptoService keypairs in isolated tmp_path directories,
FastAPI TestClient, and zero network/LLM/repo-data side effects.
"""

from __future__ import annotations

import ast
import asyncio
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.agent import tools_fs
from app.agent.capability_policy import ExecutionOrigin, classify_origin
from app.api import gateway
from app.api import v1 as api_v1
from app.models.schemas import AgentStatus
from app.p2p_community.bootstrap_client import (
    BootstrapClient,
    GroupInfo,
    NodeRegistration,
    sign_bootstrap_request,
    verify_bootstrap_request_signature,
)
from app.p2p_community.message_protocol import MessageProtocol, MessageType
from app.p2p_community.models import Node
from app.p2p_community.relay_client import RelayClient
from app.p2p_community.tunnel_client import TunnelClient
from app.schemas.node_protocol import MessageType as GatewayMessageType
from app.services import aip_quality_gate
from app.services import bootstrap_service as bootstrap_service_mod
from app.services import p2p_server
from app.services.aip_quality_gate import ASTMutationTester, _exec_module_tests_in_subprocess
from app.services.bootstrap_service import BootstrapService
from app.services.bootstrap_storage import BootstrapStorage
from app.services.crypto_service import CryptoService
from app.services.relay_manager import relay_manager

UTC = timezone.utc
BACKEND_APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _make_client_host_middleware(app: FastAPI, client_host: str):
    """ASGI wrapper that forces scope['client'] = (client_host, 12345)."""

    async def asgi_wrapper(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = dict(scope)
            scope["client"] = (client_host, 12345)
        await app(scope, receive, send)

    return asgi_wrapper


def _make_isolated_bootstrap(tmp_path: Path, monkeypatch) -> BootstrapService:
    """Create an isolated BootstrapService backed by tmp_path SQLite and wire it into server/relay."""
    svc = BootstrapService()
    svc.storage = BootstrapStorage(db_path=str(tmp_path / "bootstrap.db"))
    svc._groups = svc.storage.load_groups()
    svc._peers = svc.storage.load_nodes()
    svc._group_members = svc.storage.load_group_members()
    svc._pending_joins = svc.storage.load_pending_joins()
    svc._tunnel_allocations = svc.storage.load_tunnel_allocations()
    if not svc._groups:
        svc._initialize_root_group()
    for gid in svc._groups:
        svc._group_members.setdefault(gid, set())
    svc._initialized = True

    monkeypatch.setattr(bootstrap_service_mod, "bootstrap_service", svc)
    monkeypatch.setattr(p2p_server, "bootstrap_service", svc)
    relay_manager.active_connections.clear()
    return svc


def _make_crypto(tmp_path: Path, name: str) -> CryptoService:
    return CryptoService(key_dir=str(tmp_path / f"keys_{name}"))


# =============================================================================
# Fix #1: Gateway WebSocket authentication & EVENT origin downgrade
# =============================================================================


def test_fix1_gateway_rejects_wrong_or_missing_token_from_127_0_0_1(monkeypatch):
    monkeypatch.setenv("GATEWAY_TOKEN", "strict-gateway-token-2026")
    app = FastAPI()
    app.include_router(gateway.router)
    wrapped = _make_client_host_middleware(app, "127.0.0.1")

    with TestClient(wrapped) as client:
        with pytest.raises(WebSocketDisconnect) as exc_wrong:
            with client.websocket_connect("/ws/gateway?token=wrong-token"):
                pass
        assert exc_wrong.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as exc_missing:
            with client.websocket_connect("/ws/gateway"):
                pass
        assert exc_missing.value.code == 1008

        with client.websocket_connect("/ws/gateway?token=strict-gateway-token-2026") as ws:
            ws.send_json({"type": GatewayMessageType.PING})
            resp = ws.receive_json()
            assert resp["type"] == GatewayMessageType.PONG


def test_fix1_gateway_unset_token_allows_loopback_and_enforces_api_key_for_remote(monkeypatch):
    monkeypatch.delenv("GATEWAY_TOKEN", raising=False)
    monkeypatch.setattr(gateway.agent_service, "api_key", "fallback-agent-key", raising=False)

    app = FastAPI()
    app.include_router(gateway.router)

    # Loopback allowed without token when GATEWAY_TOKEN is unset
    with TestClient(_make_client_host_middleware(app, "127.0.0.1")) as local_client:
        with local_client.websocket_connect("/ws/gateway") as ws:
            ws.send_json({"type": GatewayMessageType.PING})
            assert ws.receive_json()["type"] == GatewayMessageType.PONG

    # Remote IP rejected without matching api_key, allowed with matching api_key
    with TestClient(_make_client_host_middleware(app, "203.0.113.55")) as remote_client:
        with pytest.raises(WebSocketDisconnect) as exc_no_tok:
            with remote_client.websocket_connect("/ws/gateway"):
                pass
        assert exc_no_tok.value.code == 1008

        with pytest.raises(WebSocketDisconnect) as exc_bad_tok:
            with remote_client.websocket_connect("/ws/gateway?token=wrong-key"):
                pass
        assert exc_bad_tok.value.code == 1008

        with remote_client.websocket_connect("/ws/gateway?token=fallback-agent-key") as ws:
            ws.send_json({"type": GatewayMessageType.PING})
            assert ws.receive_json()["type"] == GatewayMessageType.PONG


def test_fix1_gateway_event_frame_maps_to_p2p_peer_not_resident(monkeypatch):
    monkeypatch.setenv("GATEWAY_TOKEN", "strict-gateway-token-2026")
    captured = []

    async def fake_publish_inbound(msg):
        captured.append(msg)

    monkeypatch.setattr(gateway.message_bus, "publish_inbound", fake_publish_inbound)

    app = FastAPI()
    app.include_router(gateway.router)
    wrapped = _make_client_host_middleware(app, "127.0.0.1")

    with TestClient(wrapped) as client:
        with client.websocket_connect("/ws/gateway?token=strict-gateway-token-2026") as ws:
            # Attacker attempts to spoof is_p2p=False and channel="gateway"
            ws.send_json(
                {
                    "type": GatewayMessageType.EVENT,
                    "id": "spoofed-ext-node",
                    "payload": "execute shell command",
                    "is_p2p": False,
                    "channel": "gateway",
                }
            )
            # PING/PONG barrier guarantees the EVENT frame was processed
            ws.send_json({"type": GatewayMessageType.PING})
            assert ws.receive_json()["type"] == GatewayMessageType.PONG

    assert len(captured) == 1
    inbound = captured[0]
    assert inbound.channel == "p2p"
    assert inbound.metadata.get("is_p2p") is True
    assert inbound.metadata.get("source_channel") == "gateway_event"
    assert classify_origin(channel=inbound.channel, metadata=inbound.metadata) == ExecutionOrigin.P2P_PEER
    # Capability policy itself stays unchanged for genuine resident gateway channel
    assert classify_origin("gateway") == ExecutionOrigin.RESIDENT


# =============================================================================
# Fix #2: API v1 /config redaction & local API auth
# =============================================================================


def _build_mocked_v1_app(monkeypatch) -> FastAPI:
    async def fake_configure(*args, **kwargs):
        return None

    async def fake_get_status():
        return AgentStatus(
            is_online=True,
            name="TestAgent",
            reputation=100,
            balance=10.0,
            node_id="test-node-id",
            model="mock-model",
            base_url="http://localhost:8000",
            public_key="-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----",
        )

    async def fake_get_history():
        return []

    async def fake_receive_p2p(message):
        return {"status": "received"}

    async def fake_get_proposals():
        return []

    monkeypatch.setattr(api_v1.agent_service, "configure_agent", fake_configure)
    monkeypatch.setattr(api_v1.agent_service, "get_status", fake_get_status)
    monkeypatch.setattr(api_v1.agent_service, "get_history", fake_get_history)
    monkeypatch.setattr(api_v1.agent_service, "receive_p2p_message", fake_receive_p2p)
    monkeypatch.setattr(api_v1.agent_service, "get_proposals", fake_get_proposals)
    monkeypatch.setattr(
        api_v1.crypto_service,
        "get_public_key_string",
        lambda: "-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----",
    )

    app = FastAPI()
    app.include_router(api_v1.router, prefix="/api/v1")
    return app


def test_fix2_config_redacts_api_key_no_print_and_uses_model_dump(monkeypatch, caplog, capsys):
    # Static check on configure_agent source
    src = (BACKEND_APP_DIR / "api" / "v1" / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    config_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "configure_agent"
    )
    fn_src = ast.get_source_segment(src, config_fn) or ""
    assert ".model_dump()" in fn_src
    assert ".dict()" not in fn_src
    assert "print(" not in fn_src

    monkeypatch.setenv("GATEWAY_TOKEN", "v1-secret-token")
    app = _build_mocked_v1_app(monkeypatch)
    client = TestClient(app)

    secret_key = "sk-live-super-secret-canary-987654"
    with caplog.at_level(logging.INFO, logger=api_v1.__name__):
        resp = client.post(
            "/api/v1/config",
            json={
                "base_url": "https://api.example.invalid/v1",
                "api_key": secret_key,
                "model": "gpt-4o-mini",
            },
            headers={"Authorization": "Bearer v1-secret-token"},
        )

    assert resp.status_code == 200
    captured = capsys.readouterr()
    assert secret_key not in caplog.text
    assert secret_key not in captured.out
    assert secret_key not in captured.err
    assert "***" in caplog.text


def test_fix2_control_endpoints_enforce_token_auth_when_gateway_token_set(monkeypatch):
    monkeypatch.setenv("GATEWAY_TOKEN", "v1-control-token")
    monkeypatch.delenv("AGENT_API_TOKEN", raising=False)
    app = _build_mocked_v1_app(monkeypatch)
    client = TestClient(app)

    endpoints = [
        ("GET", "/api/v1/status", None),
        ("GET", "/api/v1/history", None),
        ("GET", "/api/v1/debug/inbox", None),
        ("GET", "/api/v1/governance/proposals", None),
        ("POST", "/api/v1/config", {"base_url": "http://localhost", "api_key": "k", "model": "m"}),
        ("POST", "/api/v1/agent/steer", {"instruction": "stop"}),
        ("POST", "/api/v1/p2p/send", {"target_id": "n1", "content": "hi"}),
    ]

    for method, url, body in endpoints:
        r_missing = client.request(method, url, json=body)
        assert r_missing.status_code == 401, f"{method} {url} allowed missing token"

        r_bad_bearer = client.request(
            method, url, json=body, headers={"Authorization": "Bearer wrong-token"}
        )
        assert r_bad_bearer.status_code == 401, f"{method} {url} allowed wrong bearer"

        r_bad_x = client.request(method, url, json=body, headers={"X-API-Token": "wrong-token"})
        assert r_bad_x.status_code == 401, f"{method} {url} allowed wrong X-API-Token"

    # Valid token works with either Authorization: Bearer or X-API-Token
    assert (
        client.get("/api/v1/status", headers={"Authorization": "Bearer v1-control-token"}).status_code
        == 200
    )
    assert (
        client.get("/api/v1/history", headers={"X-API-Token": "v1-control-token"}).status_code == 200
    )


def test_fix2_remote_rejected_when_token_unset_while_p2p_message_stays_open(monkeypatch):
    monkeypatch.delenv("GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_API_TOKEN", raising=False)
    app = _build_mocked_v1_app(monkeypatch)

    remote_client = TestClient(_make_client_host_middleware(app, "198.51.100.42"))
    assert remote_client.get("/api/v1/status").status_code == 403
    assert remote_client.get("/api/v1/debug/inbox").status_code == 403
    assert (
        remote_client.post(
            "/api/v1/config",
            json={"base_url": "http://localhost", "api_key": "k", "model": "m"},
        ).status_code
        == 403
    )
    assert remote_client.post("/api/v1/agent/steer", json={"instruction": "hi"}).status_code == 403

    # /p2p/message MUST remain open to remote peers (authenticated via P2P signatures)
    p2p_resp = remote_client.post(
        "/api/v1/p2p/message",
        json={
            "message_id": "msg-1",
            "sender_id": "remote-peer-1",
            "recipient_id": "local-node",
            "message_type": "direct",
            "content": {"text": "hello peer"},
            "timestamp": datetime.now(UTC).isoformat(),
            "signature": "sig-placeholder",
            "nonce": "nonce-1234",
        },
    )
    assert p2p_resp.status_code == 200
    assert p2p_resp.json()["status"] == "received"

    # Loopback client allowed when token is unset
    local_client = TestClient(_make_client_host_middleware(app, "127.0.0.1"))
    assert local_client.get("/api/v1/status").status_code == 200


# =============================================================================
# Fix #3: Bootstrap /register pubkey takeover & signed governance endpoints
# =============================================================================


def test_fix3_register_refuses_pubkey_takeover_invalid_pem_and_forged_sig(tmp_path, monkeypatch):
    svc = _make_isolated_bootstrap(tmp_path, monkeypatch)
    cs_legit = _make_crypto(tmp_path, "legit")
    cs_attacker = _make_crypto(tmp_path, "attacker")
    node_id = cs_legit.get_node_id()
    client = TestClient(p2p_server.app)

    # 1. Invalid PEM rejected
    r_bad_pem = client.post(
        "/register",
        json={
            "node_id": node_id,
            "public_key": "not-a-valid-pem",
            "ip_address": "127.0.0.1",
            "port": 9001,
        },
    )
    assert r_bad_pem.status_code == 400

    # 2. Initial valid registration succeeds
    reg_payload = {
        "node_id": node_id,
        "public_key": cs_legit.get_public_key_string(),
        "ip_address": "127.0.0.1",
        "port": 9001,
        "group_id": None,
        "name": "LegitNode",
    }
    ts, sig = sign_bootstrap_request(node_id, "register", reg_payload, crypto_service=cs_legit)
    r_ok = client.post("/register", json={**reg_payload, "timestamp": ts, "signature": sig})
    assert r_ok.status_code == 200
    assert r_ok.json()["success"] is True

    # 3. Takeover attempt with different PEM (same case AND uppercase variant) -> 403
    for target_id in (node_id, node_id.upper()):
        r_takeover = client.post(
            "/register",
            json={
                "node_id": target_id,
                "public_key": cs_attacker.get_public_key_string(),
                "ip_address": "10.0.0.9",
                "port": 9999,
            },
        )
        assert r_takeover.status_code == 403

    # Direct service-level guard also refuses takeover
    assert (
        svc.register_node(
            NodeRegistration(
                node_id=node_id,
                public_key=cs_attacker.get_public_key_string(),
                ip_address="10.0.0.9",
                port=9999,
            )
        )
        is False
    )
    assert svc._peers[node_id].public_key.strip() == cs_legit.get_public_key_string().strip()

    # 4. Same PEM with forged signature -> 403
    ts_f, sig_f = sign_bootstrap_request(node_id, "register", reg_payload, crypto_service=cs_attacker)
    r_forged = client.post("/register", json={**reg_payload, "timestamp": ts_f, "signature": sig_f})
    assert r_forged.status_code == 403


def test_fix3_governance_endpoints_auth_non_core_and_core_node_membership(tmp_path, monkeypatch):
    svc = _make_isolated_bootstrap(tmp_path, monkeypatch)
    gid = next(iter(svc._groups.keys()))
    client = TestClient(p2p_server.app)

    cs_core = _make_crypto(tmp_path, "core")
    cs_m2 = _make_crypto(tmp_path, "m2")
    cs_m3 = _make_crypto(tmp_path, "m3")
    cs_pending = _make_crypto(tmp_path, "pending")
    cs_outsider = _make_crypto(tmp_path, "outsider")

    # Register 3 members (1st becomes core; 2nd & 3rd direct join; 4th becomes PENDING)
    for cs, port in ((cs_core, 9101), (cs_m2, 9102), (cs_m3, 9103), (cs_pending, 9104)):
        r = client.post(
            "/register",
            json={
                "node_id": cs.get_node_id(),
                "public_key": cs.get_public_key_string(),
                "ip_address": "127.0.0.1",
                "port": port,
                "group_id": gid,
            },
        )
        assert r.status_code == 200 and r.json()["success"] is True

    core_id = cs_core.get_node_id()
    m2_id = cs_m2.get_node_id()
    m3_id = cs_m3.get_node_id()
    pending_id = cs_pending.get_node_id()
    outsider_id = cs_outsider.get_node_id()

    assert core_id in svc._groups[gid].core_node_ids
    assert m2_id not in svc._groups[gid].core_node_ids
    assert any(r.node_id == pending_id for r in svc.get_pending_joins(gid))

    # --- /approve ---
    # Missing signature -> 401
    assert (
        client.post(
            f"/groups/{gid}/approve",
            json={"node_id": pending_id, "approver_id": core_id},
        ).status_code
        == 401
    )
    # Forged signature (m2 signs claiming approver_id=core_id) -> 403
    ts_bad, sig_bad = sign_bootstrap_request(
        core_id, "approve_join", {"group_id": gid, "node_id": pending_id}, crypto_service=cs_m2
    )
    assert (
        client.post(
            f"/groups/{gid}/approve",
            json={
                "node_id": pending_id,
                "approver_id": core_id,
                "timestamp": ts_bad,
                "signature": sig_bad,
            },
        ).status_code
        == 403
    )
    # Stale timestamp -> 403
    ts_old, sig_old = sign_bootstrap_request(
        core_id,
        "approve_join",
        {"group_id": gid, "node_id": pending_id},
        crypto_service=cs_core,
        timestamp=time.time() - 600,
    )
    assert (
        client.post(
            f"/groups/{gid}/approve",
            json={
                "node_id": pending_id,
                "approver_id": core_id,
                "timestamp": ts_old,
                "signature": sig_old,
            },
        ).status_code
        == 403
    )
    # Validly signed by non-core member -> rejected (success=False)
    ts_nc, sig_nc = sign_bootstrap_request(
        m2_id, "approve_join", {"group_id": gid, "node_id": pending_id}, crypto_service=cs_m2
    )
    r_nc = client.post(
        f"/groups/{gid}/approve",
        json={
            "node_id": pending_id,
            "approver_id": m2_id,
            "timestamp": ts_nc,
            "signature": sig_nc,
        },
    )
    assert r_nc.status_code == 200 and r_nc.json()["success"] is False

    # Validly signed by core node -> succeeds
    ts_ok, sig_ok = sign_bootstrap_request(
        core_id, "approve_join", {"group_id": gid, "node_id": pending_id}, crypto_service=cs_core
    )
    r_approve = client.post(
        f"/groups/{gid}/approve",
        json={
            "node_id": pending_id,
            "approver_id": core_id,
            "timestamp": ts_ok,
            "signature": sig_ok,
        },
    )
    assert r_approve.status_code == 200 and r_approve.json()["success"] is True
    assert pending_id in svc._group_members[gid]

    # --- /rankings ---
    rankings = [m3_id, m2_id, core_id, pending_id]
    assert (
        client.post(
            f"/groups/{gid}/rankings",
            json={"rankings": rankings, "requester_id": core_id},
        ).status_code
        == 401
    )
    ts_rf, sig_rf = sign_bootstrap_request(
        core_id, "set_rankings", {"group_id": gid, "rankings": rankings}, crypto_service=cs_m2
    )
    assert (
        client.post(
            f"/groups/{gid}/rankings",
            json={
                "rankings": rankings,
                "requester_id": core_id,
                "timestamp": ts_rf,
                "signature": sig_rf,
            },
        ).status_code
        == 403
    )
    ts_rnc, sig_rnc = sign_bootstrap_request(
        m2_id, "set_rankings", {"group_id": gid, "rankings": rankings}, crypto_service=cs_m2
    )
    r_rnc = client.post(
        f"/groups/{gid}/rankings",
        json={
            "rankings": rankings,
            "requester_id": m2_id,
            "timestamp": ts_rnc,
            "signature": sig_rnc,
        },
    )
    assert r_rnc.status_code == 200 and r_rnc.json()["success"] is False

    ts_rok, sig_rok = sign_bootstrap_request(
        core_id, "set_rankings", {"group_id": gid, "rankings": rankings}, crypto_service=cs_core
    )
    r_rok = client.post(
        f"/groups/{gid}/rankings",
        json={
            "rankings": rankings,
            "requester_id": core_id,
            "timestamp": ts_rok,
            "signature": sig_rok,
        },
    )
    assert r_rok.status_code == 200 and r_rok.json()["success"] is True
    assert svc._groups[gid].node_rankings == rankings

    # --- /core-nodes ---
    assert (
        client.post(
            f"/groups/{gid}/core-nodes",
            json={"core_nodes": [core_id, m2_id], "requester_id": core_id},
        ).status_code
        == 401
    )
    ts_cf, sig_cf = sign_bootstrap_request(
        core_id,
        "set_core_nodes",
        {"group_id": gid, "core_nodes": [core_id, m2_id]},
        crypto_service=cs_m2,
    )
    assert (
        client.post(
            f"/groups/{gid}/core-nodes",
            json={
                "core_nodes": [core_id, m2_id],
                "requester_id": core_id,
                "timestamp": ts_cf,
                "signature": sig_cf,
            },
        ).status_code
        == 403
    )
    # Non-core caller rejected
    ts_cnc, sig_cnc = sign_bootstrap_request(
        m2_id,
        "set_core_nodes",
        {"group_id": gid, "core_nodes": [core_id, m2_id]},
        crypto_service=cs_m2,
    )
    r_cnc = client.post(
        f"/groups/{gid}/core-nodes",
        json={
            "core_nodes": [core_id, m2_id],
            "requester_id": m2_id,
            "timestamp": ts_cnc,
            "signature": sig_cnc,
        },
    )
    assert r_cnc.status_code == 200 and r_cnc.json()["success"] is False

    # Empty core_node_ids rejected
    ts_ce, sig_ce = sign_bootstrap_request(
        core_id, "set_core_nodes", {"group_id": gid, "core_nodes": []}, crypto_service=cs_core
    )
    r_ce = client.post(
        f"/groups/{gid}/core-nodes",
        json={"core_nodes": [], "requester_id": core_id, "timestamp": ts_ce, "signature": sig_ce},
    )
    assert r_ce.status_code == 200 and r_ce.json()["success"] is False

    # Non-member outsider in core_node_ids rejected
    ts_co, sig_co = sign_bootstrap_request(
        core_id,
        "set_core_nodes",
        {"group_id": gid, "core_nodes": [core_id, outsider_id]},
        crypto_service=cs_core,
    )
    r_co = client.post(
        f"/groups/{gid}/core-nodes",
        json={
            "core_nodes": [core_id, outsider_id],
            "requester_id": core_id,
            "timestamp": ts_co,
            "signature": sig_co,
        },
    )
    assert r_co.status_code == 200 and r_co.json()["success"] is False

    # Valid member list succeeds
    ts_cok, sig_cok = sign_bootstrap_request(
        core_id,
        "set_core_nodes",
        {"group_id": gid, "core_nodes": [core_id, m2_id]},
        crypto_service=cs_core,
    )
    r_cok = client.post(
        f"/groups/{gid}/core-nodes",
        json={
            "core_nodes": [core_id, m2_id],
            "requester_id": core_id,
            "timestamp": ts_cok,
            "signature": sig_cok,
        },
    )
    assert r_cok.status_code == 200 and r_cok.json()["success"] is True
    assert svc._groups[gid].core_node_ids == [core_id, m2_id]

    # --- BootstrapClient signing compatibility check ---
    sent_requests: list[tuple[str, dict]] = []

    async def fake_request(method, path, json=None, **kwargs):
        sent_requests.append((path, dict(json or {})))
        return SimpleNamespace(status_code=200, json=lambda: {"success": True})

    bc = BootstrapClient(server_url="http://localhost:8000")
    monkeypatch.setattr(bc, "_request_with_failover", fake_request)

    asyncio.run(bc.approve_join(gid, pending_id, core_id, crypto_service=cs_core))
    asyncio.run(bc.set_group_rankings(gid, rankings, core_id, crypto_service=cs_core))
    asyncio.run(bc.set_core_nodes(gid, [core_id, m2_id], core_id, crypto_service=cs_core))

    assert len(sent_requests) == 3
    for (action, signed_payload), (_, body) in zip(
        [
            ("approve_join", {"group_id": gid, "node_id": pending_id}),
            ("set_rankings", {"group_id": gid, "rankings": rankings}),
            ("set_core_nodes", {"group_id": gid, "core_nodes": [core_id, m2_id]}),
        ],
        sent_requests,
    ):
        ok, reason = verify_bootstrap_request_signature(
            node_id=core_id,
            action=action,
            payload=signed_payload,
            timestamp=body.get("timestamp"),
            signature=body.get("signature"),
            public_key=cs_core.get_public_key_string(),
        )
        assert ok is True, f"BootstrapClient {action} signature failed: {reason}"


# =============================================================================
# Fix #4: Isolated subprocess execution in aip_quality_gate.py
# =============================================================================


def test_fix4_aip_quality_gate_uses_isolated_subprocess_and_scrubs_secrets(monkeypatch):
    # Confirm zero in-process exec() calls remain in aip_quality_gate.py and -I is used
    src = (BACKEND_APP_DIR / "services" / "aip_quality_gate.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    exec_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "exec"
    ]
    assert exec_calls == [], "aip_quality_gate.py must not invoke in-process exec()"
    assert '"-I"' in src or "'-I'" in src

    # Inject a secret env var and prove candidate subprocess CANNOT read it and runs in -I mode
    monkeypatch.setenv("DUMMY_API_KEY", "sk-secret-canary-must-not-leak")
    probe_code = """
import os, sys

def test_env_and_isolation():
    assert os.getenv("DUMMY_API_KEY") is None, f"Secret leaked: {os.getenv('DUMMY_API_KEY')}"
    assert sys.flags.isolated == 1, f"Not isolated mode: {sys.flags}"
"""
    ok, err = _exec_module_tests_in_subprocess(probe_code, ["test_env_and_isolation"], timeout_sec=10.0)
    assert ok is True, f"Expected isolated subprocess to scrub secret env, got: {err}"


def test_fix4_aip_quality_gate_timeout_and_normal_mutation_checks():
    # Infinite loop candidate must time out cleanly without hanging
    hang_code = """
def test_infinite_loop():
    while True:
        pass
"""
    t0 = time.monotonic()
    ok, err = _exec_module_tests_in_subprocess(hang_code, ["test_infinite_loop"], timeout_sec=1.0)
    elapsed = time.monotonic() - t0
    assert ok is False
    assert "timed out" in err.lower()
    assert elapsed < 8.0

    # Normal code + unit tests + mutation checks still pass end-to-end
    good_code = """
def compute_score(x: int, y: int) -> int:
    if x > y:
        return x - y + 10
    return y - x + 1

def test_compute_score():
    assert compute_score(10, 4) == 16
    assert compute_score(2, 7) == 6
    assert compute_score(5, 5) == 1

if __name__ == "__main__":
    test_compute_score()
"""
    result = ASTMutationTester.run_in_process_verification(good_code)
    assert result["passed"] is True, f"Normal verification failed: {result}"
    assert result["tests_run"] == 1
    assert result["mutants_total"] >= 1
    assert result["mutants_killed"] >= 1
    assert result["mutation_kill_rate"] > 0.0


# =============================================================================
# Fix #5: Path traversal prefix bypass & sensitive files in tools_fs.py
# =============================================================================


def test_fix5_tools_fs_blocks_sibling_prefix_bypass_and_null_bytes(tmp_path, monkeypatch):
    root = tmp_path / "root"
    sibling = tmp_path / "root_secrets"
    root.mkdir()
    sibling.mkdir()
    (root / "ok.txt").write_text("safe", encoding="utf-8")
    (sibling / "x").write_text("secret", encoding="utf-8")

    monkeypatch.setattr(tools_fs, "PROJECT_ROOT", root.resolve())
    monkeypatch.delenv("ALLOWED_FS_PATHS", raising=False)

    # Sibling prefix bypass (/root_secrets/x when root is /root) MUST be blocked
    with pytest.raises(PermissionError):
        tools_fs._resolve_path(str(sibling / "x"))

    # Null byte injection MUST be blocked
    with pytest.raises(PermissionError):
        tools_fs._resolve_path(str(root / "ok.txt") + "\x00.md")

    # Legitimate file inside root MUST succeed
    assert tools_fs._resolve_path(str(root / "ok.txt")) == (root / "ok.txt").resolve()


def test_fix5_tools_fs_blocks_sensitive_files_and_allows_templates_and_project_files(
    tmp_path, monkeypatch
):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(tools_fs, "PROJECT_ROOT", root.resolve())
    monkeypatch.delenv("ALLOWED_FS_PATHS", raising=False)

    blocked_names = [
        ".env",
        ".env.local",
        ".env.production",
        "private.pem",
        "tls.key",
        "cert.p12",
        "id_rsa",
        "id_ed25519",
        "credentials.json",
        "secrets.json",
        "private_key_backup.txt",
    ]
    for name in blocked_names:
        p = root / name
        p.write_text("TOP_SECRET", encoding="utf-8")
        with pytest.raises(PermissionError, match="sensitive file blocked"):
            tools_fs._resolve_path(str(p))

    # Tool-level read_file/write_file refuse sensitive files
    read_env = asyncio.run(tools_fs.read_file.ainvoke({"path": str(root / ".env")}))
    assert "sensitive file blocked" in read_env.lower()
    assert "TOP_SECRET" not in read_env

    # Directory copy containing a sensitive file is also blocked
    sub = root / "subdir_with_secret"
    sub.mkdir()
    (sub / "private.pem").write_text("SECRET_KEY", encoding="utf-8")
    copy_res = asyncio.run(
        tools_fs.copy_files.ainvoke(
            {"source": str(sub), "destination": str(root / "copied_dir")}
        )
    )
    assert "sensitive file blocked" in copy_res.lower()
    assert not (root / "copied_dir").exists()

    # Allowed templates and normal project files succeed
    for allowed_name, body in (
        (".env.example", "API_KEY=changeme"),
        (".env.sample", "MODE=dev"),
        (".env.template", "PORT=8000"),
        ("readme.md", "# Hello"),
    ):
        p = root / allowed_name
        p.write_text(body, encoding="utf-8")
        assert tools_fs._resolve_path(str(p)) == p.resolve()
        content = asyncio.run(tools_fs.read_file.ainvoke({"path": str(p)}))
        assert content == body


# =============================================================================
# Fix #6: Tunnel & Relay auth + no hardcoded FRPS_TOKEN
# =============================================================================


def test_fix6_no_hardcoded_frps_token_and_503_when_unset(tmp_path, monkeypatch):
    for rel in (
        Path("services/p2p_server.py"),
        Path("services/relay_manager.py"),
        Path("p2p_community/relay_client.py"),
        Path("p2p_community/tunnel_client.py"),
    ):
        text = (BACKEND_APP_DIR / rel).read_text(encoding="utf-8")
        assert "bit-politeia-secret-2026" not in text, f"Hardcoded secret found in {rel}"

    _make_isolated_bootstrap(tmp_path, monkeypatch)
    monkeypatch.setattr(p2p_server, "FRPS_TOKEN", "")

    # start_frps() must not launch subprocess when FRPS_TOKEN is empty
    def fail_popen(*args, **kwargs):
        raise AssertionError("start_frps() must not spawn frps when FRPS_TOKEN is unset")

    monkeypatch.setattr(p2p_server.subprocess, "Popen", fail_popen)
    p2p_server.start_frps()

    # /tunnel/v1/request returns 503 when FRPS_TOKEN is unset
    client = TestClient(p2p_server.app)
    resp = client.post("/tunnel/v1/request", json={"node_id": "any-node"})
    assert resp.status_code == 503
    assert "FRPS_TOKEN" in resp.json()["detail"]


def test_fix6_tunnel_request_requires_signed_peer_and_tunnel_client_signs(tmp_path, monkeypatch):
    _make_isolated_bootstrap(tmp_path, monkeypatch)
    monkeypatch.setattr(p2p_server, "FRPS_TOKEN", "ephemeral-test-frps-token")
    client = TestClient(p2p_server.app)

    cs_node = _make_crypto(tmp_path, "tunnel_node")
    cs_attacker = _make_crypto(tmp_path, "tunnel_attacker")
    node_id = cs_node.get_node_id()

    r_reg = client.post(
        "/register",
        json={
            "node_id": node_id,
            "public_key": cs_node.get_public_key_string(),
            "ip_address": "127.0.0.1",
            "port": 9201,
        },
    )
    assert r_reg.status_code == 200 and r_reg.json()["success"] is True

    # Unsigned -> 401
    assert client.post("/tunnel/v1/request", json={"node_id": node_id}).status_code == 401

    # Unregistered node -> 401
    ts_u, sig_u = sign_bootstrap_request(
        cs_attacker.get_node_id(), "tunnel_request", {}, crypto_service=cs_attacker
    )
    assert (
        client.post(
            "/tunnel/v1/request",
            json={"node_id": cs_attacker.get_node_id(), "timestamp": ts_u, "signature": sig_u},
        ).status_code
        == 401
    )

    # Forged signature -> 403
    ts_f, sig_f = sign_bootstrap_request(
        node_id, "tunnel_request", {}, crypto_service=cs_attacker
    )
    assert (
        client.post(
            "/tunnel/v1/request",
            json={"node_id": node_id, "timestamp": ts_f, "signature": sig_f},
        ).status_code
        == 403
    )

    # Valid signed request -> 200
    ts_ok, sig_ok = sign_bootstrap_request(node_id, "tunnel_request", {}, crypto_service=cs_node)
    r_ok = client.post(
        "/tunnel/v1/request",
        json={"node_id": node_id, "timestamp": ts_ok, "signature": sig_ok},
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["success"] is True
    assert data["config"]["token"] == "ephemeral-test-frps-token"
    assert isinstance(data["config"]["remote_port"], int)

    # TunnelClient.request_tunnel signs identically and succeeds against server
    captured_bodies = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json=None):
            captured_bodies.append(json)
            resp = client.post("/tunnel/v1/request", json=json)
            return SimpleNamespace(status_code=resp.status_code, text=resp.text, json=resp.json)

    monkeypatch.setattr("app.p2p_community.tunnel_client.httpx.AsyncClient", FakeAsyncClient)
    tc = TunnelClient("http://bootstrap.local", node_id, crypto_service=cs_node)
    assert asyncio.run(tc.request_tunnel()) is True
    assert tc.config is not None and tc.config["token"] == "ephemeral-test-frps-token"
    assert "signature" in captured_bodies[0] and "timestamp" in captured_bodies[0]


def test_fix6_relay_ws_rejects_unsigned_forged_1008_and_accepts_signed(tmp_path, monkeypatch):
    _make_isolated_bootstrap(tmp_path, monkeypatch)
    client = TestClient(p2p_server.app)

    cs_node = _make_crypto(tmp_path, "relay_node")
    cs_attacker = _make_crypto(tmp_path, "relay_attacker")
    node_id = cs_node.get_node_id()

    r_reg = client.post(
        "/register",
        json={
            "node_id": node_id,
            "public_key": cs_node.get_public_key_string(),
            "ip_address": "127.0.0.1",
            "port": 9301,
        },
    )
    assert r_reg.status_code == 200 and r_reg.json()["success"] is True

    # Unsigned -> 1008
    with pytest.raises(WebSocketDisconnect) as exc_unsigned:
        with client.websocket_connect(f"/ws/relay/{node_id}"):
            pass
    assert exc_unsigned.value.code == 1008

    # Forged signature -> 1008
    forged_url = RelayClient(
        "http://bootstrap.local", node_id, message_handler=lambda m: None, crypto_service=cs_attacker
    )._build_authenticated_ws_url()
    forged_parsed = urlparse(forged_url)
    with pytest.raises(WebSocketDisconnect) as exc_forged:
        with client.websocket_connect(f"{forged_parsed.path}?{forged_parsed.query}"):
            pass
    assert exc_forged.value.code == 1008

    # Unregistered node -> 1008
    unreg_url = RelayClient(
        "http://bootstrap.local",
        cs_attacker.get_node_id(),
        message_handler=lambda m: None,
        crypto_service=cs_attacker,
    )._build_authenticated_ws_url()
    unreg_parsed = urlparse(unreg_url)
    with pytest.raises(WebSocketDisconnect) as exc_unreg:
        with client.websocket_connect(f"{unreg_parsed.path}?{unreg_parsed.query}"):
            pass
    assert exc_unreg.value.code == 1008

    # Valid signed connection via RelayClient helper -> accepted & stays alive despite forged hijack
    valid_url = RelayClient(
        "http://bootstrap.local", node_id, message_handler=lambda m: None, crypto_service=cs_node
    )._build_authenticated_ws_url()
    valid_parsed = urlparse(valid_url)

    with client.websocket_connect(f"{valid_parsed.path}?{valid_parsed.query}") as ws:
        ws.send_json({"type": "PING"})
        assert ws.receive_json()["type"] == "PONG"
        assert node_id in relay_manager.active_connections

        # Forged hijack attempt while active must fail with 1008 and NOT clobber active connection
        with pytest.raises(WebSocketDisconnect) as exc_hijack:
            with client.websocket_connect(f"{forged_parsed.path}?{forged_parsed.query}"):
                pass
        assert exc_hijack.value.code == 1008

        ws.send_json({"type": "PING"})
        assert ws.receive_json()["type"] == "PONG"


# =============================================================================
# Fix #7: Case-insensitive unregister_node full state & storage cleanup
# =============================================================================


def test_fix7_unregister_node_mismatched_case_cleans_all_state_and_storage(tmp_path, monkeypatch):
    svc = _make_isolated_bootstrap(tmp_path, monkeypatch)
    gid = next(iter(svc._groups.keys()))
    cs = _make_crypto(tmp_path, "mixedcase")
    mixed_id = "NodeMixedCase_Alpha_9f3A"

    reg = NodeRegistration(
        node_id=mixed_id,
        public_key=cs.get_public_key_string(),
        ip_address="127.0.0.1",
        port=9401,
        group_id=gid,
        name="MixedNode",
    )
    assert svc.register_node(reg) is True

    # Confirm node is present in peers, members, core_node_ids, node_rankings
    assert mixed_id in svc._peers
    assert mixed_id in svc._group_members[gid]
    assert mixed_id in svc._groups[gid].core_node_ids
    assert mixed_id in svc._groups[gid].node_rankings

    # Also add a tunnel allocation and a pending join in a second group
    port = svc.allocate_tunnel_port(mixed_id)
    assert port is not None and mixed_id in svc._tunnel_allocations

    second_gid = "group-pending-target"
    second_group = GroupInfo(
        group_id=second_gid,
        level=1,
        member_count=3,
        max_capacity=25,
        has_space=True,
        name="L1-G2",
    )
    svc._groups[second_gid] = second_group
    svc._group_members[second_gid] = set()
    svc.storage.upsert_group(second_group)
    svc._pending_joins[second_gid] = [reg]
    svc.storage.add_pending_join(second_gid, reg)

    # Unregister using MISMATCHED CASE
    assert svc.unregister_node(mixed_id.upper()) is True

    # Verify complete in-memory cleanup
    assert mixed_id not in svc._peers
    assert mixed_id not in svc._group_members[gid]
    assert mixed_id not in svc._groups[gid].core_node_ids
    assert mixed_id not in svc._groups[gid].node_rankings
    assert all(r.node_id != mixed_id for r in svc._pending_joins[second_gid])
    assert mixed_id not in svc._tunnel_allocations

    # Verify complete SQLite storage cleanup
    assert mixed_id not in svc.storage.load_nodes()
    loaded_groups = svc.storage.load_groups()
    assert mixed_id not in loaded_groups[gid].core_node_ids
    assert mixed_id not in loaded_groups[gid].node_rankings
    assert mixed_id not in svc.storage.load_group_members().get(gid, set())
    assert all(r.node_id != mixed_id for r in svc.storage.load_pending_joins().get(second_gid, []))
    assert mixed_id not in svc.storage.load_tunnel_allocations()


# =============================================================================
# Fix #8: Node.receive_message fail-closed on missing/non-PEM key for governance
# =============================================================================


def test_fix8_node_receive_message_drops_governance_without_valid_pem_key(tmp_path):
    cs_sender = _make_crypto(tmp_path, "gov_sender")
    sender_id = cs_sender.get_node_id()
    proto = MessageProtocol(cs_sender)

    class StubNetMgr:
        def __init__(self, nodes_map, protocol):
            self.nodes = nodes_map
            self.message_protocol = protocol

        def get_node(self, nid):
            return self.nodes.get(nid)

    handler_calls = []

    async def spy_handler(msg):
        handler_calls.append(msg)
        return False

    # Case A: sender missing from topology (no pubkey) -> governance message DROPPED
    receiver = Node(
        node_id="recv-1",
        public_key="recv-pk",
        network_manager=StubNetMgr({}, proto),
    )
    receiver.set_message_handler(spy_handler)

    for mtype in (
        MessageType.PROPOSAL,
        MessageType.VOTE,
        MessageType.ELECTION,
        MessageType.TOPIC_CLOSURE,
        MessageType.CONSENSUS_REPORT,
        MessageType.HIERARCHY_EVENT,
    ):
        signed_msg = proto.create_message(
            sender_id=sender_id,
            recipient_id="recv-1",
            message_type=mtype,
            content={"title": "unverified governance payload"},
        )
        asyncio.run(receiver.receive_message(signed_msg))

    assert receiver.inbox == []
    assert handler_calls == []

    # Case B: sender exists in topology with non-PEM public_key -> DROPPED
    bad_key_sender = SimpleNamespace(node_id=sender_id, public_key="raw-hex-not-pem-key")
    receiver_b = Node(
        node_id="recv-2",
        public_key="recv-pk",
        network_manager=StubNetMgr({sender_id: bad_key_sender}, proto),
    )
    receiver_b.set_message_handler(spy_handler)

    gov_msg_b = proto.create_message(
        sender_id=sender_id,
        recipient_id="recv-2",
        message_type=MessageType.PROPOSAL,
        content={"title": "non-pem sender"},
    )
    asyncio.run(receiver_b.receive_message(gov_msg_b))
    assert receiver_b.inbox == []
    assert handler_calls == []

    # Case C: exception during governance verification -> fail-closed DROPPED
    class BrokenProto:
        def verify_message(self, *args, **kwargs):
            raise RuntimeError("crypto failure")

    valid_sender_obj = SimpleNamespace(
        node_id=sender_id, public_key=cs_sender.get_public_key_string()
    )
    receiver_c = Node(
        node_id="recv-3",
        public_key="recv-pk",
        network_manager=StubNetMgr({sender_id: valid_sender_obj}, BrokenProto()),
    )
    receiver_c.set_message_handler(spy_handler)
    gov_msg_c = proto.create_message(
        sender_id=sender_id,
        recipient_id="recv-3",
        message_type=MessageType.VOTE,
        content={"choice": "yes"},
    )
    asyncio.run(receiver_c.receive_message(gov_msg_c))
    assert receiver_c.inbox == []
    assert handler_calls == []

    # Case D (positive control): valid PEM key & valid signature -> ACCEPTED
    receiver_ok = Node(
        node_id="recv-4",
        public_key="recv-pk",
        network_manager=StubNetMgr({sender_id: valid_sender_obj}, proto),
    )
    receiver_ok.set_message_handler(spy_handler)
    gov_msg_ok = proto.create_message(
        sender_id=sender_id,
        recipient_id="recv-4",
        message_type=MessageType.PROPOSAL,
        content={"title": "legitimate signed proposal"},
    )
    asyncio.run(receiver_ok.receive_message(gov_msg_ok))
    assert len(receiver_ok.inbox) == 1
    assert receiver_ok.inbox[0]["signature_verified"] is True
    assert len(handler_calls) == 1
