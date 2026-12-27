import sys
from pathlib import Path
_backend_dir = str(Path(__file__).resolve().parent.parent)
if _backend_dir not in sys.path or sys.path[0] != _backend_dir:
    sys.path.insert(0, _backend_dir)

import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

UTC = timezone.utc

from app.p2p_community.governance import (
    AIPProposal,
    Election,
    ElectionType,
    GovernanceManager,
    Proposal,
    Vote,
)


@pytest.fixture
def governance_manager(tmp_path):
    return GovernanceManager(node_id="node_author", storage_path=str(tmp_path / "test_gov_tmp.json"))


def test_initiator_recusal_and_self_voting_prevention(governance_manager):
    """Ensure proposal author cannot manually vote, yet counts as 1 implicit approval."""
    proposal, election = governance_manager.initiate_proposal(
        group_id="group_test",
        content="Test Proposal with Initiator Recusal",
        eligible_voters={"node_author", "voter_b", "voter_c", "voter_d"},
    )

    # Initiator remains in excluded_voters to block manual voting
    assert "node_author" in election.excluded_voters
    assert election._has_implicit_proposer_vote is True
    assert election.effective_voters_count == 4
    assert election.network_voters_count == 4
    assert election.total_votes == 1
    assert election.participation_rate == pytest.approx(1 / 4)
    assert election.network_participation_rate == pytest.approx(1 / 4)
    assert election.to_dict()["effective_voters_count"] == 4

    # Proposer tries to vote manually on own proposal -> must be rejected (no double vote)
    ballot = [Vote(voter_id="node_author", approval=True, reason="I love my own proposal")]
    success = governance_manager.receive_ballot(election.election_id, ballot)
    assert success is False
    assert "node_author" not in election.votes
    assert election.total_votes == 1
    assert election.tally()["approvals"] == 1


def test_dual_participation_rate_and_early_pass(governance_manager):
    """
    Verify implicit proposer vote + 80% quorum + early_passed rules:
    - 4-node group requires all 3 remaining members (3/4=75% < 80%).
    - 5-node group reaches 80% quorum and triggers early_passed with 3 other approvals (4/5=80%, rem=1).
    """
    # 4-node group
    _, elec4 = governance_manager.initiate_proposal(
        group_id="group_test",
        content="ToolExecutionPipeline",
        eligible_voters={"node_author", "node_b", "node_c", "node_d"},
    )
    assert governance_manager.receive_ballot(
        elec4.election_id, [Vote(voter_id="node_b", approval=True, reason="Passes audit")]
    ) is True
    assert governance_manager.receive_ballot(
        elec4.election_id, [Vote(voter_id="node_c", approval=True, reason="Passes tests")]
    ) is True

    tally4 = elec4.tally()
    assert tally4["approvals"] == 3  # author implicit + B + C
    assert tally4["rejections"] == 0
    assert tally4["effective_voters_count"] == 4
    assert tally4["network_voters_count"] == 4
    assert tally4["participation_rate"] == pytest.approx(3 / 4)
    assert tally4["network_participation_rate"] == pytest.approx(3 / 4)
    assert tally4["early_passed"] is False
    assert tally4["passed"] is False
    assert elec4.status == "active"

    # 5-node group
    _, elec5 = governance_manager.initiate_proposal(
        group_id="group_test",
        content="Five-node proposal",
        eligible_voters={"node_author", "node_b", "node_c", "node_d", "node_e"},
    )
    for voter in ("node_b", "node_c", "node_d"):
        assert governance_manager.receive_ballot(
            elec5.election_id, [Vote(voter_id=voter, approval=True, reason="Approve")]
        ) is True

    tally5 = elec5.tally()
    assert tally5["approvals"] == 4
    assert tally5["participation_rate"] == pytest.approx(4 / 5)
    assert tally5["early_passed"] is True
    assert tally5["passed"] is True
    assert elec5.status == "early_passed"


