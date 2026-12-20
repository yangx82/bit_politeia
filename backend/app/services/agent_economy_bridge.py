"""Financial and governance-payout collaborator for AgentService."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

UTC = timezone.utc

logger = logging.getLogger(__name__)


def _get_p2p_service() -> Any:
    """Resolve p2p_service via agent_service if loaded so test patches on app.services.agent_service.p2p_service take effect."""
    import sys

    agent_mod = sys.modules.get("app.services.agent_service")
    if agent_mod is not None and hasattr(agent_mod, "p2p_service"):
        return agent_mod.p2p_service
    from .p2p_service import p2p_service

    return p2p_service


class AgentEconomyBridge:
    """Bridges AgentService ledger operations, governance payouts, and transaction events."""

    def __init__(self, agent: Any):
        self.agent = agent
        self._ledger_lock = asyncio.Lock()

    async def transfer_funds(
        self,
        payee_id: str,
        amount: float,
        details: str,
        category: str = "TRANSFER",
        context_id: str | None = None,
        payer_id: str | None = None,
    ) -> str:
        """Validate and execute a ledger transfer, updating election payout status when linked."""
        agent = self.agent
        if not agent.ledger:
            return "Ledger not initialized"

        p2p_service = _get_p2p_service()

        # === PAYEE VALIDATION ===
        if not payee_id or not isinstance(payee_id, str):
            logger.warning(f"Transfer rejected: invalid payee_id '{payee_id}'")
            return "Transfer failed: invalid payee_id. Must be a non-empty string."

        payee_stripped = payee_id.strip()
        if not payee_stripped:
            logger.warning("Transfer rejected: empty payee_id after stripping whitespace")
            return "Transfer failed: payee_id cannot be empty."

        if payee_stripped.lower() == "system":
            logger.warning("Transfer rejected: cannot transfer to 'system' account")
            return "Transfer failed: cannot transfer to 'system' account."

        # Validate payee exists in network (for P2P transfers, not system payouts)
        if payer_id != "system" and p2p_service._initialized and p2p_service.network_manager:
            if payee_stripped not in p2p_service.network_manager.nodes:
                logger.warning(
                    f"Transfer rejected: payee '{payee_stripped[:8]}' not found in network topology"
                )
                return f"Transfer failed: payee '{payee_stripped[:8]}' not found in network topology."

        # === REWARD AMOUNT VALIDATION ===
        if amount <= 0:
            logger.warning(f"Transfer rejected: invalid amount {amount} (must be positive)")
            return f"Transfer failed: invalid amount {amount}. Amount must be positive."

        if amount > 10000:
            logger.warning(f"Transfer rejected: amount {amount} exceeds maximum limit 10000")
            return f"Transfer failed: amount {amount} exceeds maximum limit 10000."

        if not payer_id:
            payer_id = agent.governance_manager.node_id if agent.governance_manager else "unknown"

        # === CONCURRENT LEDGER ACCESS PROTECTION ===
        lock = getattr(agent, "_ledger_lock", None) or self._ledger_lock
        async with lock:
            # === RETRY TRACKING FOR GOVERNANCE PAYOUTS ===
            if agent.governance_manager and context_id:
                election = agent.governance_manager.finished_elections.get(context_id)
                if election:
                    if election.payout_attempts >= election.max_payout_attempts:
                        election.payout_status = "failed"
                        election.payout_error = (
                            f"Max retry attempts ({election.max_payout_attempts}) exceeded"
                        )
                        agent.governance_manager.save_state()
                        logger.error(
                            f"Payout for election {context_id[:8]} failed: max retries exceeded"
                        )
                        return (
                            f"Transfer failed: maximum retry attempts "
                            f"({election.max_payout_attempts}) exceeded for this payout."
                        )

                    election.payout_attempts += 1
                    election.payout_last_attempt = datetime.now(UTC)
                    logger.info(
                        f"Payout attempt {election.payout_attempts}/{election.max_payout_attempts} "
                        f"for election {context_id[:8]}"
                    )

            tx = agent.ledger.create_transaction(
                payer_id,
                payee_stripped,
                amount,
                details,
                category=category,
                context_id=context_id,
            )

            if tx:
                if agent.governance_manager and context_id:
                    if context_id in agent.governance_manager.finished_elections:
                        election = agent.governance_manager.finished_elections[context_id]
                        election.payout_status = "paid"
                        election.payout_error = None
                        agent.governance_manager.save_state()
                        logger.info(f"Financial: Marked election {context_id} payout as paid.")
                return f"Transfer successful. TX ID: {tx.transaction_id}"
            else:
                if agent.governance_manager and context_id:
                    if context_id in agent.governance_manager.finished_elections:
                        election = agent.governance_manager.finished_elections[context_id]
                        election.payout_status = "failed"
                        election.payout_error = (
                            "Transfer failed. Insufficient funds or invalid amount."
                        )
                        agent.governance_manager.save_state()
                return "Transfer failed. Insufficient funds or invalid amount."

    async def execute_governance_payout(self, election_id: str, requester_id: str) -> str:
        """Execute a governance payout. ONLY core nodes can trigger this.

        Args:
            election_id: The election ID to process payout for.
            requester_id: The node ID requesting the payout (must be core node).

        Returns:
            Status message.
        """
        agent = self.agent
        if not agent.governance_manager:
            return "Error: Governance Manager not initialized"

        from ..p2p_community.governance import ElectionType
        p2p_service = _get_p2p_service()

        if not p2p_service.local_node:
            return "Error: P2P node not initialized"

        # === CORE NODE PERMISSION CHECK ===
        is_core_node = False
        election = agent.governance_manager.finished_elections.get(election_id)
        if not election:
            return f"Error: Election {election_id} not found in finished elections."

        target_group_id = election.group_id

        if target_group_id in p2p_service.local_node.network_manager.groups:
            group = p2p_service.local_node.network_manager.groups[target_group_id]
            if requester_id in group.core_node_ids:
                is_core_node = True

        if not is_core_node:
            logger.warning(
                f"Payout request denied: {requester_id[:8]} is not a core node of group {target_group_id[:8]}"
            )
            return f"Error: Only core nodes can execute governance payouts. Node {requester_id[:8]} is not authorized."

        # === VALIDATE ELECTION PAYOUT STATUS ===
        if election.payout_status == "paid":
            return f"Payout already completed for election {election_id[:8]}."

        if (
            election.payout_status == "failed"
            and election.payout_attempts >= election.max_payout_attempts
        ):
            return f"Payout failed after {election.max_payout_attempts} attempts. Manual intervention required."

        if election.payout_status not in ["pending", "failed"]:
            return f"Election {election_id[:8]} payout status is '{election.payout_status}', not eligible for payout."

        # === VALIDATE REWARD AMOUNT ===
        payout_amount = election.payout_amount
        if payout_amount <= 0:
            election.payout_status = "no_reward"
            agent.governance_manager.save_state()
            return f"No reward to distribute for election {election_id[:8]} (amount: {payout_amount})."

        # === EXECUTE PAYOUT ===
        election.tally()
        recipient_id = election.initiator_id
        category = (
            "REWARD"
            if election.election_type == ElectionType.RESEARCH_EVALUATION
            else "GOVERNANCE"
        )
        details = f"Governance payout for {election.election_type.value} (election {election_id[:8]})"

        logger.info(
            f"Core node {requester_id[:8]} executing payout for election {election_id[:8]}: "
            f"{payout_amount} stater to {recipient_id[:8]}"
        )

        transfer_fn = getattr(agent, "transfer_funds", self.transfer_funds)
        return await transfer_fn(
            payee_id=recipient_id,
            amount=payout_amount,
            details=details,
            category=category,
            context_id=election_id,
            payer_id="system",
        )

    async def on_transaction_completed(self, event_type: str, transaction_data: dict) -> None:
        """Handle transaction completion events by broadcasting to the message bus."""
        from ..bus.events import OutboundMessage

        try:
            await self.agent.message_bus.publish_outbound(
                OutboundMessage(
                    channel="gateway",
                    session_id="transactions",
                    content=(
                        f"Transaction {transaction_data.get('transaction_id', '')[:8]} completed: "
                        f"{transaction_data.get('amount', 0)} stater from "
                        f"{transaction_data.get('payer_id', '')[:8]} to "
                        f"{transaction_data.get('payee_id', '')[:8]}"
                    ),
                    type="transaction",
                    metadata=transaction_data,
                )
            )
            logger.info(
                f"Transaction event broadcast: {event_type} - {transaction_data.get('transaction_id', '')[:8]}"
            )
        except Exception as e:
            logger.warning(f"Failed to broadcast transaction event: {e}")

    async def get_balance(self) -> float:
        """Retrieve current balance for the local node UUID or fallback governance node ID."""
        p2p_service = _get_p2p_service()

        agent = self.agent
        if agent.ledger and p2p_service.local_node:
            node_id = p2p_service.local_node.node_id
            balance = agent.ledger.get_balance(node_id)
            logger.info(f"Retrieving Balance for UUID {node_id[:8]}: {balance}")
            return balance

        if agent.ledger and agent.governance_manager:
            node_id = agent.governance_manager.node_id
            balance = agent.ledger.get_balance(node_id)
            logger.info(f"Retrieving Balance for PubKey {node_id[:8]}: {balance} (Fallback)")
            return balance

        return 0.0
