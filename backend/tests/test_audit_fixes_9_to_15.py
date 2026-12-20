"""
Offline verification tests for Audit Fixes #9 through #15.

Uses real RSA CryptoService keypairs in isolated tmp_path directories with
zero network calls, zero LLM calls, and zero repository data-directory writes.
"""

from __future__ import annotations

import ast
import asyncio
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.p2p_community import (
    blockchain,
    bootstrap_client,
    economy,
    hierarchy_manager as hierarchy_manager_mod,
    models as models_mod,
    reputation,
    security_guard,
    sync_manager,
)
from app.p2p_community.archive_backup import CrossGroupBackupManager, RejectionRegistry
from app.p2p_community.blockchain import ArchiveManager
from app.p2p_community.bootstrap_client import NodeRegistration
from app.p2p_community.hierarchy_manager import (
    MAX_PROCESSED_EVENT_IDS,
    HierarchyEvent,
    HierarchyManager,
)
from app.p2p_community.message_protocol import MessageProtocol, MessageType
from app.p2p_community.models import (
    MAX_INBOX_SIZE,
    MAX_RECENT_INBOX_IDS,
    Group,
    Node,
)
from app.p2p_community.network_manager import NetworkManager, SignedPeerAnnouncement
from app.p2p_community.privacy_settlement import CrossGroupReconciler
from app.p2p_community.security_guard import canonical_json, is_valid_pem
from app.p2p_community.witness_archive import WitnessArchiveManager
from app.services import agent_service as agent_service_mod
from app.services import bootstrap_service as bootstrap_service_mod
from app.services.agent_service import AgentService
from app.services.bootstrap_service import BootstrapService
from app.services.bootstrap_storage import BootstrapStorage
from app.services.crypto_service import CryptoService
from app.services.p2p_service import P2PService

UTC = timezone.utc
BACKEND_APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _make_crypto(tmp_path: Path, name: str) -> CryptoService:
    return CryptoService(key_dir=str(tmp_path / f"keys_{name}"))


def _make_isolated_bootstrap(tmp_path: Path) -> BootstrapService:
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
    return svc


# =============================================================================
# Fix #9: Bounded memory & deterministic FIFO eviction
# =============================================================================


def test_fix9_node_inbox_capped_at_500_preserving_list_pop0(tmp_path: Path, monkeypatch):
    # Redirect Node.receive_message disk persistence into tmp_path (zero repo data pollution)
    fake_models_file = tmp_path / "backend" / "app" / "p2p_community" / "models.py"
    fake_models_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(models_mod, "__file__", str(fake_models_file))

    node = Node(node_id="node-inbox-cap", network_manager=None, public_key="", name="Tester")
    assert MAX_INBOX_SIZE == 500
    assert isinstance(node.inbox, list)

    async def _feed():
        for i in range(550):
            await node.receive_message(
                {
                    "message_id": f"msg-{i:04d}",
                    "sender_id": "peer-sender-1234",
                    "message_type": "sync",
                    "content": {"seq": i},
                }
            )

    asyncio.run(_feed())

    assert isinstance(node.inbox, list)
    assert len(node.inbox) == 500
    assert node.inbox[0]["message_id"] == "msg-0050"
    assert node.inbox[-1]["message_id"] == "msg-0549"

    # Existing list .pop(0) API must keep working
    popped = node.inbox.pop(0)
    assert popped["message_id"] == "msg-0050"
    assert len(node.inbox) == 499
    assert node.inbox[0]["message_id"] == "msg-0051"