def test_proposal_truth_table_full_finish_and_early_reject(governance_manager):
    """Cover 3/4/5-node outcomes, full-vote finished (early_passed=False), and early_rejected."""
    # 3-node group: B approves -> 2/3 (66.7% < 80%), not passed; C approves -> 3/3, finished (not early_passed)
    prop3, elec3 = governance_manager.initiate_proposal(
        group_id="group_test",
        content="Three-node proposal",
        eligible_voters={"node_author", "n2", "n3"},
    )
    assert governance_manager.receive_ballot(
        elec3.election_id, [Vote(voter_id="n2", approval=True, reason="ok")]
    ) is True
    t = elec3.tally()
    assert t["approvals"] == 2
    assert t["passed"] is False
    assert t["early_passed"] is False
    assert elec3.status == "active"

    assert governance_manager.receive_ballot(
        elec3.election_id, [Vote(voter_id="n3", approval=True, reason="ok")]
    ) is True
    t = elec3.tally()
    assert t["approvals"] == 3
    assert t["passed"] is True
    assert t["early_passed"] is False
    assert elec3.status == "finished"

    # Finalize moves "finished" election and marks proposal passed
    finalized = governance_manager.finalize_expired_elections()
    assert elec3.election_id in finalized
    assert prop3.status == "passed"

    # 4-node group early_rejected before quorum (B, C reject -> max possible approvals = 1 + 1 = 2 <= 4*0.5)
    prop_rej, elec_rej = governance_manager.initiate_proposal(
        group_id="group_test",
        content="Four-node rejected",
        eligible_voters={"node_author", "n2", "n3", "n4"},
    )
    assert governance_manager.receive_ballot(
        elec_rej.election_id, [Vote(voter_id="n2", approval=False, reason="no")]
    ) is True
    assert elec_rej.status == "active"
    assert governance_manager.receive_ballot(
        elec_rej.election_id, [Vote(voter_id="n3", approval=False, reason="no")]
    ) is True
    t_rej = elec_rej.tally()
    assert t_rej["early_rejected"] is True
    assert t_rej["early_passed"] is False
    assert t_rej["passed"] is False
    assert elec_rej.status == "early_rejected"

    finalized_rej = governance_manager.finalize_expired_elections()
    assert elec_rej.election_id in finalized_rej
    assert prop_rej.status == "failed"


def test_dynamic_win_ratio_and_quorum_reason(governance_manager):
    """6b: verify tally respects patched win_ratio=0.6 and dynamic quorum_ratio reason text."""
    from app.services.community_config import community_config

    patched_rules = dict(community_config.rules)
    patched_rules["election"] = {
        **community_config.rules.get("election", {}),
        "quorum_ratio": 0.7,
        "win_ratio": 0.6,
    }

    with patch.object(community_config, "rules", patched_rules):
        # 5-node group: 3/5 = 60% is NOT strictly > 0.6 -> cannot pass
        _, elec = governance_manager.initiate_proposal(
            group_id="group_test",
            content="Supermajority test",
            eligible_voters={"node_author", "n2", "n3", "n4", "n5"},
        )
        # B, C approve (3 total with author), D rejects -> 4/5 >= 0.7 quorum, rem=1, max=4 > 3.0
        governance_manager.receive_ballot(elec.election_id, [Vote(voter_id="n2", approval=True, reason="yes")])
        governance_manager.receive_ballot(elec.election_id, [Vote(voter_id="n3", approval=True, reason="yes")])
        governance_manager.receive_ballot(elec.election_id, [Vote(voter_id="n4", approval=False, reason="no")])
        t = elec.tally()
        assert t["early_passed"] is False
        assert t["early_rejected"] is False
        # E rejects -> 3/5 == 0.6, NOT > 0.6 -> early_rejected
        governance_manager.receive_ballot(elec.election_id, [Vote(voter_id="n5", approval=False, reason="no")])
        t2 = elec.tally()
        assert t2["early_rejected"] is True
        assert t2["passed"] is False

        # Expired quorum reason uses dynamic 70%
        _, elec_exp = governance_manager.initiate_proposal(
            group_id="group_test",
            content="Expired quorum test",
            eligible_voters={"node_author", "n2", "n3", "n4", "n5"},
        )
        elec_exp.end_time = datetime.now(UTC) - timedelta(minutes=1)
        t_exp = elec_exp.tally()
        assert t_exp["valid"] is False
        assert t_exp["passed"] is False
        assert "Required: 70%." in t_exp["reason"]


