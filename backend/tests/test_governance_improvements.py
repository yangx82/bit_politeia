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
    """Ensure proposal author is recused from voting on their own proposal."""
    proposal, election = governance_manager.initiate_proposal(
        group_id="group_test",
        content="Test Proposal with Initiator Recusal",
        eligible_voters={"node_author", "voter_b", "voter_c", "voter_d"},
    )

    # Initiator must be in excluded_voters
    assert "node_author" in election.excluded_voters
    assert election.effective_voters_count == 3
    assert election.network_voters_count == 4

    # Proposer tries to vote on own proposal -> must be rejected
    ballot = [Vote(voter_id="node_author", approval=True, reason="I love my own proposal")]
    success = governance_manager.receive_ballot(election.election_id, ballot)
    assert success is False
    assert "node_author" not in election.votes


def test_dual_participation_rate_and_early_pass(governance_manager):
    """
    Verify exact mathematical calculation for AIP-5FAA-A9EB73 scenario:
    4 network nodes, 1 author recused -> 3 effective voters.
    2 approvals -> effective turnout 2/3 (66.7%), network turnout 2/4 (50%).
    Triggers early pass (2 > 1.5).
    """
    proposal, election = governance_manager.initiate_proposal(
        group_id="group_test",
        content="ToolExecutionPipeline",
        eligible_voters={"node_author", "node_b", "node_c", "node_d"},
    )

    # Voter B votes Approve
    vote_b = [Vote(voter_id="node_b", approval=True, reason="Passes audit")]
    assert governance_manager.receive_ballot(election.election_id, vote_b) is True

    # Voter C votes Approve
    vote_c = [Vote(voter_id="node_c", approval=True, reason="Passes tests")]
    assert governance_manager.receive_ballot(election.election_id, vote_c) is True

    tally = election.tally()
    # 2 Approvals out of 3 effective voters
    assert round(tally["participation_rate"], 4) == round(2 / 3, 4)
    assert round(tally["network_participation_rate"], 4) == round(2 / 4, 4)
    assert tally["effective_voters_count"] == 3
    assert tally["network_voters_count"] == 4
    assert tally["approvals"] == 2
    assert tally["rejections"] == 0
    # 2 > 3/2 (1.5) triggers early pass
    assert tally["early_passed"] is True
    assert tally["passed"] is True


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