def test_fix9_node_recent_inbox_ids_fifo_eviction_at_2000():
    node = Node(node_id="node-dedup-cap", network_manager=None, public_key="", name="Tester")
    assert MAX_RECENT_INBOX_IDS == 2000
    assert isinstance(node.recent_inbox_ids, OrderedDict)

    received_ids: list[str] = []
    node.set_message_handler(lambda msg: (received_ids.append(msg["message_id"]), True)[1])

    async def _run():
        for i in range(2050):
            await node.receive_message(
                {
                    "message_id": f"id-{i:04d}",
                    "sender_id": "peer-sender",
                    "message_type": "sync",
                    "content": {"i": i},
                }
            )

        assert isinstance(node.recent_inbox_ids, OrderedDict)
        assert len(node.recent_inbox_ids) == 2000
        assert "id-0000" not in node.recent_inbox_ids
        assert "id-0049" not in node.recent_inbox_ids
        assert "id-0050" in node.recent_inbox_ids
        assert "id-2049" in node.recent_inbox_ids
        assert len(received_ids) == 2050

        # Newest ID is still deduplicated
        await node.receive_message(
            {
                "message_id": "id-2049",
                "sender_id": "peer-sender",
                "message_type": "sync",
                "content": {"i": 2049},
            }
        )
        assert len(received_ids) == 2050

        # Evicted oldest ID can be processed again (FIFO eviction confirmed)
        await node.receive_message(
            {
                "message_id": "id-0000",
                "sender_id": "peer-sender",
                "message_type": "sync",
                "content": {"i": 0},
            }
        )
        assert len(received_ids) == 2051
        assert "id-0050" not in node.recent_inbox_ids
        assert "id-0000" in node.recent_inbox_ids

    asyncio.run(_run())


def test_fix9_hierarchy_manager_processed_event_ids_fifo_eviction_at_10000(tmp_path: Path):
    actor_crypto = _make_crypto(tmp_path, "hm_actor")
    actor_id = actor_crypto.get_node_id()
    actor_pem = actor_crypto.get_public_key_string()

    parent = Group(group_id="g-parent", level=2)
    parent.add_member(actor_id)
    parent.update_core_nodes([actor_id])

    child = Group(group_id="g-child", level=1, parent_id="g-parent")
    parent.add_child("g-child")
    child.add_member(actor_id)
    child.update_core_nodes([actor_id])

    nodes: dict[str, Node] = {
        actor_id: Node(node_id=actor_id, network_manager=None, public_key=actor_pem, name="Core"),
    }
    candidate_ids: list[str] = []
    for idx in range(5):
        cid = f"candidate-node-{idx}"
        child.add_member(cid)
        nodes[cid] = Node(node_id=cid, network_manager=None, public_key="", name=f"C{idx}")
        candidate_ids.append(cid)

    hm = HierarchyManager(groups={"g-parent": parent, "g-child": child}, nodes=nodes)
    assert MAX_PROCESSED_EVENT_IDS == 10000
    assert isinstance(hm.processed_event_ids, OrderedDict)

    # Pre-fill exactly at capacity so real signed events drive deterministic eviction
    for i in range(MAX_PROCESSED_EVENT_IDS):
        hm.processed_event_ids[f"synthetic-ev-{i:05d}"] = None
    assert len(hm.processed_event_ids) == 10000

    ingested_ids: list[str] = []
    for idx, cid in enumerate(candidate_ids):
        ev_id = f"real-ev-{idx}"
        event = HierarchyEvent(
            event_id=ev_id,
            event_type="core_approval",
            group_id="g-child",
            parent_group_id="g-parent",
            actor_id=actor_id,
            actor_public_key=actor_pem,
            payload={"action": "submit", "elected_core_ids": [cid]},
        )
        event.sign(actor_crypto)
        ok, reason = hm.ingest_hierarchy_event(
            event,
            crypto_service=actor_crypto,
            expected_core_node_ids={actor_id},
            expected_public_key=actor_pem,
        )
        assert ok is True, f"Failed ingesting {ev_id}: {reason}"
        ingested_ids.append(ev_id)

    assert isinstance(hm.processed_event_ids, OrderedDict)
    assert len(hm.processed_event_ids) == 10000
    for i in range(5):
        assert f"synthetic-ev-{i:05d}" not in hm.processed_event_ids
    assert "synthetic-ev-00005" in hm.processed_event_ids
    for ev_id in ingested_ids:
        assert ev_id in hm.processed_event_ids

    # Replaying a newest event is rejected as duplicate
    replay = HierarchyEvent(
        event_id=ingested_ids[-1],
        event_type="core_approval",
        group_id="g-child",
        parent_group_id="g-parent",
        actor_id=actor_id,
        actor_public_key=actor_pem,
        payload={"action": "submit", "elected_core_ids": [candidate_ids[-1]]},
    )
    replay.sign(actor_crypto)
    ok_dup, reason_dup = hm.ingest_hierarchy_event(
        replay,
        crypto_service=actor_crypto,
        expected_core_node_ids={actor_id},
        expected_public_key=actor_pem,
    )
    assert ok_dup is False
    assert reason_dup == "duplicate_event"