def test_core_node_election_empty_voters_and_group_quorum(governance_manager):
    """6c: CORE_NODE write-in with empty eligible_voters fails; group quorum + win_ratio works; no implicit vote."""
    # Empty eligible_voters -> invalid even with write-in vote
    elec_empty = governance_manager.initiate_election(
        group_id="grp_empty",
        candidates=["cand_a"],
        duration_minutes=60,
    )
    assert elec_empty._has_implicit_proposer_vote is False
    assert governance_manager.receive_ballot(
        elec_empty.election_id,
        [Vote(voter_id="random_voter", candidate_id="write_in", approval=True, reason="x")],
    ) is True
    t_empty = elec_empty.tally()
    assert t_empty["valid"] is False
    assert t_empty["winners"] == []
    assert t_empty["reason"] == "No eligible voters configured."

    # Group-scoped CORE_NODE election (5 members, quorum=0.8 -> 4 votes, win_ratio=0.5 -> >2.5)
    elec_core = governance_manager.initiate_election(
        group_id="grp_core",
        candidates=["cand_a", "cand_b"],
        duration_minutes=60,
        eligible_voters={"v1", "v2", "v3", "v4", "v5"},
    )
    assert elec_core._has_implicit_proposer_vote is False
    for v in ("v1", "v2", "v3"):
        governance_manager.receive_ballot(
            elec_core.election_id,
            [Vote(voter_id=v, candidate_id="cand_a", approval=True, reason="pick")],
        )
    # 3/5 < 80% quorum -> no winner yet
    assert elec_core.tally()["winners"] == []

    # 4th vote reaches 80% quorum; cand_a has 3 > 2.5 -> wins
    governance_manager.receive_ballot(
        elec_core.election_id,
        [Vote(voter_id="v4", candidate_id="cand_b", approval=True, reason="pick")],
    )
    t_core = elec_core.tally()
    assert t_core["valid"] is True
    assert t_core["winners"] == ["cand_a"]


def test_defect1_groups_map_fallback_and_no_global_node_leak(tmp_path, caplog):
    """Defect 1: _get_groups_map falls back to p2p_service, rejects unknown group_id, excludes global nm.nodes."""
    import logging
    from types import SimpleNamespace

    gm = GovernanceManager(node_id="n1", storage_path=str(tmp_path / "gov_d1.json"))
    mock_nm = SimpleNamespace(
        groups={"grp_a": SimpleNamespace(members={"n1", "n2", "n3"})},
        nodes={"n1": object(), "n2": object(), "n3": object(), "outsider": object()},
    )
    mock_p2p = SimpleNamespace(local_node=SimpleNamespace(node_id="n1", network_manager=mock_nm))

    with patch("app.services.p2p_service.p2p_service", mock_p2p):
        assert "grp_a" in gm._get_groups_map()

        with pytest.raises(ValueError, match="empty"):
            gm.initiate_proposal(group_id="", content="Bad empty group")

        with pytest.raises(ValueError, match="not found"):
            gm.initiate_proposal(group_id="grp_missing", content="Bad unknown group")

        _, elec = gm.initiate_proposal(group_id="grp_a", content="Valid group proposal")
        assert elec.eligible_voters == {"n1", "n2", "n3"}
        assert "outsider" not in elec.eligible_voters

        # receive_p2p_event logs warning (does not drop) for unknown group_id and does not leak outsider
        unknown_elec = {
            "election_id": "elec_unknown_grp",
            "group_id": "grp_other",
            "election_type": "proposal_vote",
            "initiator_id": "peer_x",
            "start_time": datetime.now(UTC).isoformat(),
            "end_time": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "eligible_voters": ["peer_x"],
            "status": "active",
            "votes": {},
        }
        with caplog.at_level(logging.WARNING):
            assert gm.receive_p2p_event("election", {"election": unknown_elec}) is True
        assert "elec_unknown_grp" in gm.active_elections
        assert "outsider" not in gm.active_elections["elec_unknown_grp"].eligible_voters
        assert any("grp_other" in rec.message for rec in caplog.records)


