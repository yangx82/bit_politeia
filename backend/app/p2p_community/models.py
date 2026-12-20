import datetime
import logging
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

MAX_INBOX_SIZE = 500
MAX_RECENT_INBOX_IDS = 2000


class Group:
    def __init__(
        self,
        group_id: str,
        level: int,
        parent_id: str | None = None,
        name: str | None = None,
        max_subgroups: int = 7,
        status: str = "active",
        merged_into: str | None = None,
        split_children: list[str] | None = None,
    ):
        self.group_id = group_id
        self.name = name or group_id
        self.level = level
        self.parent_id = parent_id
        self.child_ids: list[str] = []
        self.members: set[str] = set()  # Set of Node IDs
        self.core_node_ids: list[str] = []  # Set of Core Node IDs (Governance)
        self.max_subgroups = max_subgroups  # Default 7 matching v1.1 (7^10-1)/6*25
        self.status: str = status  # "active" | "merged" | "split_archived"
        self.merged_into: str | None = merged_into
        self.split_children: list[str] = list(split_children) if split_children else []

    def add_member(self, node_id: str):
        self.members.add(node_id)

    def update_core_nodes(self, node_ids: list[str]):
        """Update the list of core nodes (leaders) for this group."""
        self.core_node_ids = list(
            dict.fromkeys(node_ids)
        )  # Ensure uniqueness while preserving order
        logger.info(
            f"Group {self.group_id}: Core nodes updated to {len(self.core_node_ids)} nodes."
        )

    def remove_member(self, node_id: str):
        if node_id in self.members:
            self.members.remove(node_id)

    def add_child(self, group_id: str) -> bool:
        """Add a child group if under capacity (ignores duplicates)."""
        if group_id in self.child_ids:
            return True
        if len(self.child_ids) < self.max_subgroups:
            self.child_ids.append(group_id)
            return True
        return False

    def is_adjacent_to(self, other: "Group") -> bool:
        """Return True if this group and `other` share a direct parent-child link."""
        if other is None or other.group_id == self.group_id:
            return False
        return self.parent_id == other.group_id or other.parent_id == self.group_id

    def remove_child(self, group_id: str):
        if group_id in self.child_ids:
            self.child_ids.remove(group_id)

    def to_dict(self) -> dict:
        return {
            "group_id": self.group_id,
            "name": self.name,
            "level": self.level,
            "parent_id": self.parent_id,
            "child_ids": self.child_ids,
            "members": list(self.members),
            "core_node_ids": self.core_node_ids,
            "max_subgroups": self.max_subgroups,
            "status": self.status,
            "merged_into": self.merged_into,
            "split_children": list(self.split_children),
        }

    def __repr__(self):
        return f"Group(id={self.group_id}, level={self.level}, members={len(self.members)})"