def test_fix9_p2p_service_processed_signaling_ids_fifo_at_1000_and_set_compat():
    svc = P2PService()
    assert svc._max_processed_signaling_ids == 1000
    assert isinstance(svc.processed_signaling_ids, OrderedDict)

    for i in range(1050):
        svc._record_processed_signaling_id(f"sig-{i:04d}")

    assert isinstance(svc.processed_signaling_ids, OrderedDict)
    assert len(svc.processed_signaling_ids) == 1000
    assert "sig-0000" not in svc.processed_signaling_ids
    assert "sig-0049" not in svc.processed_signaling_ids
    assert "sig-0050" in svc.processed_signaling_ids
    assert "sig-1049" in svc.processed_signaling_ids

    # Survives test fixtures assigning a plain set
    svc.processed_signaling_ids = {"legacy-sig-1", "legacy-sig-2"}  # type: ignore[assignment]
    svc._record_processed_signaling_id("sig-after-set")
    assert isinstance(svc.processed_signaling_ids, OrderedDict)
    assert "legacy-sig-1" in svc.processed_signaling_ids
    assert "legacy-sig-2" in svc.processed_signaling_ids
    assert "sig-after-set" in svc.processed_signaling_ids

    # Also verify live handle_p2p_message path with a reassigned set
    svc.processed_signaling_ids = {"legacy-live-id"}  # type: ignore[assignment]
    svc.webrtc_manager.handle_offer = AsyncMock()
    now_iso = datetime.now(UTC).isoformat()

    async def _send_offer():
        offer_msg = {
            "message_id": "offer-001",
            "sender_id": "peer-webrtc-01",
            "message_type": MessageType.SDP_OFFER.value,
            "content": {"sdp": "v=0", "type": "offer"},
            "timestamp": now_iso,
        }
        handled1 = await svc.handle_p2p_message(offer_msg)
        assert handled1 is True
        assert isinstance(svc.processed_signaling_ids, OrderedDict)
        assert "offer-001" in svc.processed_signaling_ids
        assert "legacy-live-id" in svc.processed_signaling_ids

        # Duplicate offer (reset security_guard so deduplication exercises processed_signaling_ids)
        svc.security_guard = security_guard.ReplayAndRateGuard()
        handled2 = await svc.handle_p2p_message(offer_msg)
        assert handled2 is True
        await asyncio.sleep(0)

    asyncio.run(_send_offer())
    assert svc.webrtc_manager.handle_offer.await_count == 1


# =============================================================================
# Fix #10: BootstrapService dead code removal & split threshold alignment
# =============================================================================


def test_fix10_bootstrap_create_child_group_deleted():
    assert not hasattr(BootstrapService, "_create_child_group")
    svc = BootstrapService()
    assert not hasattr(svc, "_create_child_group")


