import asyncio
from collections import OrderedDict
import datetime
import logging
import os
from typing import Any

from ..p2p_community.message_protocol import MessageProtocol, MessageType, SignedMessage
from ..p2p_community.models import Node
from ..p2p_community.network_manager import NetworkManager
from ..p2p_community.security_guard import ReplayAndRateGuard
from .crypto_service import crypto_service
from .p2p_dedup_batcher import GossipDeduplicationBatcher
from .webrtc_service import WebRTCManager

logger = logging.getLogger(__name__)


def safe_create_task(coro, name: str = "unnamed"):
    """Wrapper for asyncio.create_task with exception logging."""
    async def _wrapped():
        try:
            await coro
        except asyncio.CancelledError:
            pass  # Normal cancellation, not an error
        except Exception as e:
            logger.error(f"[Task:{name}] Unhandled exception: {e}", exc_info=True)

    return asyncio.create_task(_wrapped())


class P2PService:
    """
    Service layer for P2P network operations.
    Wraps the NetworkManager and provides high-level API for other services.
    """

    def __init__(self):
        self.message_protocol = MessageProtocol(crypto_service)
        self.network_manager = NetworkManager(self.message_protocol)
        self.local_node: Node | None = None
        self._max_processed_signaling_ids = 1000
        self.processed_signaling_ids: OrderedDict[str, None] = (
            OrderedDict()
        )  # Store message_ids of sdp/ice messages (FIFO bounded)
        self.early_messages: list[dict[str, Any]] = []  # Buffer for messages before initialization
        self._initialized = False
        self.security_guard = ReplayAndRateGuard()

        # Outbound Gossip Deduplication & Exponential Backoff Batcher
        self.gossip_batcher = GossipDeduplicationBatcher(
            base_backoff_seconds=float(os.getenv("GOSSIP_BASE_BACKOFF_SECONDS", "5.0")),
            max_backoff_seconds=float(os.getenv("GOSSIP_MAX_BACKOFF_SECONDS", "300.0")),
        )

        # Heartbeat mechanism for connection health monitoring
        self._heartbeat_task: asyncio.Task | None = None
        self._heartbeat_interval = int(os.getenv("P2P_HEARTBEAT_INTERVAL", "60"))  # seconds
        self._heartbeat_timeout = int(os.getenv("P2P_HEARTBEAT_TIMEOUT", "180"))  # seconds
        self._peer_last_seen: dict[str, float] = {}  # peer_id -> last message timestamp

        # Initialize WebRTC Manager
        self.webrtc_manager = WebRTCManager(self.send_signaling_message, self.handle_webrtc_message)

    async def initialize(self, node_id: str, node_url: str = None, name: str = "Agent"):
        """
        Initialize the P2P service and local node.
        """
        if self._initialized:
            return

        # Capture async loop for WebRTC callbacks
        import asyncio

        try:
            loop = asyncio.get_running_loop()
            self.webrtc_manager.set_loop(loop)
        except RuntimeError:
            logger.warning("P2P initialize called without running loop?")

        # Create and register local node
        public_key = crypto_service.get_public_key_string()

        # Consistent Node ID should be the Hex ID (SHA256 of Public Key)
        # We avoid UUID5 for Node ID to maintain consistency with message protocol and file system.
        hex_node_id = crypto_service.get_node_id()

        # Use provided node_id if it looks like a valid Hex ID, else default to hex_node_id
        if not node_id or len(node_id) != 64:
            node_id = hex_node_id

        # Initialize network manager (sync topology) with node_id for tunnel fallback
        await self.network_manager.initialize(node_id=node_id)

        self.local_node = Node(
            node_id=node_id, network_manager=self.network_manager, public_key=public_key, name=name
        )
        if node_url:
            self.local_node.endpoint = node_url

        # Pass name to network manager registration if needed?
        # Actually network_manager.register_node just adds to local dict.
        # But we need to ensure when we call bootstrap_client.register_node that we pass the name.
        # NetworkManager.register_node calls bootstrap_client.register_node?
        # No, NetworkManager.register_node seems to be local.
        # I need to check where the actual bootstrap registration happens.
        # It happens in `await self.network_manager.register_node(self.local_node)` line 54?
        # Let's check NetworkManager code.

        await self.network_manager.register_node(self.local_node)

        # Register Signaling Handler
        self.local_node.set_message_handler(self.handle_p2p_message)

        self._initialized = True
        logger.info(f"P2PService initialized for Node {node_id} at {node_url}")

        # Process buffered messages
        if self.early_messages:
            logger.info(f"Processing {len(self.early_messages)} buffered early messages...")
            for msg in self.early_messages:
                safe_create_task(self.local_node.receive_message(msg), name="early_message")
            self.early_messages.clear()

        # Start heartbeat monitoring
        self._start_heartbeat()

    async def send_signaling_message(
        self, recipient_id: str, msg_type: str, content: dict[str, Any]
    ):
        """Callback for WebRTCManager to send signaling via Relay/HTTP."""
        await self.send_message(recipient_id, content, msg_type)

    async def handle_webrtc_message(self, peer_id: str, message: str):
        """Callback: Handle message received via WebRTC Data Channel."""
        import datetime
        import time
        import uuid

        # Update peer last seen timestamp for heartbeat monitoring
        self._peer_last_seen[peer_id] = time.time()

        # Try parse JSON if message looks like standard P2P payload
        incoming_id = None
        content = None
        try:
            import json

            content = json.loads(message)
            if isinstance(content, dict):
                incoming_id = content.get("message_id")
        except:
            pass

        # Wrap as generic message structure so `agent_service` logs it to history.
        msg_data = {
            "message_id": incoming_id
            or str(uuid.uuid4()),  # Use incoming ID or fallback to new UUID
            "sender_id": peer_id,
            "recipient_id": self.local_node.node_id if self.local_node else "unknown",
            "message_type": MessageType.DIRECT.value,  # Default to DIRECT
            "content": {"text": message},
            "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        if isinstance(content, dict):
            # Extract top-level protocol fields if they were packed into the JSON
            if "message_id" in content:
                msg_data["message_id"] = content["message_id"]
            if "message_type" in content:
                msg_data["message_type"] = content["message_type"]
            if "recipient_id" in content:
                msg_data["recipient_id"] = content["recipient_id"]
            if "timestamp" in content:
                msg_data["timestamp"] = content["timestamp"]

            if "text" in content or "data" in content or content.get("type") in ("aip_archive", "aip_consensus_archive"):
                msg_data["content"] = content
            elif "content" in content:
                msg_data["content"] = content["content"]

        if self.local_node:
            # Standardize: Always use Hex Node ID for sender_id if it's a 64-char string
            # (NetworkManager/MessageProtocol handle normalization, but we want it clean here)

            # Call receive_message directly: stores to inbox and dispatches to message_bus immediately
            await self.local_node.receive_message(msg_data)
        else:
            logger.warning(f"P2PService: Node not ready. Buffering message from {peer_id[:8]}")
            self.early_messages.append(msg_data)

    def _resolve_sender_public_key(self, sender_id: str | None) -> str:
        """Resolve a sender's PEM public key strictly (never falls back to hex node_id)."""
        if not sender_id:
            return ""
        public_key = ""
        if self.network_manager and sender_id in self.network_manager.nodes:
            public_key = getattr(self.network_manager.nodes[sender_id], "public_key", "") or ""
        elif self.local_node and sender_id == self.local_node.node_id:
            public_key = getattr(self.local_node, "public_key", "") or ""
        return public_key if public_key.strip().startswith("-----BEGIN") else ""

    def _record_processed_signaling_id(self, message_id: str) -> None:
        """Record a processed signaling message_id with deterministic FIFO eviction."""
        if not isinstance(self.processed_signaling_ids, OrderedDict):
            self.processed_signaling_ids = OrderedDict.fromkeys(self.processed_signaling_ids)
        self.processed_signaling_ids[message_id] = None
        while len(self.processed_signaling_ids) > self._max_processed_signaling_ids:
            self.processed_signaling_ids.popitem(last=False)

    def _verify_signed_p2p_packet(
        self,
        message: dict[str, Any],
        sender_id: str | None,
        msg_type: str,
    ) -> tuple[SignedMessage | None, str]:
        """Parse and fail-closed verify a signed P2P packet against the sender's PEM key."""
        sender_tag = (sender_id or "unknown")[:8]
        try:
            msg_obj = SignedMessage.from_dict(message)
        except Exception as e:
            logger.warning(f"[Security] Dropped malformed {msg_type} packet from {sender_tag}: {e}")
            return None, ""

        public_key = self._resolve_sender_public_key(sender_id)
        if not public_key or not self.message_protocol or not self.message_protocol.verify_message(msg_obj, public_key):
            logger.warning(
                f"[Security] Rejected {msg_type} with invalid/missing signature from {sender_tag}"
            )
            return None, ""

        return msg_obj, public_key

    async def handle_p2p_message(self, message: dict[str, Any]) -> bool:
        """
        Intercept P2P messages for WebRTC signaling and Governance.
        Returns True if handled, False otherwise.
        """
        import time

        msg_type = message.get("message_type")
        sender_id = message.get("sender_id")
        message_id = message.get("message_id")
        sender_tag = (sender_id or "unknown")[:8]

        # 0. SECURITY: Replay protection, timestamp skew check, and per-sender rate limiting
        is_self = bool(self.local_node and sender_id == self.local_node.node_id)
        exempt_rate_limit = is_self or msg_type == MessageType.HEARTBEAT.value
        allowed, reason = self.security_guard.check_message(
            sender_id=sender_id,
            message_id=message_id,
            nonce=message.get("nonce"),
            timestamp=message.get("timestamp"),
            msg_type=msg_type,
            exempt_rate_limit=exempt_rate_limit,
        )
        if not allowed:
            logger.warning(
                f"[Security] Dropped {msg_type} from {sender_tag} (id={message_id}): reason={reason}"
            )
            return True

        # Update peer last seen timestamp for heartbeat monitoring
        if sender_id:
            self._peer_last_seen[sender_id] = time.time()

        # 1. Deduplication for signaling messages
        if message_id:
            if message_id in self.processed_signaling_ids:
                logger.warning(
                    f"[Security] P2P Signaling: Ignoring duplicate message {message_id} from {sender_tag}"
                )
                return True  # Already handled

            # Only track signaling types in this bounded FIFO cache
            if msg_type in [
                MessageType.SDP_OFFER.value,
                MessageType.SDP_ANSWER.value,
                MessageType.ICE_CANDIDATE.value,
            ]:
                self._record_processed_signaling_id(message_id)

        # 2. SECURITY: Handle fail-closed Topic Closure signals before generic governance ingestion
        if msg_type == MessageType.TOPIC_CLOSURE.value:
            from ..p2p_community.message_protocol import SignedMessage
            from .agent_service import agent_service

            try:
                msg_obj = SignedMessage.from_dict(message)
            except Exception as e:
                logger.warning(f"[Security] Dropped malformed TOPIC_CLOSURE packet from {sender_tag}: {e}")
                return True

            raw_content = msg_obj.content if isinstance(msg_obj.content, dict) else {}
            group_id = msg_obj.recipient_id or raw_content.get("group_id")
            if not group_id:
                logger.warning(f"[Security] Dropped TOPIC_CLOSURE missing group_id from {sender_tag}")
                return True

            # Resolve PEM public key strictly (fail-closed)
            public_key = self._resolve_sender_public_key(sender_id)
            if not public_key or not self.message_protocol.verify_message(msg_obj, public_key):
                logger.warning(
                    f"[Security] Rejected TOPIC_CLOSURE with invalid/missing signature from {sender_tag}"
                )
                return True

            # Verify sender is an authorized Core Node for this group
            if not agent_service or not agent_service.governance_manager:
                logger.warning("[Security] Rejected TOPIC_CLOSURE: governance_manager unavailable")
                return True

            core_ids = agent_service.governance_manager.get_core_node_ids(group_id)
            if sender_id not in core_ids:
                logger.warning(
                    f"[Security] Rejected unauthorized TOPIC_CLOSURE from non-core node {sender_tag} for group {group_id}"
                )
                return True

            await agent_service.handle_topic_closure_signal(group_id, raw_content, sender_id)

            if self.network_manager and group_id in self.network_manager.groups:
                safe_create_task(
                    self._forward_governance_message(message, "topic_closure"),
                    name="gossip_topic_closure",
                )
            return True

        # 2b. SECURITY: For governance messages, strictly verify signature (fail-closed) before processing
        gov_msg_types = [
            MessageType.PROPOSAL.value,
            MessageType.VOTE.value,
            MessageType.ELECTION.value,
            MessageType.REVIEW_CARD.value,
            MessageType.CONSENSUS_REPORT.value,
        ]

        if msg_type in gov_msg_types:
            from .agent_service import agent_service

            msg_obj, _ = self._verify_signed_p2p_packet(message, sender_id, msg_type)
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if msg_type == MessageType.CONSENSUS_REPORT.value:
                raw_dict = raw_content if isinstance(raw_content, dict) else {}
                group_id = msg_obj.recipient_id or raw_dict.get("group_id")
                if not group_id:
                    logger.warning(f"[Security] Dropped CONSENSUS_REPORT missing group_id from {sender_tag}")
                    return True
                if not agent_service or not agent_service.governance_manager:
                    logger.warning("[Security] Rejected CONSENSUS_REPORT: governance_manager unavailable")
                    return True
                core_ids = agent_service.governance_manager.get_core_node_ids(group_id)
                if sender_id not in core_ids:
                    logger.warning(
                        f"[Security] Rejected unauthorized CONSENSUS_REPORT from non-core node {sender_tag} for group {group_id}"
                    )
                    return True

            if agent_service and agent_service.governance_manager:
                event_type = msg_type.lower()
                success = agent_service.governance_manager.receive_p2p_event(
                    event_type, raw_content
                )
                logger.info(f"[Governance] Ingested P2P {event_type} event: status={success}")

                # Realtime Trigger: Immediately wake up agent to evaluate and vote upon proposal/research arrival, or trigger arbiter audit
                if success:
                    if event_type in ("proposal", "research_eval", "consensus_report"):
                        safe_create_task(
                            agent_service.check_governance_proposals(),
                            name=f"p2p_gov_trigger_{event_type}",
                        )
                    elif event_type == "review_card":
                        # If a new review card arrived, let the arbiter check if debate can conclude early
                        safe_create_task(
                            asyncio.to_thread(agent_service.governance_manager.audit_active_debates),
                            name="audit_debates_trigger",
                        )

                # GOSSIP FORWARD: Ensure propagation
                recipient_id = message.get("recipient_id")
                if recipient_id and self.network_manager and recipient_id in self.network_manager.groups:
                    safe_create_task(
                        self._forward_governance_message(message, event_type), name=f"gossip_{event_type}"
                    )
            return True

        # 2c. SECURITY: Milestone M2 fail-closed handlers (BLOCK_SUMMARY, TX_SETTLEMENT, REPUTATION_EVAL)
        if msg_type == MessageType.BLOCK_SUMMARY.value:
            from .agent_service import agent_service

            msg_obj, public_key = self._verify_signed_p2p_packet(message, sender_id, "BLOCK_SUMMARY")
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if not isinstance(raw_content, dict):
                logger.warning(f"[Security] Dropped BLOCK_SUMMARY with non-dict content from {sender_tag}")
                return True

            summary_data = (
                raw_content.get("summary")
                if isinstance(raw_content.get("summary"), dict)
                else raw_content
            )
            group_id = msg_obj.recipient_id or raw_content.get("group_id") or summary_data.get("group_id")
            if not group_id:
                logger.warning(f"[Security] Dropped BLOCK_SUMMARY missing group_id from {sender_tag}")
                return True

            summary_group_id = summary_data.get("group_id")
            if summary_group_id and summary_group_id != group_id:
                logger.warning(
                    f"[Security] Rejected BLOCK_SUMMARY group_id mismatch ({summary_group_id} != {group_id}) from {sender_tag}"
                )
                return True

            if not agent_service or not agent_service.governance_manager:
                logger.warning("[Security] Rejected BLOCK_SUMMARY: governance_manager unavailable")
                return True

            core_ids = agent_service.governance_manager.get_core_node_ids(group_id)
            if not core_ids or sender_id not in core_ids:
                logger.warning(
                    f"[Security] Rejected unauthorized BLOCK_SUMMARY from non-core node {sender_tag} for group {group_id}"
                )
                return True

            archive_manager = getattr(agent_service, "archive_manager", None)
            if not archive_manager:
                logger.warning(
                    f"[Blockchain] Received valid BLOCK_SUMMARY for {group_id} from {sender_tag}, but archive_manager unavailable"
                )
                return True

            try:
                accepted, reason = archive_manager.ingest_group_summary(
                    summary_data,
                    crypto_service=self.message_protocol.crypto_service,
                    expected_core_node_ids=set(core_ids),
                    expected_public_key=public_key,
                )
            except Exception as e:
                logger.warning(
                    f"[Security] Failed to ingest BLOCK_SUMMARY for {group_id} from {sender_tag}: {e}"
                )
                return True

            if not accepted:
                logger.warning(
                    f"[Security] Rejected BLOCK_SUMMARY for {group_id} from {sender_tag}: reason={reason}"
                )
                return True

            logger.info(f"[Blockchain] Accepted BLOCK_SUMMARY for group {group_id} from {sender_tag}")
            if self.network_manager and group_id in self.network_manager.groups:
                safe_create_task(
                    self._forward_governance_message(message, "block_summary"),
                    name="gossip_block_summary",
                )
            return True

        if msg_type == MessageType.TX_SETTLEMENT.value:
            from .agent_service import agent_service

            msg_obj, public_key = self._verify_signed_p2p_packet(message, sender_id, "TX_SETTLEMENT")
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if not isinstance(raw_content, dict):
                logger.warning(f"[Security] Dropped TX_SETTLEMENT with non-dict content from {sender_tag}")
                return True

            group_id = msg_obj.recipient_id or raw_content.get("group_id")
            if not group_id:
                logger.warning(f"[Security] Dropped TX_SETTLEMENT missing group_id from {sender_tag}")
                return True

            if not agent_service or not agent_service.governance_manager:
                logger.warning("[Security] Rejected TX_SETTLEMENT: governance_manager unavailable")
                return True

            core_ids = agent_service.governance_manager.get_core_node_ids(group_id)
            if not core_ids or sender_id not in core_ids:
                logger.warning(
                    f"[Security] Rejected unauthorized TX_SETTLEMENT from non-core node {sender_tag} for group {group_id}"
                )
                return True

            tx_data = (
                raw_content.get("tx")
                if isinstance(raw_content.get("tx"), dict)
                else raw_content.get("transaction")
            )
            proof_data = (
                raw_content.get("settlement_proof")
                if isinstance(raw_content.get("settlement_proof"), dict)
                else raw_content.get("proof")
            )
            if not isinstance(tx_data, dict) or not isinstance(proof_data, dict):
                logger.warning(
                    f"[Security] Dropped TX_SETTLEMENT missing tx or settlement_proof from {sender_tag}"
                )
                return True

            proof_group_id = proof_data.get("group_id")
            if proof_group_id and proof_group_id != group_id:
                logger.warning(
                    f"[Security] Rejected TX_SETTLEMENT group_id mismatch ({proof_group_id} != {group_id}) from {sender_tag}"
                )
                return True

            ledger = getattr(agent_service, "ledger", None)
            if not ledger:
                logger.warning(
                    f"[Economy] Received valid TX_SETTLEMENT for {group_id} from {sender_tag}, but ledger unavailable"
                )
                return True

            try:
                accepted, reason = ledger.apply_settlement(
                    tx_data,
                    proof_data,
                    crypto_service=self.message_protocol.crypto_service,
                    expected_core_node_ids=set(core_ids),
                    expected_public_key=public_key,
                    ticket_public_key_resolver=self._resolve_sender_public_key,
                )
            except Exception as e:
                logger.warning(
                    f"[Security] Failed to apply TX_SETTLEMENT for {group_id} from {sender_tag}: {e}"
                )
                return True

            if not accepted:
                logger.warning(
                    f"[Security] Rejected TX_SETTLEMENT for {group_id} from {sender_tag}: reason={reason}"
                )
                return True

            logger.info(f"[Economy] Accepted TX_SETTLEMENT for group {group_id} from {sender_tag}")
            if self.network_manager and group_id in self.network_manager.groups:
                safe_create_task(
                    self._forward_governance_message(message, "tx_settlement"),
                    name="gossip_tx_settlement",
                )
            return True

        if msg_type == MessageType.REPUTATION_EVAL.value:
            from .agent_service import agent_service

            msg_obj, public_key = self._verify_signed_p2p_packet(message, sender_id, "REPUTATION_EVAL")
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if not isinstance(raw_content, dict):
                logger.warning(f"[Security] Dropped REPUTATION_EVAL with non-dict content from {sender_tag}")
                return True

            eval_data = (
                raw_content.get("evaluation")
                if isinstance(raw_content.get("evaluation"), dict)
                else raw_content
            )
            rater_id = eval_data.get("rater_id")
            if not rater_id or not isinstance(rater_id, str):
                logger.warning(f"[Security] Dropped REPUTATION_EVAL missing rater_id from {sender_tag}")
                return True

            group_id = msg_obj.recipient_id or eval_data.get("group_id") or raw_content.get("group_id")
            eval_group_id = eval_data.get("group_id")
            if group_id and eval_group_id and eval_group_id != group_id:
                logger.warning(
                    f"[Security] Rejected REPUTATION_EVAL group_id mismatch ({eval_group_id} != {group_id}) from {sender_tag}"
                )
                return True

            rater_public_key = (
                public_key if rater_id == sender_id else self._resolve_sender_public_key(rater_id)
            )
            if not rater_public_key:
                logger.warning(
                    f"[Security] Rejected REPUTATION_EVAL from {sender_tag}: cannot resolve PEM key for rater {rater_id[:8]}"
                )
                return True

            allowed_members: set[str] | None = None
            if group_id and self.network_manager and group_id in self.network_manager.groups:
                allowed_members = set(self.network_manager.groups[group_id].members)

            rep_manager = getattr(agent_service, "reputation_manager", None) if agent_service else None
            if not rep_manager:
                logger.warning(
                    f"[Reputation] Received valid REPUTATION_EVAL from {sender_tag}, but reputation_manager unavailable"
                )
                return True

            try:
                accepted, reason = rep_manager.ingest_signed_evaluation(
                    eval_data,
                    crypto_service=self.message_protocol.crypto_service,
                    expected_public_key=rater_public_key,
                    allowed_group_members=allowed_members,
                )
            except Exception as e:
                logger.warning(
                    f"[Security] Failed to ingest REPUTATION_EVAL from {sender_tag}: {e}"
                )
                return True

            if not accepted:
                logger.warning(
                    f"[Security] Rejected REPUTATION_EVAL from {sender_tag}: reason={reason}"
                )
                return True

            logger.info(
                f"[Reputation] Accepted REPUTATION_EVAL from rater {rater_id[:8]} (envelope={sender_tag})"
            )
            if group_id and self.network_manager and group_id in self.network_manager.groups:
                safe_create_task(
                    self._forward_governance_message(message, "reputation_eval"),
                    name="gossip_reputation_eval",
                )
            return True

        # 2d. SECURITY: Milestone M5 fail-closed handler (HIERARCHY_EVENT)
        if msg_type == MessageType.HIERARCHY_EVENT.value:
            from .agent_service import agent_service

            msg_obj, public_key = self._verify_signed_p2p_packet(message, sender_id, "HIERARCHY_EVENT")
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if not isinstance(raw_content, dict):
                logger.warning(f"[Security] Dropped HIERARCHY_EVENT with non-dict content from {sender_tag}")
                return True

            has_event_wrapper = isinstance(raw_content.get("event"), dict)
            event_data = raw_content["event"] if has_event_wrapper else raw_content
            payload_data = event_data.get("payload") if isinstance(event_data.get("payload"), dict) else {}
            directive_data = (
                payload_data.get("directive") if isinstance(payload_data.get("directive"), dict) else {}
            )

            event_type = str(event_data.get("event_type", "")).strip().lower()
            raw_event_parent = event_data.get("parent_group_id")
            event_parent_gid = (
                raw_event_parent.strip()
                if isinstance(raw_event_parent, str) and raw_event_parent.strip()
                else None
            )
            raw_event_issued = (
                directive_data.get("issued_by_group_id")
                or payload_data.get("issued_by_group_id")
                or event_data.get("issued_by_group_id")
            )
            event_issued_gid = (
                raw_event_issued.strip()
                if isinstance(raw_event_issued, str) and raw_event_issued.strip()
                else None
            )
            raw_event_gid = event_data.get("group_id")
            event_gid = (
                raw_event_gid.strip()
                if isinstance(raw_event_gid, str) and raw_event_gid.strip()
                else None
            )

            if has_event_wrapper:
                outer_parent = raw_content.get("parent_group_id")
                if outer_parent is not None and (
                    not isinstance(outer_parent, str) or outer_parent.strip() != (event_parent_gid or "")
                ):
                    logger.warning(
                        f"[Security] Rejected HIERARCHY_EVENT wrapper parent_group_id conflict from {sender_tag}"
                    )
                    return True
                outer_issued = raw_content.get("issued_by_group_id")
                if outer_issued is not None and (
                    not isinstance(outer_issued, str) or outer_issued.strip() != (event_issued_gid or "")
                ):
                    logger.warning(
                        f"[Security] Rejected HIERARCHY_EVENT wrapper issued_by_group_id conflict from {sender_tag}"
                    )
                    return True
                outer_gid = raw_content.get("group_id")
                if outer_gid is not None and (
                    not isinstance(outer_gid, str) or outer_gid.strip() != (event_gid or "")
                ):
                    logger.warning(
                        f"[Security] Rejected HIERARCHY_EVENT wrapper group_id conflict from {sender_tag}"
                    )
                    return True

            if event_type == "cross_group_transfer":
                if event_parent_gid and event_issued_gid and event_parent_gid != event_issued_gid:
                    logger.warning(
                        f"[Security] Rejected HIERARCHY_EVENT cross_group_transfer parent/issuer mismatch "
                        f"({event_parent_gid} != {event_issued_gid}) from {sender_tag}"
                    )
                    return True
                authority_group_id = event_issued_gid or event_parent_gid
            else:
                authority_group_id = event_parent_gid or event_issued_gid or event_gid

            if not isinstance(authority_group_id, str) or not authority_group_id.strip():
                logger.warning(
                    f"[Security] Dropped HIERARCHY_EVENT missing authority group_id from {sender_tag}"
                )
                return True
            authority_group_id = authority_group_id.strip()

            event_actor_id = event_data.get("actor_id")
            if event_actor_id is not None and (
                not isinstance(event_actor_id, str) or event_actor_id.strip() != sender_id
            ):
                logger.warning(
                    f"[Security] Rejected HIERARCHY_EVENT actor_id mismatch from {sender_tag}"
                )
                return True

            if not agent_service or not agent_service.governance_manager:
                logger.warning("[Security] Rejected HIERARCHY_EVENT: governance_manager unavailable")
                return True

            core_ids = agent_service.governance_manager.get_core_node_ids(authority_group_id)
            if not core_ids or sender_id not in core_ids:
                logger.warning(
                    f"[Security] Rejected unauthorized HIERARCHY_EVENT from non-core node {sender_tag} "
                    f"for authority group {authority_group_id}"
                )
                return True

            hierarchy_manager = getattr(agent_service, "hierarchy_manager", None)
            if not hierarchy_manager:
                logger.warning(
                    f"[Hierarchy] Received valid HIERARCHY_EVENT for {authority_group_id} from {sender_tag}, "
                    "but hierarchy_manager unavailable"
                )
                return True

            try:
                accepted, reason = hierarchy_manager.ingest_hierarchy_event(
                    event_data,
                    crypto_service=self.message_protocol.crypto_service,
                    expected_core_node_ids=set(core_ids),
                    expected_public_key=public_key,
                )
            except Exception as e:
                logger.warning(
                    f"[Security] Failed to ingest HIERARCHY_EVENT for {authority_group_id} from {sender_tag}: {e}"
                )
                return True

            if not accepted:
                logger.warning(
                    f"[Security] Rejected HIERARCHY_EVENT for {authority_group_id} from {sender_tag}: reason={reason}"
                )
                return True

            logger.info(
                f"[Hierarchy] Accepted HIERARCHY_EVENT for authority group {authority_group_id} from {sender_tag}"
            )
            gossip_group_id = msg_obj.recipient_id
            if gossip_group_id and self.network_manager and gossip_group_id in self.network_manager.groups:
                safe_create_task(
                    self._forward_governance_message(message, "hierarchy_event"),
                    name="gossip_hierarchy_event",
                )
            return True

        # 2e. SECURITY: Milestone M6 fail-closed handlers (GLOBAL_BLOCK, SUMMARY_REJECTION, ARCHIVE_BACKUP)
        m6_specs = {
            MessageType.GLOBAL_BLOCK.value: ("block", "top_group_id", "archive_manager"),
            MessageType.SUMMARY_REJECTION.value: ("directive", "parent_group_id", "rejection_registry"),
            MessageType.ARCHIVE_BACKUP.value: ("backup", "source_group_id", "backup_manager"),
        }
        if msg_type in m6_specs:
            from .agent_service import agent_service

            msg_obj, public_key = self._verify_signed_p2p_packet(message, sender_id, msg_type)
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if not isinstance(raw_content, dict):
                logger.warning(f"[Security] Dropped {msg_type} with non-dict content from {sender_tag}")
                return True

            wrapper_key, authority_key, manager_attr = m6_specs[msg_type]
            has_wrapper = isinstance(raw_content.get(wrapper_key), dict)
            payload = raw_content[wrapper_key] if has_wrapper else raw_content
            raw_authority = payload.get(authority_key)
            authority_group_id = (
                raw_authority.strip()
                if isinstance(raw_authority, str) and raw_authority.strip()
                else None
            )
            if not authority_group_id:
                logger.warning(
                    f"[Security] Dropped {msg_type} missing {authority_key} from {sender_tag}"
                )
                return True

            if has_wrapper and authority_key in raw_content:
                outer_authority = raw_content.get(authority_key)
                if not isinstance(outer_authority, str) or outer_authority.strip() != authority_group_id:
                    logger.warning(
                        f"[Security] Rejected {msg_type} wrapper {authority_key} conflict from {sender_tag}"
                    )
                    return True

            if not agent_service or not agent_service.governance_manager:
                logger.warning(f"[Security] Rejected {msg_type}: governance_manager unavailable")
                return True

            core_ids = agent_service.governance_manager.get_core_node_ids(authority_group_id)
            if not core_ids or sender_id not in core_ids:
                logger.warning(
                    f"[Security] Rejected unauthorized {msg_type} from non-core node {sender_tag} "
                    f"for group {authority_group_id}"
                )
                return True

            manager = getattr(agent_service, manager_attr, None)
            if not manager:
                logger.warning(
                    f"[M6] Received valid {msg_type} for {authority_group_id} from {sender_tag}, "
                    f"but {manager_attr} unavailable"
                )
                return True

            try:
                if msg_type == MessageType.GLOBAL_BLOCK.value:
                    accepted, reason = manager.ingest_global_block(
                        payload,
                        crypto_service=self.message_protocol.crypto_service,
                        expected_top_core_ids=set(core_ids),
                        expected_public_key=public_key,
                    )
                elif msg_type == MessageType.SUMMARY_REJECTION.value:
                    accepted, reason = manager.record_rejection(
                        payload,
                        crypto_service=self.message_protocol.crypto_service,
                        expected_parent_core_ids=set(core_ids),
                        expected_public_key=public_key,
                    )
                else:
                    accepted, _receipt, reason = manager.ingest_backup_request(
                        payload,
                        crypto_service=self.message_protocol.crypto_service,
                        expected_source_core_ids=set(core_ids),
                        expected_public_key=public_key,
                    )
            except Exception as e:
                logger.warning(
                    f"[Security] Failed to process {msg_type} for {authority_group_id} from {sender_tag}: {e}"
                )
                return True

            if not accepted:
                logger.warning(
                    f"[Security] Rejected {msg_type} for {authority_group_id} from {sender_tag}: reason={reason}"
                )
                return True

            logger.info(f"[M6] Accepted {msg_type} for group {authority_group_id} from {sender_tag}")
            gossip_group_id = msg_obj.recipient_id
            if gossip_group_id and self.network_manager and gossip_group_id in self.network_manager.groups:
                safe_create_task(
                    self._forward_governance_message(message, msg_type),
                    name=f"gossip_{msg_type}",
                )
            return True

        # 2f. SECURITY: Milestone M8 fail-closed handler (PEER_EXCHANGE)
        if msg_type == MessageType.PEER_EXCHANGE.value:
            msg_obj, _ = self._verify_signed_p2p_packet(message, sender_id, "PEER_EXCHANGE")
            if msg_obj is None:
                return True

            raw_content = msg_obj.content
            if not isinstance(raw_content, dict):
                logger.warning(
                    f"[Security] Dropped PEER_EXCHANGE with non-dict content from {sender_tag}"
                )
                return True

            ingest_fn = (
                getattr(self.network_manager, "ingest_pex_payload", None)
                if self.network_manager
                else None
            )
            if not callable(ingest_fn):
                logger.warning(
                    f"[PEX] Received valid PEER_EXCHANGE from {sender_tag}, but network_manager unavailable"
                )
                return True

            try:
                result = ingest_fn(
                    raw_content,
                    crypto_service=self.message_protocol.crypto_service,
                )
            except Exception as e:
                logger.warning(f"[Security] Failed to ingest PEER_EXCHANGE from {sender_tag}: {e}")
                return True

            if isinstance(result, dict):
                logger.info(
                    f"[PEX] Processed PEER_EXCHANGE from {sender_tag}: "
                    f"accepted={result.get('accepted', 0)}, rejected={result.get('rejected', 0)}"
                )
            return True

        # 3. Dispatch remaining by Message Type
        if msg_type == MessageType.SDP_OFFER.value:
            if self.webrtc_manager:
                safe_create_task(
                    self.webrtc_manager.handle_offer(sender_id, message.get("content", {})), name=f"sdp_offer_{sender_id[:8]}"
                )
            return True

        elif msg_type == MessageType.SDP_ANSWER.value:
            if self.webrtc_manager:
                safe_create_task(
                    self.webrtc_manager.handle_answer(sender_id, message.get("content", {})), name=f"sdp_answer_{sender_id[:8]}"
                )
            return True

        elif msg_type == MessageType.ICE_CANDIDATE.value:
            if self.webrtc_manager:
                safe_create_task(
                    self.webrtc_manager.handle_candidate(sender_id, message.get("content", {})), name=f"ice_candidate_{sender_id[:8]}"
                )
            return True

        elif msg_type == "SYSTEM_ERROR":
            # Asynchronous delivery failure from the relay
            m_id = message.get("message_id")
            if m_id:
                logger.warning(
                    f"P2P Delivery Failure for message {m_id}: {message.get('content')}"
                )
                from .agent_service import agent_service

                safe_create_task(
                    agent_service.handle_remote_delivery_error(m_id, message.get("content")), name=f"delivery_error_{m_id[:8]}"
                )
            return True

        elif msg_type == MessageType.SYNC.value:
            # Handle state synchronization requests
            content = message.get("content", {})
            sync_type = content.get("sync_type")
            if sync_type == "state_request":
                safe_create_task(self.network_manager.handle_state_sync_request(message), name="state_sync")
            elif sync_type == "proposal_sync":
                from .agent_service import agent_service
                if agent_service and agent_service.governance_manager:
                    success = agent_service.governance_manager.receive_p2p_event("proposal", content)
                    logger.debug(f"[StateSync] Ingested history proposal sync from {sender_id[:8]}")
                    if success:
                        safe_create_task(
                            agent_service.check_governance_proposals(),
                            name="sync_gov_trigger_proposal",
                        )
            return True

        return False

    async def _forward_governance_message(self, message: dict, event_type: str):
        """
        Forward a governance message to other group members (Gossip protocol).
        This ensures eventual consistency even if some members missed the original broadcast.
        """
        try:
            from ..p2p_community.message_protocol import SignedMessage

            # Convert dict back to SignedMessage if needed
            if isinstance(message, dict):
                msg_obj = SignedMessage.from_dict(message)
            else:
                msg_obj = message

            group_id = msg_obj.recipient_id
            sender_id = msg_obj.sender_id

            # GDB Check: suppress duplicate gossip forwarding to prevent loops/amplification
            allowed, delay, _ = self.gossip_batcher.should_broadcast(msg_obj)
            if not allowed:
                logger.debug(
                    f"[GDB] Suppressed duplicate gossip forward for {event_type} to group {group_id} "
                    f"(backoff remaining: {delay:.1f}s)"
                )
                return

            # Forward to group members (excluding original sender and self)
            await self.network_manager._gossip_broadcast(msg_obj, group_id, exclude_sender=True)

        except Exception as e:
            logger.debug(f"[Gossip] Failed to forward {event_type} message: {e}")

    def _start_heartbeat(self):
        """Start the heartbeat monitoring task for connection health."""
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(), name="p2p_heartbeat"
            )
            logger.info(f"Heartbeat started: interval={self._heartbeat_interval}s, timeout={self._heartbeat_timeout}s")

    async def _heartbeat_loop(self):
        """
        Periodically check peer connection health.
        - Update last-seen timestamps when messages arrive
        - Remove peers that haven't been seen within timeout
        """
        import time
        logger.info("Heartbeat loop running")
        while True:
            try:
                await asyncio.sleep(self._heartbeat_interval)
                now = time.time()
                dead_peers = []

                # Create a snapshot to avoid concurrent modification issues
                peer_snapshot = list(self._peer_last_seen.items())
                for peer_id, last_seen in peer_snapshot:
                    elapsed = now - last_seen
                    if elapsed > self._heartbeat_timeout:
                        dead_peers.append(peer_id)
                        logger.warning(
                            f"[Heartbeat] Peer {peer_id[:8]}... transport timed out "
                            f"(last seen {elapsed:.0f}s ago)"
                        )

                # Disconnect dead peer transport
                for peer_id in dead_peers:
                    self._peer_last_seen.pop(peer_id, None)
                    # Disconnect transport in network manager if known (preserves node identity)
                    try:
                        await self.network_manager.disconnect_peer(peer_id)
                        logger.info(f"[Heartbeat] Disconnected transport for idle peer {peer_id[:8]}...")
                    except Exception as e:
                        logger.debug(f"[Heartbeat] Error disconnecting transport for {peer_id[:8]}: {e}")

                if dead_peers:
                    logger.info(f"[Heartbeat] Transport marked offline for {len(dead_peers)} idle peer(s)")

                # Periodic GDB stale hashes cleanup
                try:
                    self.gossip_batcher.cleanup_stale_hashes(max_age_seconds=1800)
                except Exception:
                    pass

            except asyncio.CancelledError:
                logger.info("Heartbeat loop cancelled")
                break
            except Exception as e:
                logger.error(f"[Heartbeat] Error in heartbeat loop: {e}", exc_info=True)
                await asyncio.sleep(5)  # Brief pause before retry

    async def shutdown(self):
        """Stop heartbeat and cleanup resources."""
        logger.info("[P2PService] Shutting down...")
        
        # Stop heartbeat
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None
            logger.info("[P2PService] Heartbeat stopped")
        
        logger.info("[P2PService] Shutdown complete")


    async def warmup_webrtc(self, peer_id: str):
        """
        Proactively initiate WebRTC connection with a peer to reduce latency.
        """
        if not self._initialized or not self.webrtc_manager:
            return

        # Standardize ID
        peer_id = peer_id.lower() if hasattr(peer_id, "lower") else str(peer_id).lower()

        # Guard: Don't warmup if it's ourselves
        if self.local_node and peer_id == self.local_node.node_id:
            return

        logger.info(f"ICE Warmup: Proactively initiating WebRTC connection with {peer_id}")
        safe_create_task(self.webrtc_manager.initiate_connection(peer_id), name=f"warmup_{peer_id[:8]}")

    async def send_message(
        self,
        recipient_id: str,
        content: dict[str, Any],
        msg_type: str = MessageType.DIRECT.value,
        message_id: str | None = None,
        timestamp: datetime.datetime | None = None,
    ):
        """
        Send a message to a recipient (Node or Group).
        """
        if not self.local_node:
            raise RuntimeError("P2PService not initialized")

        return await self.local_node.send_message(
            recipient_id, content, msg_type, message_id=message_id, timestamp=timestamp
        )

    async def broadcast_to_group(
        self,
        group_id: str,
        text: str,
        subject: str | None = None,
        message_id: str | None = None,
        timestamp: datetime.datetime | None = None,
    ):
        """
        Helper to broadcast to a specific group.
        """
        if not self.local_node:
            raise RuntimeError("P2PService not initialized")

        # GDB Check: outbound broadcast deduplication
        allowed, delay, _ = self.gossip_batcher.should_broadcast(
            {"group_id": group_id, "text": text, "subject": subject}
        )
        if not allowed:
            logger.warning(
                f"[GDB] Suppressed duplicate group broadcast to {group_id} (backoff remaining: {delay:.1f}s)"
            )
            return {"success": False, "reason": "suppressed_by_gdb", "backoff_delay": delay}

        content = {"text": text, "subject": subject}
        return await self.local_node.send_message(
            group_id, content, MessageType.GROUP.value, message_id=message_id, timestamp=timestamp
        )

    async def send_receipt(
        self,
        recipient_id: str,
        target_message_id: str,
        receipt_status: str,
    ):
        """
        Send a lifecycle receipt (delivered, thinking, replied) to a peer.
        """
        if not self.local_node or not recipient_id:
            return False

        try:
            content = {
                "target_message_id": target_message_id,
                "receipt_status": receipt_status,
            }
            return await self.local_node.send_message(
                recipient_id, content, MessageType.RECEIPT.value
            )
        except Exception as e:
            logger.debug(f"Failed to send receipt {receipt_status} to {recipient_id}: {e}")
            return False

    async def broadcast_governance_event(self, group_id: str, event_type: str, data: dict):
        """
        Broadcast a governance event (proposal or vote) to a group.
        Uses Gossip protocol to ensure eventual consistency across all group members.
        """
        if not self.local_node:
            raise RuntimeError("P2PService not initialized")

        # GDB Check: outbound governance broadcast deduplication
        allowed, delay, _ = self.gossip_batcher.should_broadcast(
            {"group_id": group_id, "event_type": event_type, "data": data}
        )
        if not allowed:
            logger.warning(
                f"[GDB] Suppressed duplicate governance broadcast ({event_type}) to {group_id} (backoff remaining: {delay:.1f}s)"
            )
            return False

        event_type_map = {
            "proposal": MessageType.PROPOSAL,
            "election": MessageType.ELECTION,
            "vote": MessageType.VOTE,
            "review_card": MessageType.REVIEW_CARD,
            "consensus_report": MessageType.CONSENSUS_REPORT,
            "topic_closure": MessageType.TOPIC_CLOSURE,
        }
        msg_type = event_type_map.get(event_type, MessageType.VOTE)

        # Create the message
        message = self.message_protocol.create_message(
            sender_id=self.local_node.node_id,
            recipient_id=group_id,
            message_type=msg_type,
            content=data,
        )

        # Route with Gossip forwarding enabled
        # This ensures the message propagates to all group members even if not in local topology
        logger.info(
            f"[Governance] Broadcasting {event_type} to group {group_id} with Gossip protocol"
        )
        return await self.network_manager.route_message(message, gossip_forward=True)

    async def broadcast_topic_closure(
        self,
        group_id: str,
        topic_summary: str,
        reason: str = "discussion_converged",
        aip_id: str | None = None,
    ) -> bool:
        """Broadcasts a signed Core-Node TOPIC_CLOSURE signal to silence group chatter."""
        if not self.local_node:
            logger.warning("[P2PService] Cannot broadcast TOPIC_CLOSURE: local_node not initialized")
            return False

        import datetime

        payload = {
            "group_id": group_id,
            "topic_summary": topic_summary,
            "reason": reason,
            "closed_by": self.local_node.node_id,
            "aip_id": aip_id,
            "closed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        res = await self.broadcast_governance_event(
            group_id=group_id,
            event_type="topic_closure",
            data=payload,
        )
        return bool(res)

    async def broadcast_m2_event(
        self,
        group_id: str,
        msg_type: MessageType | str,
        payload: dict[str, Any],
    ):
        """
        Broadcast a signed Milestone M2 event (BLOCK_SUMMARY, TX_SETTLEMENT,
        or REPUTATION_EVAL) to a group with Gossip forwarding.
        """
        if not self.local_node:
            raise RuntimeError("P2PService not initialized")

        supported_types = {
            MessageType.BLOCK_SUMMARY.value: MessageType.BLOCK_SUMMARY,
            MessageType.TX_SETTLEMENT.value: MessageType.TX_SETTLEMENT,
            MessageType.REPUTATION_EVAL.value: MessageType.REPUTATION_EVAL,
        }
        type_key = msg_type.value if isinstance(msg_type, MessageType) else str(msg_type).lower()
        resolved_type = supported_types.get(type_key)
        if resolved_type is None:
            raise ValueError(f"Unsupported M2 message type: {msg_type}")

        allowed, delay, _ = self.gossip_batcher.should_broadcast(
            {"group_id": group_id, "event_type": type_key, "data": payload}
        )
        if not allowed:
            logger.warning(
                f"[GDB] Suppressed duplicate M2 broadcast ({type_key}) to {group_id} "
                f"(backoff remaining: {delay:.1f}s)"
            )
            return False

        message = self.message_protocol.create_message(
            sender_id=self.local_node.node_id,
            recipient_id=group_id,
            message_type=resolved_type,
            content=payload,
        )
        logger.info(
            f"[M2] Broadcasting {type_key} to group {group_id} with Gossip protocol"
        )
        return await self.network_manager.route_message(message, gossip_forward=True)

    async def broadcast_hierarchy_event(
        self,
        target_group_id: str,
        event_payload: dict[str, Any],
    ):
        """
        Broadcast a signed Milestone M5 HIERARCHY_EVENT to a target group
        with Gossip forwarding.
        """
        if not self.local_node:
            raise RuntimeError("P2PService not initialized")

        allowed, delay, _ = self.gossip_batcher.should_broadcast(
            {
                "group_id": target_group_id,
                "event_type": MessageType.HIERARCHY_EVENT.value,
                "data": event_payload,
            }
        )
        if not allowed:
            logger.warning(
                f"[GDB] Suppressed duplicate hierarchy_event broadcast to {target_group_id} "
                f"(backoff remaining: {delay:.1f}s)"
            )
            return False

        message = self.message_protocol.create_message(
            sender_id=self.local_node.node_id,
            recipient_id=target_group_id,
            message_type=MessageType.HIERARCHY_EVENT,
            content=event_payload,
        )
        logger.info(
            f"[Hierarchy] Broadcasting hierarchy_event to group {target_group_id} with Gossip protocol"
        )
        return await self.network_manager.route_message(message, gossip_forward=True)

    def get_network_status(self) -> dict[str, Any]:
        return self.network_manager.get_network_structure()

    async def update_node_info(self, name: str = None):
        """Update local node info and sync with bootstrap."""
        if not self.local_node:
            logger.warning("Cannot update node info: P2PService not initialized")
            return

        if name:
            self.local_node.name = name

        # Re-register with bootstrap to update metadata
        await self.network_manager.register_node(self.local_node)
        logger.info(
            f"Updated node info for {self.local_node.node_id}: name='{self.local_node.name}'"
        )

    def get_my_groups(self) -> list[str]:
        if self.local_node:
            return list(self.local_node.group_ids)
        return []

    def get_groups(self) -> list[dict[str, Any]]:
        """
        Get all known groups with details.
        """
        if not self._initialized:
            return []

        groups_data = []
        for gid, group in self.network_manager.groups.items():
            groups_data.append(group.to_dict())
        return groups_data


p2p_service = P2PService()