class Node:
    def __init__(self, node_id: str, network_manager, public_key: str, name: str = "Agent"):
        self.node_id = node_id  # This is the Node ID (Public Key usually)
        self.public_key = public_key
        self.name = name
        self.network_manager = network_manager
        self.level: int = 1  # Default level for new nodes
        self.endpoint: str | None = None  # Address of the node's API (e.g. http://192.168.1.5:8001)

        # Nodes belong to at least 1 group, max 2 directly connected
        self.group_ids: set[str] = set()

        self.inbox: list[dict] = []
        self.message_handler: Callable[[dict[str, Any]], Any] | None = None
        self.last_seen: datetime.datetime | None = None
        self.recent_inbox_ids: OrderedDict[str, None] = OrderedDict()  # Bounded FIFO deduplication for in-flight messages

    @property
    def is_online(self) -> bool:
        """Determines if the node is online based on last_seen (within 5 minutes)."""
        if not self.last_seen:
            return False
        import datetime

        utc = getattr(datetime, "UTC", datetime.timezone.utc)
        now = datetime.datetime.now(utc)

        # Ensure last_seen is offset-aware for comparison
        target_time = self.last_seen
        if target_time.tzinfo is None:
            target_time = target_time.replace(tzinfo=utc)

        delta = now - target_time
        return delta.total_seconds() < 300  # 5 minutes

    def to_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "public_key": self.public_key,
            "name": self.name,
            "level": self.level,
            "endpoint": self.endpoint,
            "group_ids": list(self.group_ids),
            "is_online": self.is_online,
        }

    def sync_level_from_groups(self) -> int:
        """Compute and update node level as the highest level among its current groups."""
        highest = 0
        for gid in self.group_ids:
            grp = None
            if self.network_manager:
                if hasattr(self.network_manager, "get_group"):
                    grp = self.network_manager.get_group(gid)
                elif hasattr(self.network_manager, "groups"):
                    grp = self.network_manager.groups.get(gid)
            if grp is not None and isinstance(getattr(grp, "level", None), int):
                highest = max(highest, grp.level)
        self.level = highest if highest > 0 else 1
        return self.level

    def set_message_handler(self, handler: Callable[[dict[str, Any]], Any]):
        """Set a handler to intercept messages. Return True to stop default processing."""
        self.message_handler = handler

    def can_join_group(self, target_group: Group) -> bool:
        """
        Check if node can join the target group based on constraints.
        Rule: Max 2 groups, must be directly connected (parent/child).
        """
        if target_group.group_id in self.group_ids:
            return True  # Already in

        if len(self.group_ids) >= 2:
            return False

        if len(self.group_ids) == 0:
            return True

        # If already in 1 group, second must be adjacent
        current_group_id = list(self.group_ids)[0]
        current_group = self.network_manager.get_group(current_group_id)

        if not current_group:
            # Should not happen if state is consistent
            return True

        is_adjacent = (
            target_group.parent_id == current_group.group_id
            or current_group.parent_id == target_group.group_id
        )
        return is_adjacent

    async def join_group(self, group_id: str) -> bool:
        """
        Attempt to join a group.
        """
        success = await self.network_manager.register_node_to_group(self.node_id, group_id)
        if success:
            self.group_ids.add(group_id)
        return success

    async def send_message(
        self,
        target_id: str,
        content: dict[str, Any],
        msg_type: str = "DIRECT",
        message_id: str | None = None,
        timestamp: datetime.datetime | None = None,
    ):
        """
        Send a signed message via the network manager.
        """
        # Note: In the new architecture, we delegate message creation/signing
        # to the protocol handler in network manager or a service.
        # This method is kept for backward compatibility but using new protocol.

        return await self.network_manager.send_signed_message(
            sender_id=self.node_id,
            target_id=target_id,
            msg_type=msg_type,
            content=content,
            message_id=message_id,
            timestamp=timestamp,
        )

    async def receive_message(self, message: Any):
        """
        Receive a message (SignedMessage object or dict) with signature verification.
        """
        # 1. Parsing & Basic Validation
        if hasattr(message, "to_dict"):
            msg_dict = message.to_dict()
        else:
            msg_dict = message

        m_id = msg_data = msg_dict  # Contextual rename for clarity in this snippet
        m_id = msg_data.get("message_id")
        sender_id = msg_data.get("sender_id")

        # 2. SECURITY: Mandatory Signature Verification for signed payloads
        # We verify if signature is present and it's a standard P2P message
        if msg_data.get("signature") and sender_id:
            msg_type_lower = str(msg_data.get("message_type", "")).lower()
            is_governance = msg_type_lower in (
                "proposal",
                "vote",
                "election",
                "topic_closure",
                "consensus_report",
                "review_card",
                "block_summary",
                "tx_settlement",
                "reputation_eval",
                "hierarchy_event",
            )
            try:
                from .message_protocol import SignedMessage

                # Re-parse to SignedMessage to use protocol verification
                msg_obj = (
                    message if hasattr(message, "signature") else SignedMessage.from_dict(msg_data)
                )

                # Verify signature
                # sender_id is a hex Node ID, we need the actual PEM Public Key for verification.
                sender_node = None
                if self.network_manager:
                    if hasattr(self.network_manager, "get_node"):
                        sender_node = self.network_manager.get_node(sender_id)
                    elif sender_id in getattr(self.network_manager, "nodes", {}):
                        sender_node = self.network_manager.nodes[sender_id]

                public_key = sender_node.public_key if sender_node else ""
                has_pem_key = bool(public_key and public_key.strip().startswith("-----BEGIN"))

                if has_pem_key and self.network_manager and hasattr(self.network_manager, "message_protocol"):
                    is_valid = self.network_manager.message_protocol.verify_message(msg_obj, public_key)
                    if not is_valid:
                        if is_governance:
                            logger.warning(
                                f"[Security] Received governance message {m_id} from {sender_id[:8]} with INVALID signature. Dropping."
                            )
                            return
                        else:
                            msg_data["signature_verified"] = False
                            logger.warning(
                                f"[Security] Received {msg_type_lower} message {m_id} from {sender_id[:8]} with unverified signature. Ingesting with warning."
                            )
                    else:
                        msg_data["signature_verified"] = True
                else:
                    # Key is missing or not PEM (e.g. peer topology not yet synced or temporary bootstrap lag)
                    msg_data["signature_verified"] = False
                    if is_governance:
                        logger.warning(
                            f"[Security] Public key for node {sender_id[:8]} not available to verify governance message {m_id}. Dropping."
                        )
                        return
                    else:
                        logger.info(
                            f"[Security] Public key for node {sender_id[:8]} not in topology yet. Ingesting with basic integrity check."
                        )
            except Exception as ve:
                logger.error(f"[Security] Failed to verify message {m_id}: {ve}")
                if is_governance:
                    return

        # 3. Deduplication (Write-level)
        if m_id:
            if m_id in self.recent_inbox_ids:
                logger.debug(f"Duplicate P2P message {m_id} ignored at receive stage.")
                return
            self.recent_inbox_ids[m_id] = None
            while len(self.recent_inbox_ids) > MAX_RECENT_INBOX_IDS:
                self.recent_inbox_ids.popitem(last=False)

        # Check for relay/system control messages
        if msg_data.get("type") == "SYSTEM_ERROR" or msg_data.get("error_code") == "DELIVERY_FAILED":
            logger.debug(f"[SystemNotice] Suppressed relay system error message: {msg_data.get('content')}")
            return

        msg_type_str = str(msg_data.get("message_type", "P2P")).lower()
        if msg_type_str in ("sync", "receipt", "heartbeat", "sync_pull", "sync_resp"):
            logger.debug(
                f"[{msg_data.get('sender_id', 'unknown')[:12]}] <<< RECEIVED via {msg_type_str}: {str(msg_data.get('content'))[:100]}..."
            )
        else:
            logger.info(
                f"[{msg_data.get('sender_id', 'unknown')}] <<< RECEIVED via {msg_type_str}: {str(msg_data.get('content'))[:100]}..."
            )

        # 4. Allow external handler to intercept (e.g., for WebRTC Signaling)
        if self.message_handler:
            try:
                # Assuming handler is async
                import inspect

                if inspect.iscoroutinefunction(self.message_handler):
                    if await self.message_handler(msg_data):
                        return  # Handled externally, skip inbox
                else:
                    if self.message_handler(msg_data):
                        return
            except Exception as e:
                logger.error(f"Error in message handler: {e}")

        self.inbox.append(msg_data)
        if len(self.inbox) > MAX_INBOX_SIZE:
            del self.inbox[:-MAX_INBOX_SIZE]

        # Persist to disk inbox for resumption
        try:
            import json
            from pathlib import Path

            # Resolve backend/data/p2p safely
            current_file = Path(__file__).resolve()
            backend_dir = current_file.parent.parent.parent
            data_dir = backend_dir / "data"
            p2p_dir = data_dir / "p2p"

            p2p_dir.mkdir(parents=True, exist_ok=True)

            def json_serial(obj):
                """JSON serializer for objects not serializable by default json code"""
                if hasattr(obj, "isoformat"):
                    return obj.isoformat()
                raise TypeError(f"Type {type(obj)} not serializable")

            inbox_path = p2p_dir / f"inbox_{self.node_id}.jsonl"
            with open(inbox_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(msg_data, default=json_serial) + "\n")
        except Exception as e:
            logger.error(f"Failed to persist inbox message: {e}")

        # 5. Immediate Dispatch to Message Bus for Chat/Group/Gossip Messages
        if msg_type_str in ("direct", "group", "gossip", "p2p"):
            try:
                from ..bus.events import InboundMessage
                from ..bus.queue import message_bus
                from ..services.agent_service import agent_service

                if m_id and agent_service:
                    agent_service.processed_message_ids.add(m_id)

                effective_session_id = sender_id
                if msg_type_str == "group":
                    effective_session_id = msg_data.get("recipient_id") or sender_id

                text_content = msg_data.get("content")
                if isinstance(text_content, dict) and "text" in text_content:
                    text_payload = text_content["text"]
                elif isinstance(text_content, str):
                    text_payload = text_content
                elif isinstance(text_content, dict):
                    import json
                    try:
                        text_payload = json.dumps(text_content, ensure_ascii=False)
                    except Exception:
                        text_payload = str(text_content)
                else:
                    text_payload = str(text_content)

                inbound = InboundMessage(
                    channel="p2p",
                    sender_id=sender_id,
                    session_id=effective_session_id,
                    content=text_payload,
                    metadata=msg_data,
                )
                await message_bus.publish_inbound(inbound)
                logger.info(
                    f"P2P message {m_id or ''} from {sender_id[:8]} dispatched to message bus immediately."
                )
            except Exception as be:
                logger.error(f"Failed to dispatch inbound P2P message to bus: {be}")

    def get_structure_info(self):
        """
        Access network structure info.
        """
        return self.network_manager.get_network_structure()