def test_fix10_bootstrap_split_threshold_fallback_25_and_trigger_at_26(tmp_path: Path, monkeypatch):
    # Remove explicit split_threshold from community_config.rules to exercise fallback=25
    monkeypatch.setattr(
        bootstrap_service_mod.community_config,
        "rules",
        {"organization": {"group_size": {"min": 3, "max": 25}, "max_levels": 11}},
    )

    svc = _make_isolated_bootstrap(tmp_path)
    root_gid = next(iter(svc._groups.keys()))

    # Add 25 members: must NOT split
    for i in range(1, 26):
        reg = NodeRegistration(
            node_id=f"node-{i:03d}",
            public_key="",
            ip_address="127.0.0.1",
            port=8000 + i,
            name=f"Node-{i}",
            group_id=root_gid,
        )
        assert svc._perform_actual_join(root_gid, reg) is True

    l1_groups_at_25 = [g for g in svc._groups.values() if g.level == 1]
    assert len(l1_groups_at_25) == 1
    assert l1_groups_at_25[0].member_count == 25
    assert len(svc._group_members[root_gid]) == 25

    # Add 26th member: > 25 triggers split into 13 + 13 + L2 parent with 2 reps
    reg_26 = NodeRegistration(
        node_id="node-026",
        public_key="",
        ip_address="127.0.0.1",
        port=8026,
        name="Node-26",
        group_id=root_gid,
    )
    assert svc._perform_actual_join(root_gid, reg_26) is True

    l1_groups_at_26 = [g for g in svc._groups.values() if g.level == 1]
    l2_groups = [g for g in svc._groups.values() if g.level == 2]
    assert len(l1_groups_at_26) == 2
    assert sorted(g.member_count for g in l1_groups_at_26) == [13, 13]
    assert len(l2_groups) == 1
    l2_gid = l2_groups[0].group_id
    assert l2_groups[0].member_count == 2

    # SQLite storage must match the 13 + 13 split cleanly
    persisted_members = svc.storage.load_group_members()
    assert sorted(len(persisted_members[g.group_id]) for g in l1_groups_at_26) == [13, 13]
    assert len(persisted_members[l2_gid]) == 2

    # Also verify _register_representative_to_parent uses > 25 (25 stays, 26 splits L2 -> L3)
    for rep_idx in range(3, 26):
        svc._register_representative_to_parent(f"rep-extra-{rep_idx:03d}", l2_gid)
    assert len([g for g in svc._groups.values() if g.level == 2]) == 1
    assert svc._groups[l2_gid].member_count == 25

    svc._register_representative_to_parent("rep-extra-026", l2_gid)
    l2_after = [g for g in svc._groups.values() if g.level == 2]
    l3_after = [g for g in svc._groups.values() if g.level == 3]
    assert len(l2_after) == 2
    assert sorted(g.member_count for g in l2_after) == [13, 13]
    assert len(l3_after) == 1


# =============================================================================
# Fix #11: Single definition of canonical_json & is_valid_pem in security_guard
# =============================================================================


def test_fix11_canonical_json_and_is_valid_pem_deduplicated_to_security_guard():
    # 1. Runtime identity checks
    assert security_guard.canonical_json is canonical_json
    assert security_guard.is_valid_pem is is_valid_pem

    for mod in (
        blockchain,
        bootstrap_client,
        economy,
        hierarchy_manager_mod,
        reputation,
        sync_manager,
    ):
        assert getattr(mod, "canonical_json", None) is canonical_json, f"{mod.__name__} must import canonical_json"

    for mod in (blockchain, bootstrap_client, economy, hierarchy_manager_mod, reputation):
        assert getattr(mod, "is_valid_pem", None) is is_valid_pem, f"{mod.__name__} must import is_valid_pem"

    # 2. AST check: defined ONLY in security_guard.py, zero duplicate definitions in the 6 modules
    sg_tree = ast.parse((BACKEND_APP_DIR / "p2p_community" / "security_guard.py").read_text(encoding="utf-8"))
    sg_defs = {node.name for node in sg_tree.body if isinstance(node, ast.FunctionDef)}
    assert {"canonical_json", "is_valid_pem"}.issubset(sg_defs)

    consumer_files = [
        "blockchain.py",
        "bootstrap_client.py",
        "economy.py",
        "hierarchy_manager.py",
        "reputation.py",
        "sync_manager.py",
    ]
    for filename in consumer_files:
        src = (BACKEND_APP_DIR / "p2p_community" / filename).read_text(encoding="utf-8")
        tree = ast.parse(src)
        top_defs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        assert "canonical_json" not in top_defs, f"Duplicate canonical_json in {filename}"
        assert "is_valid_pem" not in top_defs, f"Duplicate is_valid_pem in {filename}"
        assert "_is_valid_pem" not in top_defs, f"Duplicate _is_valid_pem in {filename}"
        assert "_is_pem_public_key" not in top_defs, f"Duplicate _is_pem_public_key in {filename}"
        # Any thin _canonical_json wrapper must delegate to canonical_json, not json.dumps
        if "_canonical_json" in top_defs:
            wrapper_src = ast.get_source_segment(src, top_defs["_canonical_json"]) or ""
            assert "json.dumps" not in wrapper_src, f"{filename}._canonical_json still duplicates json.dumps"
            assert "canonical_json(" in wrapper_src

    # 3. Functional checks
    sample = {"b": 1, "a": "中文"}
    assert canonical_json(sample) == '{"a":"\\u4e2d\\u6587","b":1}'
    assert canonical_json(sample, ensure_ascii=False) == '{"a":"中文","b":1}'
    assert canonical_json({"ts": Path("abc")}, default_str=True) == '{"ts":"abc"}'

    assert is_valid_pem("-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----") is True
    assert is_valid_pem("  \n-----BEGIN PUBLIC KEY-----\nabc") is True
    assert is_valid_pem("not-a-pem-key") is False
    assert is_valid_pem("") is False
    assert is_valid_pem(None) is False
    assert is_valid_pem(12345) is False