def test_default_proposal_duration_is_1440_minutes(governance_manager):
    """Ensure initiate_proposal, agent_service.create_proposal, and ProposalCreateRequest default to 1440m."""
    import inspect
    from app.models.schemas import ProposalCreateRequest
    from app.services.agent_service import AgentService

    assert inspect.signature(GovernanceManager.initiate_proposal).parameters["duration_minutes"].default == 1440
    assert inspect.signature(AgentService.create_proposal).parameters["duration_minutes"].default == 1440
    assert ProposalCreateRequest(group_id="g1", content="hello").duration_minutes == 1440

    _, elec = governance_manager.initiate_proposal(
        group_id="group_test",
        content="Default duration check",
        eligible_voters={"node_author", "n2", "n3"},
    )
    delta_minutes = (elec.end_time - elec.start_time).total_seconds() / 60
    assert delta_minutes == pytest.approx(1440, abs=0.5)


def test_legacy_proposer_already_in_votes_keeps_effective_count(governance_manager):
    """Legacy PROPOSAL_VOTE with proposer in votes & excluded_voters must not shrink denominator."""
    elec = Election(
        election_id="legacy_prop_1",
        group_id="grp_legacy",
        election_type=ElectionType.PROPOSAL_VOTE,
        initiator_id="node_author",
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC) + timedelta(hours=1),
        eligible_voters={"node_author", "n2", "n3", "n4"},
        excluded_voters={"node_author"},
        votes={
            "node_author": [Vote(voter_id="node_author", approval=True, reason="legacy")],
            "n2": [Vote(voter_id="n2", approval=True, reason="ok")],
            "n3": [Vote(voter_id="n3", approval=True, reason="ok")],
        },
    )
    governance_manager.active_elections[elec.election_id] = elec

    assert elec._has_implicit_proposer_vote is False
    assert elec.effective_voters_count == 4
    assert elec.total_votes == 3
    assert elec.participation_rate == pytest.approx(3 / 4)

    # 4th voter not yet voted -> must NOT prematurely finish at 3/3
    assert elec.tally()["participation_rate"] == pytest.approx(3 / 4)
    assert governance_manager.receive_ballot(
        elec.election_id, [Vote(voter_id="n4", approval=True, reason="ok")]
    ) is True
    assert elec.total_votes == 4
    assert elec.participation_rate == pytest.approx(1.0)
    assert elec.status == "finished"


def test_receive_ballot_rejects_global_nm_nodes_outsider(tmp_path):
    """receive_ballot auto-heals group members only and rejects outsiders present in global nm.nodes."""
    from types import SimpleNamespace

    gm = GovernanceManager(node_id="n1", storage_path=str(tmp_path / "gov_rb.json"))
    mock_nm = SimpleNamespace(
        groups={"grp_a": SimpleNamespace(members={"n1", "n2", "n3"})},
        nodes={"n1": object(), "n2": object(), "n3": object(), "outsider": object()},
    )
    mock_p2p = SimpleNamespace(local_node=SimpleNamespace(node_id="n1", network_manager=mock_nm))

    with patch("app.services.p2p_service.p2p_service", mock_p2p):
        _, elec = gm.initiate_proposal(
            group_id="grp_a", content="Group-only ballot test", eligible_voters={"n1", "n2"}
        )
        # Outsider in global nm.nodes must be rejected and not added to eligible_voters
        assert gm.receive_ballot(
            elec.election_id, [Vote(voter_id="outsider", approval=True, reason="intrude")]
        ) is False
        assert "outsider" not in elec.eligible_voters

        # Actual group member missing from initial eligible_voters is still auto-healed
        assert gm.receive_ballot(
            elec.election_id, [Vote(voter_id="n3", approval=True, reason="member vote")]
        ) is True
        assert "n3" in elec.eligible_voters


