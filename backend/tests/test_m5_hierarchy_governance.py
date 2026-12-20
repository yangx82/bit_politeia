# -*- coding: utf-8 -*-
"""
Test Suite: Milestone M5 — Cross-Level Democratic Centralism Organization Engine.

100% deterministic offline unit & integration tests:
- Real CryptoService RSA/PEM keypairs (isolated per test in tmp_path).
- Isolated p2p_service / agent_service / session_manager state per test.
- Zero live LLM calls, zero network calls, zero writes to backend/data/.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

from app.p2p_community.governance import (
    Election,
    ElectionType,
    GovernanceManager,
    Vote,
)
from app.p2p_community.hierarchy_manager import (
    MAX_GROUP_SIZE,
    MAX_LEVELS,
    MERGE_THRESHOLD,
    MIN_GROUP_SIZE,
    SPLIT_THRESHOLD,
    CoreApprovalRequest,
    HierarchyEvent,
    HierarchyManager,
    MergePlan,
    SplitPlan,
    TransferDirective,
)
from app.p2p_community.message_protocol import MessageProtocol, MessageType, SignedMessage
from app.p2p_community.models import Group, Node
from app.p2p_community.security_guard import ReplayAndRateGuard
from app.services.agent_service import agent_service
from app.services.crypto_service import CryptoService
from app.services.p2p_service import p2p_service

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------

def _make_node_env(tmp_path: Path, name: str):
    crypto = CryptoService(key_dir=str(tmp_path / f"keys_{name}"))
    proto = MessageProtocol(crypto)
    return crypto, crypto.get_node_id(), proto


class _FakeNetworkManager:
    def __init__(self, groups: dict[str, Group] | None = None, nodes: dict[str, Node] | None = None):
        self.groups: dict[str, Group] = groups if groups is not None else {}
        self.nodes: dict[str, Node] = nodes if nodes is not None else {}
        self.message_protocol = None
        self.route_message = AsyncMock(return_value=True)
        self._gossip_broadcast = AsyncMock(return_value=True)

    def get_group(self, group_id: str) -> Group | None:
        return self.groups.get(group_id)

    def get_node(self, node_id: str) -> Node | None:
        return self.nodes.get(node_id)


def _add_node(nm: _FakeNetworkManager, node_id: str, pubkey: str = "", groups: list[str] | None = None) -> Node:
    node = Node(node_id=node_id, network_manager=nm, public_key=pubkey, name=node_id)
    nm.nodes[node_id] = node
    for gid in groups or []:
        grp = nm.groups[gid]
        grp.add_member(node_id)
        node.group_ids.add(gid)
    node.sync_level_from_groups()
    return node


def _build_group_with_members(
    nm: _FakeNetworkManager,
    group_id: str,
    level: int,
    parent_id: str | None,
    count: int,
    prefix: str,
    core_ids: list[str] | None = None,
) -> Group:
    grp = Group(group_id=group_id, level=level, parent_id=parent_id)
    nm.groups[group_id] = grp
    if parent_id and parent_id in nm.groups:
        nm.groups[parent_id].add_child(group_id)
    for i in range(count):
        nid = f"{prefix}_{i:02d}"
        _add_node(nm, nid, groups=[group_id])
    if core_ids:
        grp.update_core_nodes(core_ids)
    return grp


def _make_signed_hierarchy_event(
    crypto: CryptoService,
    event_id: str,
    event_type: str,
    group_id: str,
    parent_group_id: str | None,
    actor_id: str,
    payload: dict,
) -> HierarchyEvent:
    ev = HierarchyEvent(
        event_id=event_id,
        event_type=event_type,
        group_id=group_id,
        parent_group_id=parent_group_id,
        actor_id=actor_id,
        actor_public_key=crypto.get_public_key_string(),
        payload=payload,
    )
    ev.sign(crypto)
    return ev


@pytest.fixture
def isolated_p2p_m5(tmp_path, monkeypatch):
    """Isolate p2p_service and agent_service singletons for offline M5 routing tests."""
    local_crypto, local_id, local_proto = _make_node_env(tmp_path, "local_m5")
    nm = _FakeNetworkManager()
    nm.message_protocol = local_proto
    local_node = _add_node(nm, local_id, pubkey=local_crypto.get_public_key_string())

    monkeypatch.setattr(p2p_service, "_initialized", True)
    monkeypatch.setattr(p2p_service, "local_node", local_node)
    monkeypatch.setattr(p2p_service, "network_manager", nm)
    monkeypatch.setattr(p2p_service, "message_protocol", local_proto)
    monkeypatch.setattr(p2p_service, "security_guard", ReplayAndRateGuard())
    monkeypatch.setattr(p2p_service, "gossip_batcher", MagicMock(should_broadcast=MagicMock(return_value=(True, 0.0, None))))

    # Clear any pre-existing managers on agent_service
    monkeypatch.setattr(agent_service, "governance_manager", None, raising=False)
    monkeypatch.setattr(agent_service, "hierarchy_manager", None, raising=False)

    return SimpleNamespace(
        crypto=local_crypto,
        node_id=local_id,
        proto=local_proto,
        nm=nm,
        local_node=local_node,
        tmp_path=tmp_path,
    )


# ---------------------------------------------------------------------------
# 1. Constants & models.py enhancements
# ---------------------------------------------------------------------------

def test_m5_constants_and_models_enhancements(tmp_path):
    assert MAX_LEVELS == 11
    assert MIN_GROUP_SIZE == 3
    assert MAX_GROUP_SIZE == 25
    assert SPLIT_THRESHOLD == 25
    assert MERGE_THRESHOLD == 3
    assert MessageType.HIERARCHY_EVENT.value == "hierarchy_event"

    nm = _FakeNetworkManager()
    root = Group("root", level=2)
    child = Group("child", level=1, parent_id="root")
    grandchild = Group("gc", level=0, parent_id="child")
    other = Group("other", level=2)
    nm.groups.update({"root": root, "child": child, "gc": grandchild, "other": other})

    assert root.max_subgroups == 7
    assert root.status == "active"
    assert root.merged_into is None
    assert root.split_children == []

    # add_child deduplication
    assert root.add_child("child") is True
    assert root.add_child("child") is True
    assert root.child_ids == ["child"]

    # adjacency
    assert root.is_adjacent_to(child) is True
    assert child.is_adjacent_to(root) is True
    assert root.is_adjacent_to(root) is False
    assert root.is_adjacent_to(grandchild) is False
    assert root.is_adjacent_to(other) is False

    # to_dict includes new M5 fields
    d = root.to_dict()
    assert d["max_subgroups"] == 7
    assert d["status"] == "active"
    assert d["merged_into"] is None
    assert d["split_children"] == []

    # sync_level_from_groups
    n = _add_node(nm, "alice", groups=["child", "root"])
    assert n.level == 2
    n.group_ids.clear()
    assert n.sync_level_from_groups() == 1

    # Node.receive_message drops invalid-sig hierarchy_event (in is_governance tuple)
    sender_crypto, sender_id, sender_proto = _make_node_env(tmp_path, "sender_m")
    nm.message_protocol = sender_proto
    _add_node(nm, sender_id, pubkey=sender_crypto.get_public_key_string())
    bad_msg = sender_proto.create_message(
        sender_id=sender_id,
        recipient_id=n.node_id,
        message_type=MessageType.HIERARCHY_EVENT,
        content={"event_id": "e1"},
    )
    bad_dict = bad_msg.to_dict()
    bad_dict["signature"] = "invalid_tampered_signature"
    asyncio.run(n.receive_message(bad_dict))
    assert n.inbox == []


# ---------------------------------------------------------------------------
# 2. Cycle-safe Tree / LCA / Affiliation Auditor
# ---------------------------------------------------------------------------

def test_cycle_safe_ancestors_lca_and_affiliation_auditor():
    nm = _FakeNetworkManager()
    g_root = Group("L3", level=3)
    g_l2a = Group("L2_a", level=2, parent_id="L3")
    g_l2b = Group("L2_b", level=2, parent_id="L3")
    g_l1a = Group("L1_a", level=1, parent_id="L2_a")
    g_l1b = Group("L1_b", level=1, parent_id="L2_b")
    g_root.add_child("L2_a")
    g_root.add_child("L2_b")
    g_l2a.add_child("L1_a")
    g_l2b.add_child("L1_b")
    g_iso = Group("ISO", level=1)
    nm.groups.update({"L3": g_root, "L2_a": g_l2a, "L2_b": g_l2b, "L1_a": g_l1a, "L1_b": g_l1b, "ISO": g_iso})

    hm = HierarchyManager(network_manager=nm)

    assert hm.get_ancestors("L1_a") == ["L2_a", "L3"]
    assert hm.get_ancestors("L3") == []
    assert hm.is_descendant("L1_a", "L3") is True
    assert hm.is_descendant("L1_a", "L1_a") is False
    assert hm.is_descendant("L1_a", "L2_b") is False
    assert hm.find_lca_group("L1_a", "L1_b") == "L3"
    assert hm.find_lca_group("L1_a", "L2_a") == "L2_a"
    assert hm.find_lca_group("L1_a", "L1_a") == "L1_a"
    assert hm.find_lca_group("L1_a", "ISO") is None
    assert hm.find_lca_group("L1_a", "MISSING") is None

    # Affiliation auditor
    _add_node(nm, "ok_1", groups=["L1_a"])
    assert hm.validate_node_affiliation("ok_1") == (True, "ok")

    _add_node(nm, "ok_2", groups=["L1_a", "L2_a"])
    assert hm.validate_node_affiliation("ok_2") == (True, "ok")

    bad_non_adj = _add_node(nm, "bad_adj", groups=["L1_a", "L3"])
    ok, reason = hm.validate_node_affiliation(bad_non_adj.node_id)
    assert ok is False and "non_adjacent" in reason

    bad_three = _add_node(nm, "bad_3", groups=["L1_a", "L2_a", "L3"])
    ok, reason = hm.validate_node_affiliation(bad_three.node_id)
    assert ok is False and "too_many_groups:3" == reason

    # Cycle guard
    g_c1 = Group("C1", level=1, parent_id="C2")
    g_c2 = Group("C2", level=1, parent_id="C1")
    nm.groups.update({"C1": g_c1, "C2": g_c2})
    assert hm.get_ancestors("C1") == ["C2"]
    assert hm.find_lca_group("C1", "C2") == "C2"
    assert hm.find_lca_group("C1", "ISO") is None


# ---------------------------------------------------------------------------
# 3. Auto-split (>25)
# ---------------------------------------------------------------------------

def test_auto_split_balanced_snake_draft_and_archival():
    nm = _FakeNetworkManager()
    parent = Group("P", level=2, max_subgroups=7)
    nm.groups["P"] = parent
    hm = HierarchyManager(network_manager=nm)

    # Exactly 25 -> no split
    _build_group_with_members(nm, "G25", level=1, parent_id="P", count=25, prefix="m")
    assert hm.plan_group_split("G25") is None

    # 26 -> balanced 13/13 split with reputation snake-draft
    g26 = _build_group_with_members(nm, "G26", level=1, parent_id="P", count=26, prefix="u", core_ids=["u_00"])
    scores = {f"u_{i:02d}": float(100 - i) for i in range(26)}
    plan = hm.plan_group_split("G26", reputation_scores=scores, new_ids=("G26_A", "G26_B"))
    assert plan is not None
    assert plan.source_group_id == "G26"
    assert plan.child_group_ids == ("G26_A", "G26_B")
    # Snake-draft order: idx0->A, idx1->B, idx2->B, idx3->A ...
    assert "u_00" in plan.assignments["G26_A"]
    assert "u_01" in plan.assignments["G26_B"]
    assert "u_02" in plan.assignments["G26_B"]
    assert "u_03" in plan.assignments["G26_A"]
    assert len(plan.assignments["G26_A"]) == 13
    assert len(plan.assignments["G26_B"]) == 13

    # Plan round-trip
    assert SplitPlan.from_dict(plan.to_dict()).to_dict() == plan.to_dict()

    ok, reason = hm.execute_group_split(plan)
    assert ok is True and reason == "split_executed"
    assert g26.status == "split_archived"
    assert g26.split_children == ["G26_A", "G26_B"]
    assert g26.members == set()
    assert g26.core_node_ids == []
    assert "G26" not in parent.child_ids
    assert "G26_A" in parent.child_ids and "G26_B" in parent.child_ids
    assert len(nm.groups["G26_A"].members) == 13
    assert len(nm.groups["G26_B"].members) == 13

    # Every node belongs strictly to its new child group
    for i in range(26):
        nid = f"u_{i:02d}"
        assert "G26" not in nm.nodes[nid].group_ids
        assert len(nm.nodes[nid].group_ids) == 1
        assert hm.validate_node_affiliation(nid) == (True, "ok")

    # Reject re-splitting archived group
    ok_again, reason_again = hm.execute_group_split(plan)
    assert ok_again is False and "not_active" in reason_again

    # Reject split exceeding parent max_subgroups
    small_parent = Group("SP", level=2, max_subgroups=2)
    nm.groups["SP"] = small_parent
    _build_group_with_members(nm, "SP_full", level=1, parent_id="SP", count=26, prefix="sf")
    _build_group_with_members(nm, "SP_other", level=1, parent_id="SP", count=3, prefix="so")
    blocked_plan = hm.plan_group_split("SP_full", new_ids=("SP_a", "SP_b"))
    assert blocked_plan is not None
    ok_cap, reason_cap = hm.execute_group_split(blocked_plan)
    assert ok_cap is False and reason_cap == "parent_max_subgroups_exceeded"


# ---------------------------------------------------------------------------
# 4. Auto-merge (<3)
# ---------------------------------------------------------------------------

def test_auto_merge_sibling_preferred_and_capacity_guard():
    nm = _FakeNetworkManager()
    p1 = Group("P1", level=2)
    p2 = Group("P2", level=2)
    nm.groups.update({"P1": p1, "P2": p2})
    hm = HierarchyManager(network_manager=nm)

    # Size 3 -> no merge (remove afterward so sibling-preference checks G_sib vs G_other cleanly)
    _build_group_with_members(nm, "G3", level=1, parent_id="P1", count=3, prefix="g3")
    assert hm.plan_group_merge("G3") is None
    del nm.groups["G3"]
    p1.remove_child("G3")

    # Empty -> no merge (remove afterward so sibling-preference checks populated siblings)
    g0 = Group("G0", level=1, parent_id="P1")
    nm.groups["G0"] = g0
    p1.add_child("G0")
    assert hm.plan_group_merge("G0") is None
    del nm.groups["G0"]
    p1.remove_child("G0")

    # Size 2 under P1: prefer sibling G_sib (size 5) over non-sibling G_other (size 3)
    g_src = _build_group_with_members(nm, "G_src", level=1, parent_id="P1", count=2, prefix="src", core_ids=["src_00"])
    g_sib = _build_group_with_members(nm, "G_sib", level=1, parent_id="P1", count=5, prefix="sib")
    _build_group_with_members(nm, "G_other", level=1, parent_id="P2", count=3, prefix="oth")

    plan = hm.plan_group_merge("G_src")
    assert plan is not None
    assert plan.target_group_id == "G_sib"
    assert MergePlan.from_dict(plan.to_dict()).to_dict() == plan.to_dict()

    ok, reason = hm.execute_group_merge(plan)
    assert ok is True and reason == "merge_executed"
    assert g_src.status == "merged"
    assert g_src.merged_into == "G_sib"
    assert g_src.members == set()
    assert g_src.core_node_ids == []
    assert "G_src" not in p1.child_ids
    assert len(g_sib.members) == 7
    assert "src_00" in g_sib.members and "src_01" in g_sib.members
    assert nm.nodes["src_00"].group_ids == {"G_sib"}

    # Reject merge exceeding MAX_GROUP_SIZE (25)
    g_tiny = _build_group_with_members(nm, "G_tiny", level=1, parent_id="P2", count=2, prefix="tn")
    _build_group_with_members(nm, "G_full", level=1, parent_id="P2", count=24, prefix="fl")
    bad_plan = MergePlan(
        source_group_id="G_tiny",
        target_group_id="G_full",
        parent_id="P2",
        level=1,
        moved_members=sorted(g_tiny.members),
    )
    ok_ov, reason_ov = hm.execute_group_merge(bad_plan)
    assert ok_ov is False and reason_ov == "merged_size_exceeds_max"


# ---------------------------------------------------------------------------
# 5. Dual-layer core promotion / demotion / L_{i+2} auto-detachment
# ---------------------------------------------------------------------------

def test_core_promotion_demotion_and_l3_auto_detachment():
    nm = _FakeNetworkManager()
    l3 = Group("L3", level=3)
    l2 = Group("L2", level=2, parent_id="L3")
    l1_a = Group("L1_a", level=1, parent_id="L2")
    l1_b = Group("L1_b", level=1, parent_id="L2")
    l3.add_child("L2")
    l2.add_child("L1_a")
    l2.add_child("L1_b")
    nm.groups.update({"L3": l3, "L2": l2, "L1_a": l1_a, "L1_b": l1_b})

    _add_node(nm, "root_boss", groups=["L3"])
    _add_node(nm, "l2_boss", groups=["L2"])
    _add_node(nm, "alice", groups=["L1_a"])
    _add_node(nm, "old_core", groups=["L1_a", "L2"])
    _add_node(nm, "shared_core", groups=["L1_a", "L1_b"])
    l2.add_member("shared_core")
    l1_a.update_core_nodes(["old_core", "shared_core"])
    l1_b.update_core_nodes(["shared_core"])
    l2.update_core_nodes(["l2_boss"])
    l3.update_core_nodes(["root_boss"])

    hm = HierarchyManager(network_manager=nm)

    # Root group approves immediately
    ok_r, req_r, status_r = hm.submit_core_election_for_approval("L3", ["root_boss"])
    assert ok_r is True and status_r == "approved" and req_r is not None
    assert CoreApprovalRequest.from_dict(req_r.to_dict()).request_id == req_r.request_id

    # L1_a -> L2 election: alice replaces old_core; shared_core also defeated in L1_a (stays core in L1_b!)
    ok_s, req_l1, status_s = hm.submit_core_election_for_approval(
        "L1_a",
        elected_core_ids=["alice"],
        outgoing_core_ids=["old_core", "shared_core"],
    )
    assert ok_s is True and status_s == "pending_parent_approval" and req_l1 is not None
    assert "alice" not in l2.members  # Not promoted before parent approval

    # Unauthorized approver / empty expected set rejected
    assert hm.decide_core_approval(req_l1.request_id, "alice", True)[0] is False
    assert hm.decide_core_approval(req_l1.request_id, "l2_boss", True, expected_parent_core_ids=set())[0] is False

    # Parent approves
    ok_a, res_a, status_a = hm.decide_core_approval(req_l1.request_id, "l2_boss", True, reason="verified")
    assert ok_a is True and status_a == "approved"
    assert l1_a.core_node_ids == ["alice"]
    assert "alice" in l2.members
    assert nm.nodes["alice"].group_ids == {"L1_a", "L2"}
    assert nm.nodes["alice"].level == 2
    # old_core exited L2 completely; shared_core remains in L2 because it is still core of L1_b!
    assert "old_core" not in l2.members
    assert "L2" not in nm.nodes["old_core"].group_ids
    assert "shared_core" in l2.members
    assert "old_core" in res_a["demoted_from_parent"]
    assert "shared_core" not in res_a["demoted_from_parent"]
    assert hm.validate_node_affiliation("alice") == (True, "ok")

    # Now alice wins L2 core election -> promoted to L3 -> MUST auto-detach from L1_a & revoke L1_a core status!
    ok_s2, req_l2, status_s2 = hm.submit_core_election_for_approval("L2", elected_core_ids=["alice"])
    assert ok_s2 is True and status_s2 == "pending_parent_approval"
    ok_a2, res_a2, status_a2 = hm.decide_core_approval(req_l2.request_id, "root_boss", True)
    assert ok_a2 is True and status_a2 == "approved"
    assert res_a2["detached_members"] == {"alice": ["L1_a"]}
    assert "alice" in l3.members
    assert "alice" in l2.members and "alice" in l2.core_node_ids
    assert "alice" not in l1_a.members
    assert "alice" not in l1_a.core_node_ids
    assert nm.nodes["alice"].group_ids == {"L2", "L3"}
    assert nm.nodes["alice"].level == 3
    assert hm.validate_node_affiliation("alice") == (True, "ok")


# ---------------------------------------------------------------------------
# 6. Cross-group transfer directive
# ---------------------------------------------------------------------------

def test_cross_group_transfer_auth_crypto_and_bounds(tmp_path):
    sup_crypto, sup_id, _ = _make_node_env(tmp_path, "sup")
    bad_crypto, bad_id, _ = _make_node_env(tmp_path, "bad")

    nm = _FakeNetworkManager()
    root = Group("R", level=2)
    g_a = _build_group_with_members(nm, "A", level=1, parent_id="R", count=4, prefix="a", core_ids=["a_00"])
    g_b = _build_group_with_members(nm, "B", level=1, parent_id="R", count=25, prefix="b")
    g_c = _build_group_with_members(nm, "C", level=1, parent_id="R", count=4, prefix="c")
    nm.groups["R"] = root
    root.add_child("A")
    root.add_child("B")
    root.add_child("C")
    g_a.parent_id = "R"
    g_b.parent_id = "R"
    g_c.parent_id = "R"
    _add_node(nm, sup_id, pubkey=sup_crypto.get_public_key_string(), groups=["R"])
    _add_node(nm, bad_id, pubkey=bad_crypto.get_public_key_string())
    root.update_core_nodes([sup_id])

    hm = HierarchyManager(network_manager=nm)

    # Target already at 25 -> rejected
    d_full = TransferDirective("d_full", "a_00", "A", "B", "R", sup_id, reason="cap")
    d_full.sign(sup_crypto)
    ok_f, reason_f = hm.execute_cross_group_transfer(d_full, crypto_service=sup_crypto)
    assert ok_f is False and reason_f == "target_group_exceeds_max_size"

    # Non-common-ancestor issuer -> rejected
    d_non_anc = TransferDirective("d_na", "a_00", "A", "C", "A", "a_00", reason="no")
    ok_na, reason_na = hm.execute_cross_group_transfer(d_non_anc)
    assert ok_na is False and reason_na == "issuer_not_common_ancestor"

    # Unauthorized actor -> rejected
    d_unauth = TransferDirective("d_ua", "a_00", "A", "C", "R", bad_id, reason="spoof")
    d_unauth.sign(bad_crypto)
    ok_ua, reason_ua = hm.execute_cross_group_transfer(d_unauth, crypto_service=bad_crypto)
    assert ok_ua is False and reason_ua == "unauthorized_superior_actor"

    # Tampered signature -> rejected
    d_bad_sig = TransferDirective("d_bs", "a_00", "A", "C", "R", sup_id, reason="ok")
    d_bad_sig.sign(sup_crypto)
    d_bad_sig.reason = "tampered"
    ok_bs, reason_bs = hm.execute_cross_group_transfer(d_bad_sig, crypto_service=sup_crypto)
    assert ok_bs is False and reason_bs == "invalid_signature"

    # Valid transfer (A: 4 -> 3 allowed, departs A core cleanly)
    d_ok = TransferDirective("d_ok", "a_00", "A", "C", "R", sup_id, reason="rebalance")
    d_ok.sign(sup_crypto)
    assert TransferDirective.from_dict(d_ok.to_dict()).directive_id == "d_ok"
    ok_t, reason_t = hm.execute_cross_group_transfer(d_ok, crypto_service=sup_crypto)
    assert ok_t is True and reason_t == "transfer_executed"
    assert "a_00" not in g_a.members and "a_00" not in g_a.core_node_ids
    assert "a_00" in g_c.members
    assert nm.nodes["a_00"].group_ids == {"C"}

    # Source now at 3 -> transferring another would drop to 2 (<3) -> rejected
    d_min = TransferDirective("d_min", "a_01", "A", "C", "R", sup_id, reason="too few")
    d_min.sign(sup_crypto)
    ok_m, reason_m = hm.execute_cross_group_transfer(d_min, crypto_service=sup_crypto)
    assert ok_m is False and reason_m == "source_group_below_min_size"


# ---------------------------------------------------------------------------
# 7. Fail-closed HierarchyEvent & ingest_hierarchy_event (incl. bypass regressions)
# ---------------------------------------------------------------------------

def test_hierarchy_event_fail_closed_and_privilege_escalation_regressions(tmp_path):
    sup_crypto, sup_id, _ = _make_node_env(tmp_path, "sup_ev")
    child_crypto, child_id, _ = _make_node_env(tmp_path, "child_ev")
    unrel_crypto, unrel_id, _ = _make_node_env(tmp_path, "unrel_ev")

    nm = _FakeNetworkManager()
    root = Group("R", level=2)
    unrel = Group("U", level=2)
    nm.groups.update({"R": root, "U": unrel})
    g_a = _build_group_with_members(nm, "A", level=1, parent_id="R", count=4, prefix="a")
    g_b = _build_group_with_members(nm, "B", level=1, parent_id="R", count=4, prefix="b")
    _add_node(nm, sup_id, pubkey=sup_crypto.get_public_key_string(), groups=["R"])
    _add_node(nm, child_id, pubkey=child_crypto.get_public_key_string(), groups=["A"])
    _add_node(nm, unrel_id, pubkey=unrel_crypto.get_public_key_string(), groups=["U"])
    root.update_core_nodes([sup_id])
    g_a.update_core_nodes([child_id])
    unrel.update_core_nodes([unrel_id])

    hm = HierarchyManager(network_manager=nm)

    # Truthy non-bool verify_signature rejected
    ev_truthy = _make_signed_hierarchy_event(sup_crypto, "ev_t", "core_approval", "A", "R", sup_id, {})
    fake_truthy_crypto = SimpleNamespace(verify_signature=lambda *_: "yes")
    assert ev_truthy.verify(fake_truthy_crypto)[0] is False
    # Empty expected_core_node_ids rejected
    assert ev_truthy.verify(sup_crypto, expected_core_node_ids=set())[0] is False
    # Pubkey mismatch rejected
    assert ev_truthy.verify(sup_crypto, expected_public_key=child_crypto.get_public_key_string())[0] is False

    # REGRESSION 1: Child core omitting parent_group_id CANNOT self-approve its own core election
    ok_s, req, _ = hm.submit_core_election_for_approval("A", elected_core_ids=[child_id])
    assert ok_s is True and req is not None
    ev_self_approve = _make_signed_hierarchy_event(
        child_crypto,
        "ev_self_apr",
        "core_approval",
        group_id="A",
        parent_group_id=None,
        actor_id=child_id,
        payload={"request_id": req.request_id, "approve": True},
    )
    ok_sa, _ = hm.ingest_hierarchy_event(ev_self_approve, crypto_service=child_crypto)
    assert ok_sa is False
    assert hm.pending_approvals[req.request_id].status == "pending_parent_approval"

    # REGRESSION 2: Child core omitting parent_group_id CANNOT execute cross_group_transfer under R
    d_spoof = TransferDirective("d_sp", "a_00", "A", "B", "R", child_id)
    ev_tr_spoof = _make_signed_hierarchy_event(
        child_crypto,
        "ev_tr_spoof",
        "cross_group_transfer",
        group_id="A",
        parent_group_id=None,
        actor_id=child_id,
        payload={"directive": d_spoof.to_dict()},
    )
    ok_ts, _ = hm.ingest_hierarchy_event(ev_tr_spoof, crypto_service=child_crypto)
    assert ok_ts is False
    assert "a_00" in g_a.members

    # REGRESSION 3: Unrelated group core CANNOT split/merge group A by passing parent_group_id="U"
    g_big = _build_group_with_members(nm, "BIG", level=1, parent_id="R", count=26, prefix="bg")
    ev_split_spoof = _make_signed_hierarchy_event(
        unrel_crypto,
        "ev_sp_spoof",
        "group_split",
        group_id="BIG",
        parent_group_id="U",
        actor_id=unrel_id,
        payload={"new_ids": ["BIG_1", "BIG_2"]},
    )
    ok_ss, _ = hm.ingest_hierarchy_event(ev_split_spoof, crypto_service=unrel_crypto)
    assert ok_ss is False
    assert g_big.status == "active"

    # Valid parent approval + replay drop
    ev_apr_ok = _make_signed_hierarchy_event(
        sup_crypto,
        "ev_apr_ok",
        "core_approval",
        group_id="A",
        parent_group_id="R",
        actor_id=sup_id,
        payload={"request_id": req.request_id, "approve": True, "reason": "ok"},
    )
    ok_ao, reason_ao = hm.ingest_hierarchy_event(ev_apr_ok, crypto_service=sup_crypto)
    assert ok_ao is True and reason_ao == "approved"
    # Duplicate event_id rejected
    ok_dup, reason_dup = hm.ingest_hierarchy_event(ev_apr_ok, crypto_service=sup_crypto)
    assert ok_dup is False and reason_dup == "duplicate_event"

    # Valid superior core group_split event
    ev_split_ok = _make_signed_hierarchy_event(
        sup_crypto,
        "ev_sp_ok",
        "group_split",
        group_id="BIG",
        parent_group_id="R",
        actor_id=sup_id,
        payload={"new_ids": ["BIG_1", "BIG_2"]},
    )
    ok_sp, reason_sp = hm.ingest_hierarchy_event(ev_split_ok, crypto_service=sup_crypto)
    assert ok_sp is True and reason_sp == "split_executed"
    assert g_big.status == "split_archived"


# ---------------------------------------------------------------------------
# 8. governance.py M5 hooks & atomic persistence round-trip
# ---------------------------------------------------------------------------

def test_governance_m5_parent_approval_proposal_confirmation_and_persistence(tmp_path):
    store_path = tmp_path / "gov_m5.json"
    # Legacy store lacking M5 keys loads cleanly
    store_path.write_text(
        json.dumps({"proposals": {}, "active_elections": {}, "finished_elections": {}, "active_debates": {}}),
        encoding="utf-8",
    )

    gm = GovernanceManager(node_id="child_n1", storage_path=str(store_path))
    assert gm.pending_parent_approvals == {}
    assert gm.proposal_parent_confirmations == {}

    # 1. Legacy/root core election approval (no HM, no parent)
    res_legacy = gm.finalize_core_election_with_parent_approval("e_root", "ROOT", ["root_c1"])
    assert res_legacy == {"status": "approved", "elected_core_ids": ["root_c1"]}

    # 2. Local pending when HM is None but parent_group_id supplied
    res_local = gm.finalize_core_election_with_parent_approval(
        "e_local", "L1", ["c1"], outgoing_core_ids=["old_c"], parent_group_id="L2"
    )
    assert res_local["status"] == "pending_parent_approval"
    assert "e_local" in gm.pending_parent_approvals

    # 3. Attach HierarchyManager and verify delegated submission + finalize_expired_elections hook
    nm = _FakeNetworkManager()
    l2 = Group("L2", level=2)
    l1 = Group("L1", level=1, parent_id="L2")
    l2.add_child("L1")
    l2.update_core_nodes(["p_core"])
    l1.update_core_nodes(["old_core"])
    nm.groups.update({"L2": l2, "L1": l1})
    hm = HierarchyManager(network_manager=nm)
    gm.set_hierarchy_manager(hm)

    now = datetime.now(UTC)
    expired_elec = Election(
        election_id="e_core_exp",
        group_id="L1",
        election_type=ElectionType.CORE_NODE,
        initiator_id="child_n1",
        start_time=now - timedelta(minutes=60),
        end_time=now - timedelta(seconds=10),
        candidates=["cand_1", "old_core"],
        target_positions=1,
        eligible_voters={"v1", "v2", "v3"},
    )
    expired_elec.votes = {
        "v1": [Vote(voter_id="v1", candidate_id="cand_1", approval=True)],
        "v2": [Vote(voter_id="v2", candidate_id="cand_1", approval=True)],
        "v3": [Vote(voter_id="v3", candidate_id="cand_1", approval=True)],
    }
    gm.active_elections["e_core_exp"] = expired_elec

    finalized = gm.finalize_expired_elections()
    assert "e_core_exp" in finalized
    assert len(hm.pending_approvals) == 1
    req_id = next(iter(hm.pending_approvals))
    assert req_id in gm.pending_parent_approvals
    assert gm.pending_parent_approvals[req_id]["parent_group_id"] == "L2"

    # 4. Proposal parent-group confirmation (fail-closed)
    prop, _ = gm.initiate_proposal("L1", "Cross-level policy adjustment", duration_minutes=60)
    assert gm.submit_proposal_for_parent_confirmation("missing_prop", "L2")[0] is False
    ok_sub, msg_sub = gm.submit_proposal_for_parent_confirmation(prop.proposal_id, "L2", requester_id="child_n1")
    assert ok_sub is True and msg_sub == "pending_parent_confirmation"

    # Missing proposal, unauthorized confirmer, empty expected_parent_core_ids rejected
    assert gm.record_parent_confirmation("missing_prop", "p_core", True)[0] is False
    assert gm.record_parent_confirmation(prop.proposal_id, "intruder", True, expected_parent_core_ids={"p_core"})[0] is False
    assert gm.record_parent_confirmation(prop.proposal_id, "p_core", True, expected_parent_core_ids=set())[0] is False

    ok_conf, msg_conf = gm.record_parent_confirmation(
        prop.proposal_id, "p_core", True, reason="aligned", expected_parent_core_ids={"p_core"}
    )
    assert ok_conf is True and msg_conf == "approved"

    # 5. Atomic persistence round-trip
    gm_reload = GovernanceManager(node_id="child_n1", storage_path=str(store_path))
    assert req_id in gm_reload.pending_parent_approvals
    assert "e_local" in gm_reload.pending_parent_approvals
    assert gm_reload.proposal_parent_confirmations[prop.proposal_id]["status"] == "approved"
    assert gm_reload.proposal_parent_confirmations[prop.proposal_id]["confirmed_by"] == "p_core"


# ---------------------------------------------------------------------------
# 9. p2p_service.py HIERARCHY_EVENT fail-closed routing & broadcast
# ---------------------------------------------------------------------------

def test_p2p_service_hierarchy_event_fail_closed_routing_and_broadcast(isolated_p2p_m5, monkeypatch):
    env = isolated_p2p_m5
    sup_crypto, sup_id, sup_proto = _make_node_env(env.tmp_path, "p2p_sup")
    noncore_crypto, noncore_id, noncore_proto = _make_node_env(env.tmp_path, "p2p_noncore")
    nopem_crypto, nopem_id, nopem_proto = _make_node_env(env.tmp_path, "p2p_nopem")
    unrel_crypto, unrel_id, unrel_proto = _make_node_env(env.tmp_path, "p2p_unrel")

    root = Group("R", level=2)
    unrel = Group("U", level=2)
    env.nm.groups.update({"R": root, "U": unrel})
    g_a = _build_group_with_members(env.nm, "A", level=1, parent_id="R", count=4, prefix="pa")
    g_b = _build_group_with_members(env.nm, "B", level=1, parent_id="R", count=4, prefix="pb")
    _add_node(env.nm, sup_id, pubkey=sup_crypto.get_public_key_string(), groups=["R"])
    _add_node(env.nm, noncore_id, pubkey=noncore_crypto.get_public_key_string(), groups=["A"])
    _add_node(env.nm, nopem_id, pubkey="not-a-pem-key", groups=["R"])
    _add_node(env.nm, unrel_id, pubkey=unrel_crypto.get_public_key_string(), groups=["U"])
    root.update_core_nodes([sup_id])
    unrel.update_core_nodes([unrel_id])

    gov = GovernanceManager(node_id=env.node_id, storage_path=str(env.tmp_path / "gov_p2p.json"))
    gov.get_core_node_ids = lambda gid: list(env.nm.groups[gid].core_node_ids) if gid in env.nm.groups else []
    hm = HierarchyManager(network_manager=env.nm)
    monkeypatch.setattr(agent_service, "governance_manager", gov, raising=False)
    monkeypatch.setattr(agent_service, "hierarchy_manager", hm, raising=False)

    gossip_spy = AsyncMock()
    monkeypatch.setattr(p2p_service, "_forward_governance_message", gossip_spy)

    async def _run():
        # 1. Missing PEM -> no ingest & no gossip
        ev_nopem = _make_signed_hierarchy_event(
            nopem_crypto, "e_np", "core_approval", "A", "R", nopem_id, {"action": "submit", "elected_core_ids": ["pa_00"]}
        )
        msg_np = nopem_proto.create_message(nopem_id, "A", MessageType.HIERARCHY_EVENT, {"event": ev_nopem.to_dict()})
        assert await p2p_service.handle_p2p_message(msg_np.to_dict()) is True
        await asyncio.sleep(0.02)
        assert hm.pending_approvals == {}
        assert gossip_spy.await_count == 0

        # 2. Invalid signature -> no ingest & no gossip
        ev_bad = _make_signed_hierarchy_event(
            sup_crypto, "e_bs", "core_approval", "A", "R", sup_id, {"action": "submit", "elected_core_ids": ["pa_00"]}
        )
        msg_bs = sup_proto.create_message(sup_id, "A", MessageType.HIERARCHY_EVENT, {"event": ev_bad.to_dict()})
        tampered = msg_bs.to_dict()
        tampered["signature"] = "invalid_sig_value"
        assert await p2p_service.handle_p2p_message(tampered) is True
        await asyncio.sleep(0.02)
        assert hm.pending_approvals == {}
        assert gossip_spy.await_count == 0

        # 3. Non-core sender -> no ingest & no gossip
        ev_nc = _make_signed_hierarchy_event(
            noncore_crypto, "e_nc", "core_approval", "A", "R", noncore_id, {"action": "submit", "elected_core_ids": ["pa_00"]}
        )
        msg_nc = noncore_proto.create_message(noncore_id, "A", MessageType.HIERARCHY_EVENT, {"event": ev_nc.to_dict()})
        assert await p2p_service.handle_p2p_message(msg_nc.to_dict()) is True
        await asyncio.sleep(0.02)
        assert hm.pending_approvals == {}
        assert gossip_spy.await_count == 0

        # 4. Spoofed outer wrapper parent_group_id -> rejected & no gossip
        d_spoof = TransferDirective("d_ws", "pa_00", "A", "B", "R", unrel_id)
        ev_ws = _make_signed_hierarchy_event(
            unrel_crypto,
            "e_ws",
            "cross_group_transfer",
            "A",
            None,
            unrel_id,
            {"directive": d_spoof.to_dict()},
        )
        msg_ws = unrel_proto.create_message(
            unrel_id,
            "A",
            MessageType.HIERARCHY_EVENT,
            {"parent_group_id": "U", "event": ev_ws.to_dict()},
        )
        assert await p2p_service.handle_p2p_message(msg_ws.to_dict()) is True
        await asyncio.sleep(0.02)
        assert "pa_00" in g_a.members
        assert gossip_spy.await_count == 0

        # 5. Valid superior-core packet -> ingested & gossiped
        d_ok = TransferDirective("d_ok_p2p", "pa_00", "A", "B", "R", sup_id, reason="ok")
        ev_ok = _make_signed_hierarchy_event(
            sup_crypto,
            "e_ok_p2p",
            "cross_group_transfer",
            "A",
            "R",
            sup_id,
            {"directive": d_ok.to_dict()},
        )
        msg_ok = sup_proto.create_message(sup_id, "A", MessageType.HIERARCHY_EVENT, {"event": ev_ok.to_dict()})
        assert await p2p_service.handle_p2p_message(msg_ok.to_dict()) is True
        await asyncio.sleep(0.05)
        assert "pa_00" in g_b.members
        assert "pa_00" not in g_a.members
        assert gossip_spy.await_count == 1

        # 6. Replay of same signed envelope -> dropped, no second gossip
        assert await p2p_service.handle_p2p_message(msg_ok.to_dict()) is True
        await asyncio.sleep(0.02)
        assert gossip_spy.await_count == 1

        # 7. hierarchy_manager=None -> clean True, no gossip
        monkeypatch.setattr(agent_service, "hierarchy_manager", None, raising=False)
        ev_no_hm = _make_signed_hierarchy_event(
            sup_crypto, "e_nohm", "core_approval", "A", "R", sup_id, {"action": "submit", "elected_core_ids": ["pa_01"]}
        )
        msg_no_hm = sup_proto.create_message(sup_id, "A", MessageType.HIERARCHY_EVENT, {"event": ev_no_hm.to_dict()})
        assert await p2p_service.handle_p2p_message(msg_no_hm.to_dict()) is True
        await asyncio.sleep(0.02)
        assert gossip_spy.await_count == 1

        # 8. broadcast_hierarchy_event routes signed HIERARCHY_EVENT with gossip_forward=True
        ok_bc = await p2p_service.broadcast_hierarchy_event("A", {"event": ev_ok.to_dict()})
        assert ok_bc is True
        assert env.nm.route_message.await_count == 1
        sent_msg = env.nm.route_message.await_args.args[0]
        assert isinstance(sent_msg, SignedMessage)
        assert sent_msg.message_type == MessageType.HIERARCHY_EVENT
        assert sent_msg.recipient_id == "A"
        assert env.nm.route_message.await_args.kwargs.get("gossip_forward") is True

    asyncio.run(_run())