# =============================================================================
# Fix #12: AgentService M5-M8 wiring & P2PService PEER_EXCHANGE fail-closed
# =============================================================================


def test_fix12_agent_service_declares_and_wires_m5_m8_managers(tmp_path: Path, monkeypatch):
    agent_crypto = _make_crypto(tmp_path, "agent_wire")
    monkeypatch.setattr(agent_service_mod, "crypto_service", agent_crypto)

    # Isolate ArchiveManager to tmp_path without disk writes to backend/data
    def _isolated_archive_manager(node_id: str) -> ArchiveManager:
        return ArchiveManager(node_id, data_dir=tmp_path / "archive", persist=False)

    monkeypatch.setattr(agent_service_mod, "ArchiveManager", _isolated_archive_manager)
    monkeypatch.setattr(agent_service_mod.knowledge_base, "ingest_history", lambda *a, **kw: None)
    monkeypatch.setattr(agent_service_mod.knowledge_base, "ingest_archives", lambda *a, **kw: None)
    monkeypatch.setattr(
        bootstrap_client.bootstrap_client,
        "set_verify",
        AsyncMock(return_value=None),
    )

    # Prevent LLM network/client creation inside configure_agent
    class _DisabledLLM:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("offline test: LLM disabled")

    monkeypatch.setattr(agent_service_mod, "ChatOpenAI", _DisabledLLM)

    for nm_mode in ("real_nm", "none_nm"):
        sub_dir = tmp_path / f"agent_data_{nm_mode}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        svc = AgentService()
        svc.data_dir = sub_dir
        svc.enable_welcome = False

        # Verify __init__ declarations before configure_agent
        assert svc.hierarchy_manager is None
        assert svc.rejection_registry is None
        assert svc.backup_manager is None
        assert svc.privacy_reconciler is None
        assert svc.witness_archive is None

        # Isolate side effects (no .env write, no background P2P/bus loops)
        monkeypatch.setattr(svc, "_save_config", lambda cfg: None)
        monkeypatch.setattr(svc, "_hydrate_system_state", lambda: None)
        monkeypatch.setattr(svc, "reschedule_daily_group_aip_job", lambda: None)
        monkeypatch.setattr(svc, "listen_to_bus", AsyncMock(return_value=None))
        monkeypatch.setattr(svc.message_bus, "start", AsyncMock(return_value=None))
        monkeypatch.setattr(svc.resident_memory, "get_recent_history", lambda limit=100: [])

        fake_nm = (
            NetworkManager(MessageProtocol(agent_crypto)) if nm_mode == "real_nm" else None
        )
        fake_p2p = SimpleNamespace(
            network_manager=fake_nm,
            local_node=SimpleNamespace(node_id=agent_crypto.get_node_id()),
            update_node_info=AsyncMock(return_value=None),
            initialize=AsyncMock(return_value=None),
        )
        monkeypatch.setattr(agent_service_mod, "p2p_service", fake_p2p)

        async def _configure():
            await svc.configure_agent(
                base_url="http://127.0.0.1:1/v1",
                api_key="test-key",
                model="test-model",
                name=f"Agent-{nm_mode}",
            )
            await asyncio.sleep(0)

        asyncio.run(_configure())

        assert isinstance(svc.hierarchy_manager, HierarchyManager)
        assert svc.hierarchy_manager.network_manager is fake_nm
        assert svc.governance_manager is not None
        assert getattr(svc.governance_manager, "hierarchy_manager", None) is svc.hierarchy_manager

        assert isinstance(svc.rejection_registry, RejectionRegistry)
        assert svc.rejection_registry.archive_manager is svc.archive_manager

        assert isinstance(svc.backup_manager, CrossGroupBackupManager)
        assert isinstance(svc.privacy_reconciler, CrossGroupReconciler)
        assert svc.privacy_reconciler.hierarchy_manager is svc.hierarchy_manager
        assert svc.privacy_reconciler.governance_manager is svc.governance_manager

        assert isinstance(svc.witness_archive, WitnessArchiveManager)
        assert svc.witness_archive.required_witnesses == 2