@pytest.mark.asyncio
async def test_get_election_info_consistent_counts_for_proposal_vote(tmp_path):
    """get_election_info keeps proposer in eligible_voters/count and out of pending_nodes."""
    from app.services.agent_service import AgentService

    svc = AgentService.__new__(AgentService)
    gm = GovernanceManager(node_id="node_author", storage_path=str(tmp_path / "gov_info.json"))
    svc.governance_manager = gm

    _, elec = gm.initiate_proposal(
        group_id="grp_info",
        content="Info consistency test",
        eligible_voters={"node_author", "n2", "n3", "n4"},
    )
    gm.receive_ballot(elec.election_id, [Vote(voter_id="n2", approval=True, reason="ok")])

    info = await svc.get_election_info(elec.election_id)
    assert info["proposer_implicit_approve"] is True
    assert info["voted_count"] == 2
    assert info["effective_voters_count"] == 4
    assert info["eligible_voters_count"] == 4
    assert "node_author" in info["eligible_voters"]
    assert "node_author" not in info["pending_nodes"]
    assert set(info["pending_nodes"]) == {"n3", "n4"}


def test_remote_p2p_election_auto_healing(governance_manager):
    """
    Verify that when a remote peer broadcasts an election missing local node (like Bit Plato),
    ingestion auto-heals and includes local node and network nodes in eligible_voters.
    """
    # Mock remote election that omitted node_author
    remote_election_data = {
        "election_id": "remote_elec_123",
        "group_id": "group_shared",
        "election_type": "proposal_vote",
        "initiator_id": "remote_peer_1",
        "start_time": datetime.now(UTC).isoformat(),
        "end_time": (datetime.now(UTC) + timedelta(minutes=60)).isoformat(),
        "eligible_voters": ["remote_peer_1", "remote_peer_2"],  # Omitted node_author!
        "excluded_voters": [],
        "status": "active",
        "votes": {},
    }

    proposal_data = {
        "proposal_id": "prop_remote_1",
        "initiator_id": "remote_peer_1",
        "group_id": "group_shared",
        "content": "Remote Feature Proposal",
        "timestamp": datetime.now(UTC).isoformat(),
        "scope": "group",
        "status": "discussed",
    }

    # Ingest event
    success = governance_manager.receive_p2p_event(
        "proposal",
        {"proposal": proposal_data, "election": remote_election_data},
    )
    assert success is True

    ingested_election = governance_manager.active_elections.get("remote_elec_123")
    assert ingested_election is not None
    # Local node must be auto-healed into eligible_voters
    assert "node_author" in ingested_election.eligible_voters
    # Remote initiator must be recused in excluded_voters
    assert "remote_peer_1" in ingested_election.excluded_voters


@pytest.mark.asyncio
async def test_agent_service_cast_vote_blocks_recused_author():
    """Verify that agent_service.cast_vote rejects voting if voter is in excluded_voters."""
    from backend.app.services.agent_service import agent_service
    from backend.app.services.p2p_service import p2p_service

    # Setup mock local node
    mock_local = MagicMock()
    mock_local.node_id = "author_xyz"
    p2p_service.local_node = mock_local

    # Ensure governance_manager is initialized
    if not agent_service.governance_manager:
        agent_service.governance_manager = GovernanceManager(
            node_id="author_xyz", storage_path="backend/data/test_gov_tmp_agent.json"
        )

    # Create dummy election where author_xyz is excluded
    mock_election = Election(
        election_id="elec_recusal_test",
        group_id="grp_1",
        election_type=ElectionType.PROPOSAL_VOTE,
        initiator_id="author_xyz",
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC) + timedelta(minutes=60),
        eligible_voters={"author_xyz", "voter_1"},
        excluded_voters={"author_xyz"},
    )
    agent_service.governance_manager.active_elections["elec_recusal_test"] = mock_election

    res = await agent_service.cast_vote("elec_recusal_test", approval=True, reason="Self vote")
    assert res["status"] == "failed"
    assert "Conflict of Interest" in res["reason"]