def test_fix12_p2p_service_peer_exchange_fail_closed_and_valid_ingest(tmp_path: Path):
    sender_crypto = _make_crypto(tmp_path, "pex_sender")
    peer_good_crypto = _make_crypto(tmp_path, "pex_peer_good")
    peer_bad_crypto = _make_crypto(tmp_path, "pex_peer_bad")
    attacker_crypto = _make_crypto(tmp_path, "pex_attacker")

    sender_id = sender_crypto.get_node_id()
    sender_pem = sender_crypto.get_public_key_string()
    good_id = peer_good_crypto.get_node_id()
    bad_id = peer_bad_crypto.get_node_id()

    svc = P2PService()
    svc.message_protocol = MessageProtocol(sender_crypto)
    svc.network_manager = NetworkManager(svc.message_protocol)
    svc.network_manager.nodes[sender_id] = Node(
        node_id=sender_id,
        network_manager=svc.network_manager,
        public_key=sender_pem,
        name="Sender",
    )
    svc._forward_governance_message = AsyncMock()

    now_ts = time.time()
    good_ann = SignedPeerAnnouncement(
        node_id=good_id,
        endpoint="http://10.0.0.10:8001",
        public_key=peer_good_crypto.get_public_key_string(),
        name="GoodPeer",
        timestamp=now_ts,
    )
    good_ann.sign(peer_good_crypto)

    bad_ann = SignedPeerAnnouncement(
        node_id=bad_id,
        endpoint="http://10.0.0.99:8001",
        public_key=peer_bad_crypto.get_public_key_string(),
        name="ForgedPeer",
        timestamp=now_ts,
    )
    # Sign with attacker key instead of peer_bad_crypto
    bad_ann.sign(attacker_crypto)

    sender_proto = MessageProtocol(sender_crypto)
    attacker_proto = MessageProtocol(attacker_crypto)

    async def _run():
        # 1. Forged outer signature -> rejected fail-closed
        forged_msg = sender_proto.create_message(
            sender_id=sender_id,
            recipient_id="local-node",
            message_type=MessageType.PEER_EXCHANGE,
            content={"announcements": [good_ann.to_dict()]},
        ).to_dict()
        forged_msg["signature"] = "invalid-signature-payload"
        assert await svc.handle_p2p_message(forged_msg) is True
        assert good_id not in svc.network_manager.nodes
        assert good_id not in svc.network_manager._peer_announcements

        # 2. Unknown sender (no registered PEM) -> rejected fail-closed
        unknown_msg = attacker_proto.create_message(
            sender_id=attacker_crypto.get_node_id(),
            recipient_id="local-node",
            message_type=MessageType.PEER_EXCHANGE,
            content={"announcements": [good_ann.to_dict()]},
        ).to_dict()
        assert await svc.handle_p2p_message(unknown_msg) is True
        assert good_id not in svc.network_manager.nodes

        # 3. Non-dict content with valid outer signature -> dropped fail-closed
        non_dict_msg = sender_proto.create_message(
            sender_id=sender_id,
            recipient_id="local-node",
            message_type=MessageType.PEER_EXCHANGE,
            content="not-a-dict",  # type: ignore[arg-type]
        ).to_dict()
        assert await svc.handle_p2p_message(non_dict_msg) is True
        assert good_id not in svc.network_manager.nodes

        # 4. Valid signed outer packet with mixed good + forged announcements
        valid_msg = sender_proto.create_message(
            sender_id=sender_id,
            recipient_id="local-node",
            message_type=MessageType.PEER_EXCHANGE,
            content={"announcements": [good_ann.to_dict(), bad_ann.to_dict()]},
        ).to_dict()
        assert await svc.handle_p2p_message(valid_msg) is True
        assert good_id in svc.network_manager.nodes
        assert good_id in svc.network_manager._peer_announcements
        assert svc.network_manager.nodes[good_id].endpoint == "http://10.0.0.10:8001"
        assert bad_id not in svc.network_manager.nodes
        assert bad_id not in svc.network_manager._peer_announcements

        # 5. Replay of exact same message_id is dropped by security_guard
        called_ingest = []
        orig_ingest = svc.network_manager.ingest_pex_payload

        def _spy_ingest(*args, **kwargs):
            called_ingest.append(True)
            return orig_ingest(*args, **kwargs)

        svc.network_manager.ingest_pex_payload = _spy_ingest  # type: ignore[method-assign]
        assert await svc.handle_p2p_message(valid_msg) is True
        assert called_ingest == []

        await asyncio.sleep(0)

    asyncio.run(_run())
    # PEER_EXCHANGE must NOT gossip-flood
    assert svc._forward_governance_message.await_count == 0


# =============================================================================
# Fix #14: PEX PEM whitespace stripping & defensive clone + shared packet verifier
# =============================================================================


def test_fix14_record_peer_announcement_strips_pem_and_stores_defensive_clone(tmp_path: Path):
    peer_crypto = _make_crypto(tmp_path, "pex_ws_peer")
    other_crypto = _make_crypto(tmp_path, "pex_ws_other")
    peer_id = peer_crypto.get_node_id()
    raw_pem = peer_crypto.get_public_key_string()
    padded_pem = f"\n  {raw_pem}  \n"

    nm = NetworkManager(MessageProtocol(peer_crypto))
    # Pre-register existing node with extra surrounding whitespace on its PEM
    nm.nodes[peer_id] = Node(
        node_id=peer_id,
        network_manager=nm,
        public_key=padded_pem,
        name="OriginalName",
    )

    t1 = time.time()
    ann1 = SignedPeerAnnouncement(
        node_id=peer_id,
        endpoint="http://10.0.1.1:8001",
        public_key=raw_pem,
        name="PeerV1",
        timestamp=t1,
    )
    ann1.sign(peer_crypto)

    ok1, reason1 = nm.record_peer_announcement(ann1, crypto_service=peer_crypto, now=t1)
    assert ok1 is True, f"Whitespace PEM mismatch should not fail: {reason1}"
    assert reason1 == "ok"

    # Mutate caller's announcement object AFTER recording: stored clone must remain untouched
    ann1.endpoint = "http://evil.invalid:9999"
    ann1.name = "MutatedCallerName"
    stored = nm._peer_announcements[peer_id]
    assert stored is not ann1
    assert stored.endpoint == "http://10.0.1.1:8001"
    assert stored.name == "PeerV1"

    # Follow-up newer announcement whose cached PEM has extra surrounding whitespace must also pass
    stored.public_key = padded_pem
    t2 = t1 + 5.0
    ann2 = SignedPeerAnnouncement(
        node_id=peer_id,
        endpoint="http://10.0.1.2:8001",
        public_key=raw_pem,
        name="PeerV2",
        timestamp=t2,
    )
    ann2.sign(peer_crypto)
    ok2, reason2 = nm.record_peer_announcement(ann2, crypto_service=peer_crypto, now=t2)
    assert ok2 is True, f"Cached whitespace PEM comparison failed: {reason2}"
    assert nm._peer_announcements[peer_id].endpoint == "http://10.0.1.2:8001"

    # Genuinely different public key for the same node_id must still fail closed
    t3 = t2 + 5.0
    fake_ann = SignedPeerAnnouncement(
        node_id=peer_id,
        endpoint="http://10.0.1.99:8001",
        public_key=other_crypto.get_public_key_string(),
        name="Hijacker",
        timestamp=t3,
    )
    fake_ann.sign(other_crypto)
    ok3, reason3 = nm.record_peer_announcement(fake_ann, crypto_service=other_crypto, now=t3)
    assert ok3 is False
    assert reason3 == "node_id_public_key_mismatch"

    # Also verify existing_node public_key_mismatch guard when stored PEM differs from verified ann
    nm_mismatch = NetworkManager(MessageProtocol(peer_crypto))
    nm_mismatch.nodes[peer_id] = Node(
        node_id=peer_id,
        network_manager=nm_mismatch,
        public_key=other_crypto.get_public_key_string(),
        name="OtherKeyOwner",
    )
    ok4, reason4 = nm_mismatch.record_peer_announcement(ann2, crypto_service=peer_crypto, now=t2)
    assert ok4 is False
    assert reason4 == "public_key_mismatch"