def test_aip_proposal_normalizes_string_list_fields():
    """Ensure dirty string target_files/research_sources normalize to list[str]."""
    import json

    raw = {
        "aip_id": "AIP-DIRTY-001",
        "initiator_id": "peer_x",
        "title": "Test",
        "description": "Test desc",
        "target_files": "backend/app/services/p2p_service.py, backend/app/services/p2p_dedup_batcher.py , ",
        "research_sources": "",
    }
    aip = AIPProposal.from_dict(raw)
    assert aip.target_files == [
        "backend/app/services/p2p_service.py",
        "backend/app/services/p2p_dedup_batcher.py",
    ]
    assert aip.research_sources == []

    # Post-mutation guard in to_dict
    aip.target_files = "a.py,b.py"  # type: ignore[assignment]
    aip.research_sources = "https://example.com/1, https://example.com/2"  # type: ignore[assignment]
    serialized = aip.to_dict()
    assert serialized["target_files"] == ["a.py", "b.py"]
    assert serialized["research_sources"] == ["https://example.com/1", "https://example.com/2"]

    # Real runtime dataset regression check (when present)
    aips_path = Path(__file__).resolve().parent.parent / "data" / "aips.json"
    if aips_path.exists():
        records = json.loads(aips_path.read_text(encoding="utf-8"))
        for entry in records.values():
            parsed = AIPProposal.from_dict(entry).to_dict()
            assert isinstance(parsed["target_files"], list)
            assert all(isinstance(x, str) for x in parsed["target_files"])
            assert isinstance(parsed["research_sources"], list)
            assert all(isinstance(x, str) for x in parsed["research_sources"])


def test_handle_aip_passed_skips_already_archived(tmp_path):
    """Ensure _handle_aip_passed does not overwrite consensus_archived or re-submit PR."""
    import json
    from unittest.mock import AsyncMock

    gm = GovernanceManager(node_id="node_author", storage_path=str(tmp_path / "gov.json"))
    aip = AIPProposal(
        aip_id="AIP-DONE-001",
        initiator_id="node_author",
        title="Already Archived",
        description="desc",
        status="consensus_archived",
    )
    prop = Proposal(
        proposal_id="prop-done-1",
        initiator_id="node_author",
        group_id="grp_1",
        content=json.dumps({"type": "architecture_evolution", "aip": aip.to_dict()}),
        status="passed",
    )

    mock_evo = MagicMock()
    mock_evo.aips = {aip.aip_id: aip}
    mock_evo.submit_pr = AsyncMock()
    mock_crypto = MagicMock()
    mock_crypto.get_node_id.return_value = "node_author"

    with patch("app.services.evolution_service.evolution_service", mock_evo), patch(
        "app.services.crypto_service.crypto_service", mock_crypto
    ):
        gm._handle_aip_passed(prop)

    assert aip.status == "consensus_archived"
    mock_evo._save_aips.assert_not_called()
    mock_evo.record_approval_success.assert_not_called()
    mock_evo.submit_pr.assert_not_called()