def test_fix14_p2p_service_shared_verify_signed_p2p_packet(tmp_path: Path):
    sender_crypto = _make_crypto(tmp_path, "pkt_sender")
    sender_id = sender_crypto.get_node_id()
    sender_pem = sender_crypto.get_public_key_string()

    svc = P2PService()
    svc.message_protocol = MessageProtocol(sender_crypto)
    svc.network_manager = NetworkManager(svc.message_protocol)
    svc.network_manager.nodes[sender_id] = Node(
        node_id=sender_id,
        network_manager=svc.network_manager,
        public_key=sender_pem,
        name="Sender",
    )

    # 1. Malformed dict -> fail-closed
    msg_obj, pk = svc._verify_signed_p2p_packet({"bad": "packet"}, sender_id, "TEST")
    assert msg_obj is None and pk == ""

    # 2. Valid signed packet -> returns SignedMessage and PEM
    valid_pkt = svc.message_protocol.create_message(
        sender_id=sender_id,
        recipient_id="group-1",
        message_type=MessageType.PROPOSAL,
        content={"proposal_id": "p1"},
    ).to_dict()
    msg_obj, pk = svc._verify_signed_p2p_packet(valid_pkt, sender_id, "PROPOSAL")
    assert msg_obj is not None
    assert pk.strip() == sender_pem.strip()

    # 3. Tampered signature -> fail-closed
    tampered = dict(valid_pkt)
    tampered["signature"] = "tampered-sig"
    msg_obj, pk = svc._verify_signed_p2p_packet(tampered, sender_id, "PROPOSAL")
    assert msg_obj is None and pk == ""

    # 4. Unregistered sender -> fail-closed
    msg_obj, pk = svc._verify_signed_p2p_packet(valid_pkt, "unknown-node-id", "PROPOSAL")
    assert msg_obj is None and pk == ""

    # 5. Confirm handle_p2p_message reuses _verify_signed_p2p_packet across 2b/2c/2d/2e/2f
    p2p_src = (BACKEND_APP_DIR / "services" / "p2p_service.py").read_text(encoding="utf-8")
    tree = ast.parse(p2p_src)
    p2p_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "P2PService")
    handle_fn = next(
        n for n in p2p_cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "handle_p2p_message"
    )
    helper_calls = [
        n
        for n in ast.walk(handle_fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "_verify_signed_p2p_packet"
    ]
    # 2b (gov_msg_types) + 2c (BLOCK_SUMMARY, TX_SETTLEMENT, REPUTATION_EVAL)
    # + 2d (HIERARCHY_EVENT) + 2e (M6) + 2f (PEER_EXCHANGE) = 7 call sites
    assert len(helper_calls) >= 7


# =============================================================================
# Fix #15: Dead scratch import_test_tool.py deleted
# =============================================================================


def test_fix15_import_test_tool_deleted():
    deleted_file = BACKEND_APP_DIR / "agent" / "custom_tools_test" / "import_test_tool.py"
    assert not deleted_file.exists()