def test_receive_p2p_event_does_not_resurrect_finished_or_expired_elections(tmp_path):
    """Ensure ended/expired remote elections stay out of active_elections."""
    gm = GovernanceManager(node_id="node_local", storage_path=str(tmp_path / "gov.json"))

    past_start = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    past_end = (datetime.now(UTC) - timedelta(days=89)).isoformat()

    # 1. Proposal with finished election
    finished_elec = {
        "election_id": "elec_old_finished",
        "group_id": "grp_1",
        "election_type": "proposal_vote",
        "initiator_id": "peer_a",
        "start_time": past_start,
        "end_time": past_end,
        "eligible_voters": ["peer_a", "node_local"],
        "status": "finished",
        "votes": {},
    }
    prop_data = {
        "proposal_id": "prop_old_1",
        "initiator_id": "peer_a",
        "group_id": "grp_1",
        "content": "Old proposal",
        "timestamp": past_start,
        "scope": "group",
        "status": "passed",
    }
    assert gm.receive_p2p_event("proposal", {"proposal": prop_data, "election": finished_elec}) is True
    assert "elec_old_finished" not in gm.active_elections
    assert "elec_old_finished" in gm.finished_elections

    # 2. Standalone election already in finished_elections must not resurrect even if remote says active
    stale_active = dict(finished_elec, status="active", end_time=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    assert gm.receive_p2p_event("election", {"election": stale_active}) is True
    assert "elec_old_finished" not in gm.active_elections

    # 3. Standalone election with past end_time (even if remote says active)
    expired_standalone = {
        "election_id": "elec_old_expired",
        "group_id": "grp_1",
        "election_type": "proposal_vote",
        "initiator_id": "peer_a",
        "start_time": past_start,
        "end_time": past_end,
        "eligible_voters": ["peer_a", "node_local"],
        "status": "active",
        "votes": {},
    }
    assert gm.receive_p2p_event("election", {"election": expired_standalone}) is True
    assert "elec_old_expired" not in gm.active_elections
    assert "elec_old_expired" in gm.finished_elections

    assert gm.finalize_expired_elections() == []


def test_receive_p2p_event_preserves_local_terminal_aip(tmp_path):
    """Ensure remote AIP proposal sync cannot downgrade local consensus_archived AIP."""
    import json

    gm = GovernanceManager(node_id="node_local", storage_path=str(tmp_path / "gov.json"))
    local_aip = AIPProposal(
        aip_id="AIP-KEEP-001",
        initiator_id="peer_a",
        title="Local Archived",
        description="desc",
        status="consensus_archived",
    )
    remote_aip_dict = local_aip.to_dict()
    remote_aip_dict["status"] = "verified_and_proposed"

    prop_data = {
        "proposal_id": "prop_aip_keep",
        "initiator_id": "peer_a",
        "group_id": "grp_1",
        "content": json.dumps({"type": "architecture_evolution", "aip": remote_aip_dict}),
        "timestamp": datetime.now(UTC).isoformat(),
        "scope": "architecture_evolution",
        "status": "passed",
    }

    mock_evo = MagicMock()
    mock_evo.aips = {local_aip.aip_id: local_aip}

    with patch("app.services.evolution_service.evolution_service", mock_evo):
        assert gm.receive_p2p_event("proposal", {"proposal": prop_data}) is True

    assert mock_evo.aips["AIP-KEEP-001"].status == "consensus_archived"
    mock_evo._save_aips.assert_not_called()


@pytest.mark.asyncio
async def test_audit_p2p_aip_proposal_tool_with_mock_llm(tmp_path):
    """Verify audit_p2p_aip_proposal tool calls evolution_service.audit_aip with llm_client and formats Vote."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.agent.tools import audit_p2p_aip_proposal
    from app.services.agent_service import agent_service
    from app.services.evolution_service import EvolutionService
    from app.services.aip_quality_gate import quality_gate_service

    evo = EvolutionService(data_dir=str(tmp_path))
    aip = AIPProposal(
        aip_id="AIP-AUDIT-TOOL-1",
        initiator_id="peer_a",
        title="Minimal helper",
        description="Scope: adds a small thread-safe helper with unit tests.",
        target_files=["backend/app/services/example.py"],
        proposed_diff=(
            "import threading\n"
            "_lock = threading.Lock()\n"
            "def add_one(x: int) -> int:\n"
            "    with _lock:\n"
            "        return x + 1\n"
            "def test_add_one():\n"
            "    assert add_one(1) == 2\n"
            "test_add_one()\n"
        ),
        research_sources=["https://peps.python.org/pep-0544/"],
        sandbox_results={"success": True},
    )
    evo.aips[aip.aip_id] = aip

    mock_llm = MagicMock()
    mock_llm.ainvoke = AsyncMock(
        side_effect=[
            SimpleNamespace(content='{"approved": true, "reason": "Clean and minimal"}'),
            SimpleNamespace(content='{"approved": false, "reason": "Missing edge test"}'),
        ]
    )
    mock_gate_report = MagicMock(passed=True)
    mock_gate_report.to_dict.return_value = {"passed": True}

    with patch("app.services.evolution_service.evolution_service", evo), patch.object(
        agent_service, "llm", mock_llm
    ), patch.object(
        quality_gate_service, "evaluate_proposal", AsyncMock(return_value=mock_gate_report)
    ):
        res_ok = await audit_p2p_aip_proposal.ainvoke({"aip_id": aip.aip_id})
        res_reject = await audit_p2p_aip_proposal.ainvoke({"aip_id": aip.aip_id})

    assert "Audit complete for AIP-AUDIT-TOOL-1: [APPROVED]" in res_ok
    assert "✅ Audit Approved:" in res_ok
    assert "Audit complete for AIP-AUDIT-TOOL-1: [REJECTED]" in res_reject
    assert "Missing edge test" in res_reject
    assert mock_llm.ainvoke.await_count == 2
