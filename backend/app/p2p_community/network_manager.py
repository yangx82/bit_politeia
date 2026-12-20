import asyncio
import hashlib
import inspect
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

UTC = timezone.utc

try:
    import httpx
except ImportError:
    httpx = None

from .blockchain import (
    _can_sign_message,
    _can_verify_signature,
    _canonical_json,
    _is_valid_pem,
)
from .bootstrap_client import NodeRegistration, bootstrap_client
from .dag_resolver import dag_resolver
from .message_protocol import MessageProtocol, MessageType, SignedMessage
from .models import Group, Node
from .offline_mailbox import offline_mailbox
from .receipt_manager import receipt_pipeline
from .sync_manager import (
    ANTI_ENTROPY_DOMAINS,
    build_anti_entropy_manifest,
    diff_anti_entropy_manifests,
    synckey_manager,
)
from .tunnel_client import TunnelClient

logger = logging.getLogger(__name__)

_MAX_PEX_ENTRIES = 50


def _is_valid_peer_endpoint(endpoint: Any) -> bool:
    """Return True if endpoint is a clean http/https URL with a non-empty host."""
    if not isinstance(endpoint, str) or not endpoint:
        return False
    if any(ch.isspace() for ch in endpoint):
        return False
    try:
        parsed = urlparse(endpoint)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


@dataclass
class SignedPeerAnnouncement:
    """Self-signed peer endpoint announcement for decentralized PEX."""

    node_id: str
    endpoint: str
    public_key: str
    name: str = "Agent"
    timestamp: float = field(default_factory=lambda: datetime.now(UTC).timestamp())
    signature: str = ""

    def get_signable_content(self) -> str:
        """Return canonical JSON payload signed by the announcing node."""
        return _canonical_json(
            {
                "endpoint": self.endpoint,
                "name": self.name,
                "node_id": self.node_id,
                "public_key": self.public_key,
                "timestamp": float(self.timestamp),
            }
        )

    def sign(self, crypto_service: Any) -> str:
        """Sign this announcement with the node's private key."""
        if not _can_sign_message(crypto_service):
            raise ValueError("crypto_service must provide sign_message")
        if not self.public_key and callable(getattr(crypto_service, "get_public_key_string", None)):
            self.public_key = crypto_service.get_public_key_string()
        if not _is_valid_pem(self.public_key):
            raise ValueError("public_key must be a valid PEM public key")
        if not _is_valid_peer_endpoint(self.endpoint):
            raise ValueError("endpoint must be a valid http/https URL")
        self.timestamp = float(self.timestamp)
        self.signature = crypto_service.sign_message(self.get_signable_content())
        return self.signature

    def verify(
        self,
        crypto_service: Any,
        max_skew_seconds: float = 600.0,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed verification of endpoint, identity binding, freshness, and signature."""
        if (
            not isinstance(self.node_id, str)
            or not self.node_id.strip()
            or any(ch.isspace() for ch in self.node_id)
        ):
            return False, "invalid_node_id"
        if not isinstance(self.name, str):
            return False, "invalid_name"
        if not _is_valid_pem(self.public_key):
            return False, "invalid_public_key"
        if len(self.node_id) == 64 and all(c in "0123456789abcdefABCDEF" for c in self.node_id):
            expected_node_id = hashlib.sha256(self.public_key.encode("utf-8")).hexdigest()
            if self.node_id.lower() != expected_node_id:
                return False, "node_id_public_key_mismatch"
        if not _is_valid_peer_endpoint(self.endpoint):
            return False, "invalid_endpoint"
        if (
            not isinstance(self.timestamp, (int, float))
            or isinstance(self.timestamp, bool)
            or not math.isfinite(self.timestamp)
        ):
            return False, "invalid_timestamp"
        if (
            not isinstance(max_skew_seconds, (int, float))
            or isinstance(max_skew_seconds, bool)
            or not math.isfinite(max_skew_seconds)
            or max_skew_seconds < 0
        ):
            return False, "invalid_max_skew"
        ref_now = datetime.now(UTC).timestamp() if now is None else now
        if (
            not isinstance(ref_now, (int, float))
            or isinstance(ref_now, bool)
            or not math.isfinite(ref_now)
        ):
            return False, "invalid_now"
        if abs(float(ref_now) - float(self.timestamp)) > float(max_skew_seconds):
            return False, "stale_or_future_timestamp"
        if not isinstance(self.signature, str) or not self.signature.strip():
            return False, "missing_signature"
        if not _can_verify_signature(crypto_service):
            return False, "missing_crypto_service"
        try:
            verified = crypto_service.verify_signature(
                self.get_signable_content(),
                self.signature,
                self.public_key,
            )
        except Exception:
            return False, "signature_verification_error"
        if verified is not True:
            return False, "invalid_signature"
        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "endpoint": self.endpoint,
            "public_key": self.public_key,
            "name": self.name,
            "timestamp": float(self.timestamp),
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SignedPeerAnnouncement":
        if not isinstance(data, dict):
            raise ValueError("announcement data must be a dict")
        raw_ts = data.get("timestamp")
        if (
            isinstance(raw_ts, bool)
            or not isinstance(raw_ts, (int, float))
            or not math.isfinite(raw_ts)
        ):
            raise ValueError("announcement timestamp must be a finite number")
        return cls(
            node_id=data.get("node_id", ""),
            endpoint=data.get("endpoint", ""),
            public_key=data.get("public_key", ""),
            name=data.get("name", "Agent"),
            timestamp=float(raw_ts),
            signature=data.get("signature", ""),
        )


class NetworkManager:
    def _log_throttled(self, level: str, message: str, interval: int = 10):
        """Log a message only if it hasn't been logged in the last 'interval' seconds."""
        import time

        now = time.time()
        last_time = self._last_logs.get(message, 0)
        if now - last_time > interval:
            self._last_logs[message] = now
            getattr(logger, level)(message)

    def __init__(self, message_protocol: MessageProtocol):
        self.groups: dict[str, Group] = {}
        self.nodes: dict[str, Node] = {}
        self.local_node_id: str | None = None
        self.message_protocol = message_protocol
        self.bootstrap = bootstrap_client
        self.http_client = httpx.AsyncClient(timeout=3.0, trust_env=False) if httpx else None
        self._last_logs: dict[str, float] = {}  # For deduplication: message -> last_time
        self.tunnel: TunnelClient | None = None
        # Exponential backoff tracking for unreachable/offline nodes: node_id -> {fail_count, backoff_sec, next_retry_time, last_failed_at}
        self._node_backoff: dict[str, dict[str, Any]] = {}
        # Idle adaptive sync backoff for steady-state groups with no new messages: group_id -> {idle_count, current_interval_sec, next_sync_time, last_active_at}
        self._group_sync_backoff: dict[str, dict[str, Any]] = {}
        # Verified decentralized Peer Exchange (PEX) announcements: node_id -> SignedPeerAnnouncement
        self._peer_announcements: dict[str, SignedPeerAnnouncement] = {}

    def build_pex_payload(
        self,
        max_peers: int = 20,
        announcements: list[SignedPeerAnnouncement] | None = None,
    ) -> dict[str, Any]:
        """Build a bounded PEER_EXCHANGE payload from explicit or cached signed announcements."""
        if isinstance(max_peers, bool):
            limit = 20
        else:
            limit = max(0, min(int(max_peers), _MAX_PEX_ENTRIES))
        source = (
            announcements
            if announcements is not None
            else sorted(
                self._peer_announcements.values(),
                key=lambda ann: ann.timestamp,
                reverse=True,
            )
        )
        serialized: list[dict[str, Any]] = []
        for ann in source:
            if len(serialized) >= limit:
                break
            if isinstance(ann, SignedPeerAnnouncement):
                serialized.append(ann.to_dict())
            elif isinstance(ann, dict):
                serialized.append(dict(ann))
        return {"announcements": serialized}

    def record_peer_announcement(
        self,
        announcement: SignedPeerAnnouncement | dict[str, Any],
        crypto_service: Any = None,
        max_skew_seconds: float = 600.0,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Verify and record a self-signed peer announcement without requiring bootstrap."""
        if isinstance(announcement, dict):
            try:
                ann = SignedPeerAnnouncement.from_dict(announcement)
            except Exception:
                return False, "malformed_announcement"
        elif isinstance(announcement, SignedPeerAnnouncement):
            ann = announcement
        else:
            return False, "invalid_announcement_type"

        verifier = (
            crypto_service
            if crypto_service is not None
            else getattr(self.message_protocol, "crypto_service", None)
        )
        ok, reason = ann.verify(verifier, max_skew_seconds=max_skew_seconds, now=now)
        if not ok:
            return False, reason

        # Anti-route-poisoning: reject replacing an existing known node's different public key.
        existing_node = self.nodes.get(ann.node_id) or self.get_node(ann.node_id)
        if existing_node is not None and _is_valid_pem(existing_node.public_key):
            if existing_node.public_key.strip() != ann.public_key.strip():
                return False, "public_key_mismatch"

        # Anti-rollback: ignore announcements older than the already-stored one.
        existing_ann = self._peer_announcements.get(ann.node_id)
        if existing_ann is not None and _is_valid_pem(existing_ann.public_key):
            if existing_ann.public_key.strip() != ann.public_key.strip():
                return False, "public_key_mismatch"
        if existing_ann is not None and ann.timestamp <= existing_ann.timestamp:
            if ann.timestamp < existing_ann.timestamp:
                return False, "stale_announcement"
            if ann.endpoint == existing_ann.endpoint and ann.name == existing_ann.name:
                return True, "already_recorded"
            return False, "stale_announcement"

        if existing_node is None:
            node = Node(
                node_id=ann.node_id,
                network_manager=self,
                public_key=ann.public_key,
                name=ann.name,
            )
            self.nodes[ann.node_id] = node
        else:
            node = existing_node
            if not _is_valid_pem(node.public_key):
                node.public_key = ann.public_key
            if ann.name:
                node.name = ann.name

        node.endpoint = ann.endpoint
        node.last_seen = datetime.fromtimestamp(float(ann.timestamp), tz=UTC)
        self._peer_announcements[ann.node_id] = SignedPeerAnnouncement.from_dict(ann.to_dict())
        return True, "ok"

    def ingest_pex_payload(
        self,
        payload: dict[str, Any],
        crypto_service: Any = None,
        max_skew_seconds: float = 600.0,
        now: float | None = None,
    ) -> dict[str, int]:
        """Ingest a bounded PEER_EXCHANGE payload, returning accepted and rejected counts."""
        if not isinstance(payload, dict):
            return {"accepted": 0, "rejected": 1}
        raw_announcements = payload.get("announcements")
        if not isinstance(raw_announcements, list):
            return {"accepted": 0, "rejected": 1}

        accepted = 0
        rejected = 0
        overflow = max(0, len(raw_announcements) - _MAX_PEX_ENTRIES)
        for item in raw_announcements[:_MAX_PEX_ENTRIES]:
            ok, _ = self.record_peer_announcement(
                item,
                crypto_service=crypto_service,
                max_skew_seconds=max_skew_seconds,
                now=now,
            )
            if ok:
                accepted += 1
            else:
                rejected += 1
        rejected += overflow
        return {"accepted": accepted, "rejected": rejected}

    def is_node_in_backoff(self, node_id: str) -> tuple[bool, float]:
        """
        Checks if node is currently throttled in offline exponential backoff window.
        Returns (in_backoff: bool, remaining_sec: float).
        """
        import time

        if not node_id or node_id not in self._node_backoff:
            return False, 0.0
        info = self._node_backoff[node_id]
        remaining = info.get("next_retry_time", 0.0) - time.time()
        if remaining > 0:
            return True, remaining
        return False, 0.0

    def record_node_delivery_failure(
        self, node_id: str, base_sec: float = 60.0, max_sec: float = 3600.0
    ) -> float:
        """
        Records a delivery failure to node_id and exponentially updates retry backoff up to 60 minutes.
        Progression: 60s -> 120s -> 240s -> 480s -> 960s -> 1920s -> 3600s (max 60m).
        """
        import time

        if not node_id:
            return 0.0
        info = self._node_backoff.get(node_id, {"fail_count": 0, "backoff_sec": base_sec})
        fail_count = info.get("fail_count", 0) + 1
        # Exponential: 60 * 2^(fail_count - 1), capped at max_sec (3600s = 60m)
        backoff_sec = min(base_sec * (2 ** (fail_count - 1)), max_sec)
        next_retry = time.time() + backoff_sec
        self._node_backoff[node_id] = {
            "fail_count": fail_count,
            "backoff_sec": backoff_sec,
            "next_retry_time": next_retry,
            "last_failed_at": datetime.now(timezone.utc).isoformat(),
        }
        self._log_throttled(
            "info",
            f"[BackoffThrottling] Peer {node_id[:12]} marked offline (fail #{fail_count}). Suppressing retries for {int(backoff_sec)}s (max 60m).",
            interval=30,
        )
        return backoff_sec

    def record_node_delivery_success(self, node_id: str):
        """Clears offline backoff state upon successful node communication."""
        if node_id and node_id in self._node_backoff:
            self._node_backoff.pop(node_id, None)
            logger.info(f"[BackoffThrottling] Peer {node_id[:12]} recovered. Offline backoff cleared.")

    def should_sync_group(self, group_id: str) -> bool:
        """
        Determines if an online group is due for a state synchronization check.
        Returns False if group is currently within its idle-adaptive backoff window.
        """
        import time

        if not group_id or group_id not in self._group_sync_backoff:
            return True
        info = self._group_sync_backoff[group_id]
        return time.time() >= info.get("next_sync_time", 0.0)

    def record_group_sync_idle(
        self, group_id: str, base_sec: float = 3600.0, max_sec: float = 28800.0
    ) -> float:
        """
        Records that an online group sync completed or was dispatched in steady state.
        Progressively increases next sync interval: 3600s (60m) -> 7200s (2h) -> 14400s (4h) -> 28800s (8h).
        """
        import time

        if not group_id:
            return base_sec
        info = self._group_sync_backoff.get(
            group_id,
            {"idle_count": 0, "current_interval_sec": base_sec},
        )
        idle_count = info.get("idle_count", 0) + 1
        # Exponential backoff on idle steady state: 3600 * 2^(idle_count - 1), capped at 28800s (8h)
        interval_sec = min(base_sec * (2 ** (idle_count - 1)), max_sec)
        next_sync = time.time() + interval_sec
        self._group_sync_backoff[group_id] = {
            "idle_count": idle_count,
            "current_interval_sec": interval_sec,
            "next_sync_time": next_sync,
            "last_synced_at": datetime.now(timezone.utc).isoformat(),
        }
        self._log_throttled(
            "debug",
            f"[IdleBackoff] Group {group_id[:8]} in steady state (idle round #{idle_count}). Next sync in {int(interval_sec)}s (max 8h).",
            interval=60,
        )
        return interval_sec

    def record_group_activity(self, group_id: str):
        """
        Immediately resets idle backoff upon detecting new messages, proposals, votes, or activity.
        Restores real-time responsive sync.
        """
        if group_id and group_id in self._group_sync_backoff:
            self._group_sync_backoff.pop(group_id, None)
            logger.info(f"[IdleBackoff] Activity detected in group {group_id[:8]}. Idle sync backoff reset to baseline.")

    async def initialize(self, node_id: str | None = None):
        """Initialize network state from bootstrap server."""
        if node_id:
            self.local_node_id = node_id

        # 1. Try UPnP Port Mapping
        from .nat_traversal import nat_manager

        # Determine the port we want to open (default 8000)
        internal_port = 8000

        # Discover and map via UPnP
        if nat_manager.discover_gateway():
            if nat_manager.add_port_mapping(internal_port, internal_port, "TCP", "BitPoliteia P2P"):
                public_ip = nat_manager.get_external_ip()
                if public_ip:
                    logger.info(
                        f"[Network] UPnP NAT Traversal Successful. Public Endpoint: http://{public_ip}:{internal_port}"
                    )

        # 2. Try STUN Discovery (Parallel Fallback)
        # STUN is often more reliable than UPnP and helps even if UPnP works (verifies mapping)
        # We run this in a thread to avoid blocking the async loop
        try:
            stun_loop = asyncio.get_event_loop()
            await stun_loop.run_in_executor(None, nat_manager.get_stun_endpoint, internal_port)
        except Exception as e:
            logger.debug(f"[Network] STUN background discovery error: {e}")

        # 3. Final Fallback: frp Tunnel
        # Only use if we don't have a reliable public IP/Port or if configured to always tunnel
        import os

        always_tunnel = os.getenv("P2P_ALWAYS_TUNNEL", "false").lower() == "true"
        # Check node state or config
        if always_tunnel or not nat_manager.public_ip:
            logger.info("[Network] Initiating frp tunnel fallback...")
            self.tunnel = TunnelClient(
                self.bootstrap.server_url, self.local_node_id or "default", internal_port
            )
            public_endpoint = await self.tunnel.start()
            if public_endpoint:
                logger.info(f"[Network] Tunnel established: {public_endpoint}")
                # Override nat_manager properties so registration uses tunnel endpoint
                parsed = urlparse(public_endpoint)
                nat_manager.public_ip = parsed.hostname
                nat_manager.public_port = parsed.port

        await self.sync_topology()
        logger.info("NetworkManager initialized and topology synced")

    async def sync_topology(self):
        """Fetch and sync full network topology from bootstrap, with verified local cache fallback."""
        topo = None
        try:
            topo = await self.bootstrap.get_network_topology(my_node_id=self.local_node_id)
        except Exception as e:
            logger.error(f"Failed to sync topology from bootstrap: {e}")

        if topo:
            self._sync_topology(topo)
            save_fn = getattr(self.bootstrap, "save_peer_cache", None)
            if callable(save_fn):
                try:
                    save_fn(topo)
                except Exception as cache_err:
                    logger.warning(f"[Network] Failed to persist peer_cache.json: {cache_err}")
            logger.debug("Network topology synchronized")
            return

        load_fn = getattr(self.bootstrap, "load_peer_cache", None)
        if callable(load_fn):
            try:
                cached = load_fn()
            except Exception as cache_err:
                logger.warning(f"[Network] Failed to load peer_cache.json fallback: {cache_err}")
                cached = None
            if cached:
                logger.warning(
                    "[Network] Bootstrap unavailable/empty; using local peer_cache.json fallback topology."
                )
                self._sync_topology(cached)
                return

        logger.debug("No topology returned from bootstrap and no valid peer_cache.json fallback found.")

    def _sync_topology(self, topology_data: dict):
        """Sync local view with topology data including endpoints and members."""
        logger.info("[Network] Syncing topology with bootstrap data...")

        # 1. Sync Groups
        server_group_ids = set()
        if "groups" in topology_data:
            for gid, gdata in topology_data["groups"].items():
                server_group_ids.add(gid)
                if gid not in self.groups:
                    self.groups[gid] = Group(
                        group_id=gdata["group_id"],
                        level=gdata["level"],
                        parent_id=gdata["parent_id"],
                        name=gdata.get("name"),
                    )

                # Update attributes for all groups (newly created or existing)
                if gdata.get("name"):
                    self.groups[gid].name = gdata["name"]
                if gdata.get("core_node_ids"):
                    self.groups[gid].core_node_ids = gdata["core_node_ids"]

        # REMOVE Stale Groups
        stale_groups = [gid for gid in self.groups if gid not in server_group_ids]
        for gid in stale_groups:
            logger.warning(f"[Network] Removing stale group {gid} (not in bootstrap)")

            # If local node is in this group, leave it
            if self.local_node_id and self.local_node_id in self.nodes:
                local_node = self.nodes[self.local_node_id]
                if gid in local_node.group_ids:
                    local_node.group_ids.remove(gid)
                    logger.info(f"[Network] Local node removed from stale group {gid}")

            del self.groups[gid]

        # Sync members from hierarchy
        if "hierarchy" in topology_data:
            for gid, members in topology_data["hierarchy"].items():
                if gid in self.groups:
                    self.groups[gid].members = set(members)

        # Update hierarchy links
        for gid, group in self.groups.items():
            if group.parent_id and group.parent_id in self.groups:
                parent = self.groups[group.parent_id]
                if gid not in parent.child_ids:
                    parent.add_child(gid)

        # 2. Sync Nodes
        server_node_ids = set()
        if "nodes" in topology_data:
            for nid, ndata in topology_data["nodes"].items():
                server_node_ids.add(nid)
                if nid not in self.nodes:
                    node = Node(
                        node_id=nid,
                        network_manager=self,
                        public_key=ndata.get("public_key", ""),
                        name=ndata.get("name", "Agent"),
                    )
                    self.nodes[nid] = node

                # Update endpoint and metadata
                self.nodes[nid].public_key = ndata.get("public_key", self.nodes[nid].public_key)
                if ndata.get("name"):
                    self.nodes[nid].name = ndata.get("name")

                ip = ndata.get("ip_address")
                port = ndata.get("port")
                if ip and port:
                    self.nodes[nid].endpoint = f"http://{ip}:{port}"

                # Update last_seen
                ls_str = ndata.get("last_seen")
                if ls_str:
                    try:
                        from datetime import datetime

                        self.nodes[nid].last_seen = datetime.fromisoformat(ls_str)
                    except (ValueError, TypeError):
                        pass

        # 3. Remove stale nodes (offline/deleted on bootstrap server)
        stale_nodes = [
            nid for nid in self.nodes if nid not in server_node_ids and nid != self.local_node_id
        ]
        for nid in stale_nodes:
            logger.info(f"[Network] Removing stale node {nid} from local topology cache")
            del self.nodes[nid]

        # 4. Rebuild node.group_ids based on synced groups and members
        for node_id, node in self.nodes.items():
            node.group_ids = set()
            for gid, group in self.groups.items():
                if node_id in group.members:
                    node.group_ids.add(gid)

    def get_group(self, group_id: str) -> Group | None:
        return self.groups.get(group_id)

    def get_node(self, node_id: str) -> Node | None:
        """Retrieve a node by exact ID or prefix match (e.g. 8-char short hex ID)."""
        if not node_id:
            return None
        if node_id in self.nodes:
            return self.nodes[node_id]
        if len(node_id) >= 8:
            for nid, node in self.nodes.items():
                if nid.startswith(node_id) or node_id.startswith(nid):
                    return node
        return None

    async def register_node(self, node: Node):
        """Register the local node and join an entry group."""
        self.nodes[node.node_id] = node
        self.local_node_id = node.node_id

        # Parse own endpoint for bootstrap registration
        host, port = "127.0.0.1", 8000

        # Use discovered public endpoint from NAT traversal (UPnP or STUN)
        from .nat_traversal import nat_manager

        if nat_manager.public_ip:
            host = nat_manager.public_ip
            if nat_manager.public_port:
                port = nat_manager.public_port

            # If node.endpoint was localhost, update it to the public one
            if node.endpoint:
                try:
                    parsed = urlparse(node.endpoint)
                    if parsed.hostname in ("127.0.0.1", "localhost", "0.0.0.0"):
                        node.endpoint = f"http://{host}:{port}"
                except Exception:
                    pass
            else:
                node.endpoint = f"http://{host}:{port}"

            logger.info(
                f"[Network] Using discovered public endpoint for registration: {host}:{port}"
            )

        # Override with specifically provided node.endpoint if set and not localhost
        if node.endpoint:
            try:
                parsed = urlparse(node.endpoint)
                if parsed.hostname not in ("127.0.0.1", "localhost", "0.0.0.0"):
                    host = parsed.hostname or host
                    port = parsed.port or port
            except Exception:
                pass

        reg = NodeRegistration(
            node_id=node.node_id,
            public_key=node.public_key,
            ip_address=host,
            port=port,
            name=node.name,
        )
        await self.bootstrap.register_node(reg)
        logger.info(f"Registered local node {node.node_id} at {host}:{port}")

        # --- Start Relay Client ---
        from .relay_client import RelayClient

        # Stop existing client if any
        if hasattr(self, "relay_client") and self.relay_client:
            logger.info("Stopping existing RelayClient...")
            await self.relay_client.stop()

        self.relay_client = RelayClient(
            server_url=self.bootstrap.server_url,
            node_id=node.node_id,
            message_handler=self.handle_relayed_message,
            verify_ssl=self.bootstrap.verify,
        )
        await self.relay_client.start()
        logger.info(f"RelayClient started (SSL Verify: {self.bootstrap.verify})")
        # ---------------------------

        # Auto-join first level group if none assigned
        if not node.group_ids:
            joinable = await self.bootstrap.get_joinable_groups(preferred_level=1)
            if joinable:
                await node.join_group(joinable[0].group_id)
            else:
                logger.warning(f"No joinable groups found for node {node.node_id}")

    async def handle_relayed_message(self, message_data: dict):
        """Handle messages received via RelayClient."""
        try:
            # Check for system messages first (these are not signed by peers but by the relay server itself)
            msg_type = message_data.get("type", message_data.get("message_type"))
            if msg_type == "SYSTEM_ERROR":
                recip_id = message_data.get("recipient_id")
                if recip_id:
                    self.record_node_delivery_failure(recip_id)
                self._log_throttled(
                    "info",
                    f"[Network] Relay Delivery Report: Target node {str(recip_id)[:12]} unreachable via relay. Exponential backoff active.",
                    interval=60,
                )
                return

            # Basic Validation before parsing
            if "timestamp" not in message_data:
                logger.warning(
                    f"[Network] Received relayed message missing 'timestamp'. Content: {str(message_data)[:200]}"
                )
                # If it has recipient_id and content, maybe it's a malformed SignedMessage?
                # We expect all standard P2P messages to be SignedMessages.
                return

            # Parse dict back to SignedMessage
            message = SignedMessage.from_dict(message_data)

            # SECURITY: Verify signature for governance-impacting messages before routing/ingesting
            if message.message_type == MessageType.GROUP_CONFIG:
                # Resolve Public Key from ID (supporting prefix lookup)
                sender_node = self.get_node(message.sender_id)
                public_key = sender_node.public_key if sender_node else ""
                has_pem_key = bool(public_key and public_key.strip().startswith("-----BEGIN"))

                if not has_pem_key or not self.message_protocol.verify_message(message, public_key):
                    logger.warning(
                        f"[Network] Security Alert: Invalid or unverified signature for GROUP_CONFIG from {message.sender_id}. Dropping."
                    )
                    return

                # Only ingest if verified
                from ..services.agent_service import agent_service

                if agent_service and agent_service.governance_manager:
                    agent_service.governance_manager.receive_p2p_event(
                        "group_config", message.content
                    )

            logger.debug(
                f"[Network] Received RELAYED message {message.message_id} from {message.sender_id}"
            )

            # Route locally
            await self.route_message(message, from_relay=True)
        except Exception as e:
            import traceback

            logger.error(f"Failed to handle relayed message: {e}\n{traceback.format_exc()}")
            logger.debug(f"Malformed message data: {message_data}")

    async def register_node_to_group(self, node_id: str, group_id: str) -> bool:
        """Join a group and notify bootstrap if it's the local node."""
        if group_id not in self.groups:
            await self.sync_topology()
            if group_id not in self.groups:
                return False

        group = self.groups[group_id]
        if node_id not in self.nodes:
            return False
        node = self.nodes[node_id]

        if not node.can_join_group(group):
            return False

        if node_id == self.local_node_id:
            # Sync with bootstrap server to update cloud topology
            host, port = "127.0.0.1", 8000
            if node.endpoint:
                try:
                    parsed = urlparse(node.endpoint)
                    host = parsed.hostname or host
                    port = parsed.port or port
                except Exception:
                    pass

            reg = NodeRegistration(
                node_id=node_id,
                public_key=node.public_key,
                ip_address=host,
                port=port,
                group_id=group_id,
                name=node.name,
            )
            await self.bootstrap.register_node(reg)

        group.add_member(node_id)
        logger.info(f"Node {node_id} joined group {group_id}")
        return True

    async def broadcast_group_config(self, group_id: str, core_node_ids: list[str]):
        """Broadcast a group configuration update (e.g. core nodes) to all members."""
        logger.info(
            f"[Network] Broadcasting Group Config Update for {group_id} (Core Nodes: {len(core_node_ids)})"
        )

        content = {
            "group_id": group_id,
            "core_node_ids": core_node_ids,
            "timestamp": datetime.now().isoformat(),
        }

        # Create and Route
        msg = self.message_protocol.create_message(
            sender_id=self.local_node_id,
            recipient_id=group_id,
            message_type=MessageType.GROUP_CONFIG,
            content=content,
        )

        # Initiate parallel delivery (HTTP + Gossip)
        return await self.route_message(msg, gossip_forward=True)

    async def send_signed_message(
        self,
        sender_id: str,
        target_id: str,
        msg_type: str,
        content: dict[str, Any],
        message_id: str | None = None,
        timestamp: datetime | None = None,
    ):
        """
        Create, sign, and route a message.
        """
        # Convert string msg_type to Enum (handle case-insensitivity)
        try:
            m_type = MessageType(msg_type.lower()) if isinstance(msg_type, str) else msg_type
        except ValueError:
            logger.warning(f"Invalid message type {msg_type}, defaulting to DIRECT")
            m_type = MessageType.DIRECT

        # 1. IM Enhancement: Determine channel and peek next sequence ID BEFORE signing
        channel_id = synckey_manager.get_channel_id(sender_id, target_id)
        next_seq = synckey_manager.peek_next_seq(channel_id)

        signed_msg = self.message_protocol.create_message(
            sender_id=sender_id,
            recipient_id=target_id,
            message_type=m_type,
            content=content,
            message_id=message_id,
            timestamp=timestamp,
            seq_id=next_seq,
        )

        # 2. IM Enhancement: Record outbound message with its signed seq_id
        synckey_manager.record_outbound_message(channel_id, signed_msg)

        # 3. IM Enhancement: Track Sent Receipt
        receipt_pipeline.track_sent(signed_msg.message_id, sender_id, target_id)

        return await self.route_message(signed_msg)

    async def _send_http_message(self, endpoint: str, message: SignedMessage) -> bool:
        """Send a signed message to a remote node's API. Returns success boolean."""
        try:
            url = f"{endpoint.rstrip('/')}/api/v1/p2p/message"
            # Use the existing http_client for efficiency
            resp = await self.http_client.post(url, json=message.to_dict())
            if resp.status_code == 200:
                receipt_pipeline.update_receipt(message.message_id, "delivered", peer_id=message.recipient_id)
                return True
            else:
                logger.warning(f"Transport error to {endpoint}: HTTP {resp.status_code}")
                return False
        except Exception as e:
            self._log_throttled("warning", f"Failed to reach peer {endpoint}: {e}")
            return False

    async def _send_via_relay(self, target_id: str, message: SignedMessage):
        """Fallback: Send message via Bootstrap Relay."""
        return await self._send_via_relay_dict(target_id, message.to_dict())

    async def _send_via_relay_dict(self, target_id: str, msg_dict: dict):
        """Send raw msg_dict via Bootstrap Relay (supports targeted broadcast)."""
        if hasattr(self, "relay_client") and self.relay_client.websocket:
            self._log_throttled("info", f"Fallback: Sending message to {target_id} via RELAY")
            return await self.relay_client.send(msg_dict)
        return False

    async def route_message(
        self, message: SignedMessage, from_relay: bool = False, gossip_forward: bool = True
    ) -> bool:
        """Route message to local node or remote peer via HTTP, fallback to Relay.

        Args:
            message: The signed message to route
            from_relay: Whether this message came from relay (prevents loops)
            gossip_forward: Whether to forward to other group members (Gossip protocol)
        """
        self._log_throttled(
            "info",
            f"[Network] Routing {message.message_type.value} message to {message.recipient_id} (From Relay: {from_relay}, Gossip: {gossip_forward})",
        )

        # Prevent duplicate routing (Broadcast Storm Prevention)
        if not hasattr(self, "_route_cache"):
            self._route_cache = set()
        
        route_key = f"{message.message_id}:{self.local_node_id}"
        if route_key in self._route_cache:
            return True
        self._route_cache.add(route_key)
        
        # Keep cache from growing indefinitely
        if len(self._route_cache) > 10000:
            self._route_cache = set(list(self._route_cache)[-5000:])

        DURABLE_MESSAGE_TYPES = (
            MessageType.DIRECT,
            MessageType.GROUP,
            MessageType.GOSSIP,
            MessageType.PROPOSAL,
            MessageType.VOTE,
            MessageType.FILE,
            MessageType.ELECTION,
            MessageType.GROUP_CONFIG,
            MessageType.CONSENSUS_REPORT,
            MessageType.TOPIC_CLOSURE,
        )

        # Helper to route to single node with fallback & offline mailbox
        async def send_to_node(node_id: str, msg: SignedMessage) -> bool:
            if node_id == self.local_node_id:
                if self.local_node_id in self.nodes:
                    await self.nodes[self.local_node_id].receive_message(msg)
                return True

            # 1. Backoff Check: Suppress direct/relay storming if node is in offline backoff window
            in_backoff, remaining = self.is_node_in_backoff(node_id)
            if in_backoff:
                if not from_relay and msg.message_type in DURABLE_MESSAGE_TYPES:
                    offline_mailbox.enqueue(node_id, msg)
                return False

            delivered = False
            target = self.get_node(node_id)
            if target:
                if target.endpoint:
                    delivered = await self._send_http_message(target.endpoint, msg)

                if not delivered:
                    # BLOCK RE-RELAY: If it came from relay, don't send back to relay
                    if from_relay:
                        self._log_throttled(
                            "warning",
                            f"[Network] Dropping message to {node_id} to prevent Relay Loop.",
                        )
                        return False

                    # Fallback to Relay
                    delivered = await self._send_via_relay(node_id, msg)
            else:
                # Try Relay even if unknown (maybe new node)
                if not from_relay:
                    delivered = await self._send_via_relay(node_id, msg)

            if delivered:
                self.record_node_delivery_success(node_id)
            else:
                if not from_relay:
                    self.record_node_delivery_failure(node_id)
                    if msg.message_type in DURABLE_MESSAGE_TYPES:
                        offline_mailbox.enqueue(node_id, msg)
                        logger.info(f"[Network] Peer {node_id[:12]} unreachable. Message {msg.message_id} buffered in Offline Mailbox.")

            return delivered

        # Handle routing: Detect if recipient is a group to trigger broadcast logic
        is_group_id = message.recipient_id in self.groups

        # Determine if the recipient is actually a node ID to prevent misrouting broadcast types
        is_recipient_node = (
            self.get_node(message.recipient_id) is not None
            or (isinstance(message.recipient_id, str) and len(message.recipient_id) == 64)
        )

        # FIX: Also broadcast PROPOSAL, VOTE, and GROUP_CONFIG messages to group members
        # ONLY if the recipient is not a specific node (i.e. this is not a unicast sync message)
        is_group_broadcast_type = (
            message.message_type in (
                MessageType.GROUP,
                MessageType.PROPOSAL,
                MessageType.VOTE,
                MessageType.GROUP_CONFIG,
                MessageType.REVIEW_CARD,
                MessageType.CONSENSUS_REPORT,
                MessageType.TOPIC_CLOSURE,
            )
            and not is_recipient_node
        )

        if is_group_broadcast_type or is_group_id:
            group_id = message.recipient_id

            # 1. Local Delivery: Deliver to self if we are a member
            local_delivered = False
            if self.local_node_id in self.nodes:
                if group_id in self.nodes[self.local_node_id].group_ids:
                    if message.sender_id != self.local_node_id:
                        # SECURITY: Signed messages delivered to self MUST be verified if they impact state
                        # Note: Most verification happens at the ingress point (Relay or HTTP)
                        # but we check again for group config.
                        if message.message_type == MessageType.GROUP_CONFIG:
                            # Resolve Public Key from ID (supporting prefix lookup)
                            sender_node = self.get_node(message.sender_id)
                            public_key = sender_node.public_key if sender_node else ""
                            has_pem_key = bool(public_key and public_key.strip().startswith("-----BEGIN"))

                            if not has_pem_key or not self.message_protocol.verify_message(message, public_key):
                                logger.warning(
                                    f"[Network] Dropping unverified GROUP_CONFIG message from {message.sender_id}"
                                )
                                return

                            from ..services.agent_service import agent_service

                            if agent_service and agent_service.governance_manager:
                                agent_service.governance_manager.receive_p2p_event(
                                    "group_config", message.content
                                )

                        await self.nodes[self.local_node_id].receive_message(message)
                        local_delivered = True

            # 2. GOSSIP PROTOCOL: Forward to other group members
            # This ensures messages propagate even if not all members are in local topology
            if gossip_forward and not from_relay:
                asyncio.create_task(self._gossip_broadcast(message, group_id, exclude_sender=True))

            # 3. Direct delivery to known members (legacy behavior, kept for compatibility)
            if group_id in self.groups:
                members = list(self.groups[group_id].members)

                # Filter out ourselves and the original sender
                targets = [
                    m_id
                    for m_id in members
                    if m_id != self.local_node_id and m_id != message.sender_id
                ]

                if not targets:
                    return True

                logger.info(
                    f"[Network] Broadcast for {message.message_type.value}: Initiating parallel direct delivery to {len(targets)} members."
                )

                # Parallel Task: Attempt direct HTTP for each member
                async def attempt_direct(m_id: str):
                    target_node = self.get_node(m_id)
                    if target_node and target_node.endpoint:
                        success = await self._send_http_message(target_node.endpoint, message)
                        return m_id if not success else None
                    return m_id  # No endpoint or unknown node = Failure for direct

                direct_tasks = [attempt_direct(m_id) for m_id in targets]
                failed_ids = await asyncio.gather(*direct_tasks)

                # Filter out Nones (successes)
                failed_ids = [fid for fid in failed_ids if fid is not None]

                if not failed_ids:
                    logger.info(
                        f"[Network] Broadcast for {message.message_type.value}: All {len(targets)} members reached via direct HTTP."
                    )
                    return True

                # 4. Partial Relay Fallback: Only send to relay for nodes that failed direct delivery
                if from_relay:
                    # Prevent relay loops
                    return True

                logger.info(
                    f"[Network] Broadcast for {message.message_type.value}: {len(failed_ids)} members unreachable directly. Requesting Partial Relay Broadcast."
                )
                msg_dict = message.to_dict()
                msg_dict["target_node_ids"] = failed_ids  # Signal to relay to only send to these

                return await self._send_via_relay_dict(group_id, msg_dict)
            else:
                if not from_relay:
                    logger.info(
                        f"[Network] Group {group_id} not found locally. Pushing to Relay for full broadcast."
                    )
                    return await self._send_via_relay(group_id, message)
                return True

        # Default: Direct route to single node
        return await send_to_node(message.recipient_id, message)

    async def _gossip_broadcast(
        self, message: SignedMessage, group_id: str, exclude_sender: bool = True
    ):
        """
        Gossip Protocol: Forward message to all known group members.
        This ensures eventual consistency even when topology is incomplete.
        """
        # Prevent duplicate gossip for same message
        gossip_key = f"gossip:{message.message_id}:{self.local_node_id}"
        if hasattr(self, "_gossip_cache") and gossip_key in self._gossip_cache:
            logger.debug(f"[Gossip] Already forwarded message {message.message_id}, skipping.")
            return

        # Initialize gossip cache if not exists
        if not hasattr(self, "_gossip_cache"):
            self._gossip_cache = set()

        self._gossip_cache.add(gossip_key)

        # Clean old cache entries if too large (simple LRU)
        if len(self._gossip_cache) > 10000:
            self._gossip_cache = set(list(self._gossip_cache)[-5000:])

        if group_id not in self.groups:
            logger.debug(f"[Gossip] Group {group_id} not in local topology, cannot forward.")
            return

        members = self.groups[group_id].members
        targets = []

        for member_id in members:
            # Skip self
            if member_id == self.local_node_id:
                continue
            # Skip original sender if requested
            if exclude_sender and member_id == message.sender_id:
                continue
            targets.append(member_id)

        if not targets:
            logger.debug(f"[Gossip] No targets to forward message {message.message_id}")
            return

        logger.info(
            f"[Gossip] Forwarding {message.message_type.value} message {message.message_id[:8]}... to {len(targets)} group members"
        )

        # Forward to each target
        success_count = 0
        for target_id in targets:
            try:
                success = await self._forward_to_peer(message, target_id)
                if success:
                    success_count += 1
            except Exception as e:
                logger.debug(f"[Gossip] Failed to forward to {target_id[:8]}...: {e}")

        logger.info(
            f"[Gossip] Forwarded to {success_count}/{len(targets)} peers for message {message.message_id[:8]}..."
        )

    async def _forward_to_peer(self, message: SignedMessage, peer_id: str) -> bool:
        """Forward a message to a specific peer via HTTP or Relay."""
        # If peer is known and has endpoint, try HTTP
        peer = self.get_node(peer_id)
        if peer and peer.endpoint:
            success = await self._send_http_message(peer.endpoint, message)
            if success:
                return True

        # Fallback to relay
        return await self._send_via_relay(peer_id, message)

    async def disconnect_peer(self, peer_id: str) -> bool:
        """Disconnect a peer transport from the local network view.
        
        This marks the peer as offline and clears its endpoint.
        Note: The peer's node identity and public key remain in self.nodes
        so that signatures on messages from this peer can still be verified,
        and its group membership is preserved.
        
        Args:
            peer_id: The node ID of the peer to disconnect
            
        Returns:
            True if the peer was found and marked offline, False otherwise
        """
        peer = self.get_node(peer_id)
        if not peer:
            logger.debug(f"[Network] Peer {peer_id[:8]}... not in local nodes, nothing to disconnect")
            return False
        
        # Don't disconnect ourselves
        if peer.node_id == self.local_node_id:
            logger.warning(f"[Network] Cannot disconnect local node {peer.node_id[:8]}...")
            return False
        
        logger.info(f"[Network] Marking peer {peer.node_id[:8]}... transport offline (endpoint: {peer.endpoint})")
        
        # Mark peer as offline by clearing its endpoint and resetting last_seen
        peer.endpoint = None
        peer.last_seen = datetime.min.replace(tzinfo=timezone.utc)
        
        logger.info(f"[Network] Successfully marked peer {peer.node_id[:8]}... as offline (identity preserved)")
        return True

    def get_network_structure(self):
        """Returns a dict representation of the hierarchy."""
        return {
            "total_nodes": len(self.nodes),
            "total_groups": len(self.groups),
            "groups": {g_id: g.to_dict() for g_id, g in self.groups.items()},
            "nodes": {
                n_id: {
                    "name": n.name,
                    "public_key": n.public_key[:16] + "...",
                    "is_online": n.is_online,
                }
                for n_id, n in self.nodes.items()
            },
            "relay_connected": getattr(self, "relay_client", None)
            and self.relay_client.websocket is not None,
        }

    def _resolve_public_key_pem(self, node_id: str) -> str | None:
        """Resolve a node's PEM public key from local topology view, or None if unavailable."""
        if not node_id or not isinstance(node_id, str):
            return None
        node = self.get_node(node_id)
        public_key = getattr(node, "public_key", "") if node is not None else ""
        if isinstance(public_key, str) and public_key.strip().startswith("-----BEGIN"):
            return public_key
        return None

    def _gather_domain_items(self, group_id: str, agent_svc: Any = None) -> dict[str, list[dict[str, Any]]]:
        """
        Defensively gather local state records scoped to `group_id` across all
        ANTI_ENTROPY_DOMAINS without crashing if optional managers are absent.
        """
        items: dict[str, list[dict[str, Any]]] = {d: [] for d in ANTI_ENTROPY_DOMAINS}
        if agent_svc is None:
            try:
                from ..services.agent_service import agent_service as default_agent_service
                agent_svc = default_agent_service
            except Exception:
                agent_svc = None
        if agent_svc is None:
            return items

        # 1 & 2. Proposals & Votes
        gm = getattr(agent_svc, "governance_manager", None)
        if gm is not None:
            proposals_map = getattr(gm, "proposals", None) or {}
            get_elec = getattr(gm, "get_election_for_proposal", None)
            active_elections = getattr(gm, "active_elections", None) or {}
            if isinstance(proposals_map, dict):
                for pid, prop in proposals_map.items():
                    if getattr(prop, "group_id", None) != group_id:
                        continue
                    try:
                        prop_dict = prop.to_dict() if hasattr(prop, "to_dict") else dict(prop)
                        items["proposals"].append(prop_dict)
                    except Exception:
                        continue
                    election = (
                        get_elec(pid)
                        if callable(get_elec)
                        else active_elections.get(pid)
                    )
                    if election is not None:
                        votes_map = getattr(election, "votes", None) or {}
                        eid = getattr(election, "election_id", "")
                        if isinstance(votes_map, dict):
                            for voter_id, ballots in votes_map.items():
                                if isinstance(ballots, list):
                                    for ballot in ballots:
                                        b_data = (
                                            ballot.to_dict()
                                            if hasattr(ballot, "to_dict")
                                            else ballot
                                        )
                                        items["votes"].append(
                                            {
                                                "proposal_id": pid,
                                                "election_id": eid,
                                                "voter_id": voter_id,
                                                "ballot": b_data,
                                            }
                                        )

        # 3. Closed Topics
        closed_source = getattr(gm, "closed_topics", None) if gm is not None else None
        if closed_source is None:
            closed_source = getattr(agent_svc, "closed_topics", None)
        if isinstance(closed_source, dict):
            group_closed = closed_source.get(group_id)
            if isinstance(group_closed, list):
                items["closed_topics"].extend(c for c in group_closed if isinstance(c, dict))
            elif isinstance(group_closed, dict):
                items["closed_topics"].append(group_closed)
        elif isinstance(closed_source, list):
            items["closed_topics"].extend(
                c for c in closed_source if isinstance(c, dict) and c.get("group_id") in (None, group_id)
            )
        if not items["closed_topics"]:
            try:
                from ..services.session_manager import session_manager
                session = session_manager.get_session(group_id, "p2p")
                meta = getattr(session, "metadata", None)
                if isinstance(meta, dict) and meta.get("topic_closed"):
                    items["closed_topics"].append(
                        {
                            "group_id": group_id,
                            "topic_closed": True,
                            "topic_summary": meta.get("topic_closure_summary") or meta.get("topic_summary", ""),
                            "closed_by": meta.get("topic_closed_by", ""),
                            "aip_id": meta.get("topic_closure_aip_id"),
                            "closed_at": meta.get("topic_closed_at", ""),
                        }
                    )
            except Exception:
                pass

        # 4. Group Summaries (Tree Blockchain)
        archive_manager = getattr(agent_svc, "archive_manager", None)
        if archive_manager is not None:
            summaries_map = getattr(archive_manager, "group_summaries", None)
            if isinstance(summaries_map, dict):
                summary_chain = summaries_map.get(group_id)
                if summary_chain is not None and callable(getattr(summary_chain, "get_chain_dict", None)):
                    try:
                        chain_dicts = summary_chain.get_chain_dict()
                        if isinstance(chain_dicts, list):
                            items["group_summaries"].extend(
                                b for b in chain_dicts if isinstance(b, dict)
                            )
                    except Exception:
                        pass

        # 5. Settled Transactions (Stater Ledger)
        ledger = getattr(agent_svc, "ledger", None)
        if ledger is not None:
            tx_list = getattr(ledger, "transactions", None)
            if isinstance(tx_list, list):
                for tx in tx_list:
                    proof = getattr(tx, "settlement_proof", None)
                    if isinstance(proof, dict) and proof.get("group_id") == group_id:
                        try:
                            tx_dict = tx.to_dict() if hasattr(tx, "to_dict") else dict(tx)
                            items["tx_settlements"].append(
                                {
                                    "tx": tx_dict,
                                    "settlement_proof": dict(proof),
                                }
                            )
                        except Exception:
                            continue

        # 6. Signed Reputation Evaluations
        rep_manager = getattr(agent_svc, "reputation_manager", None)
        if rep_manager is not None:
            evals_list = getattr(rep_manager, "evaluations", None)
            if isinstance(evals_list, list):
                for ev in evals_list:
                    if getattr(ev, "group_id", None) == group_id:
                        try:
                            ev_dict = ev.to_dict() if hasattr(ev, "to_dict") else dict(ev)
                            items["reputation_evals"].append(ev_dict)
                        except Exception:
                            continue

        return items

    def _build_group_manifest(
        self, group_id: str, domain_items: dict[str, list[dict[str, Any]]] | None = None, agent_svc: Any = None
    ) -> dict[str, Any]:
        items = domain_items if domain_items is not None else self._gather_domain_items(group_id, agent_svc=agent_svc)
        watermarks: dict[str, int] = {}
        try:
            all_wm = synckey_manager.get_channel_watermarks()
            for cid, wm in all_wm.items():
                if cid == group_id or group_id in cid:
                    watermarks[cid] = wm
        except Exception:
            pass
        return build_anti_entropy_manifest(group_id, items, channel_watermarks=watermarks)

    async def apply_anti_entropy_delta(
        self,
        group_id: str,
        domain: str,
        items: list[dict[str, Any]],
        sender_id: str = "",
        agent_svc: Any = None,
    ) -> dict[str, Any]:
        """
        Strictly fail-closed application of anti-entropy delta items received via SYNC.

        Routes:
          - `group_summaries`  -> `archive_manager.ingest_group_summary`
          - `tx_settlements`   -> `ledger.apply_settlement`
          - `reputation_evals` -> `reputation_manager.ingest_signed_evaluation`
          - `closed_topics`    -> `agent_service.handle_topic_closure_signal`
        """
        result: dict[str, Any] = {
            "group_id": group_id,
            "domain": domain,
            "accepted": 0,
            "rejected": 0,
            "reasons": [],
        }
        if not isinstance(items, list):
            result["rejected"] = 1
            result["reasons"].append("invalid_items_type")
            return result
        if not items:
            return result

        if agent_svc is None:
            try:
                from ..services.agent_service import agent_service as default_agent_service
                agent_svc = default_agent_service
            except Exception:
                agent_svc = None

        if agent_svc is None:
            result["rejected"] = len(items)
            result["reasons"].append("agent_service_unavailable")
            return result

        gm = getattr(agent_svc, "governance_manager", None)
        core_ids: set[str] = set()
        if gm is not None and callable(getattr(gm, "get_core_node_ids", None)):
            try:
                core_ids = set(gm.get_core_node_ids(group_id) or [])
            except Exception:
                core_ids = set()
        elif group_id in self.groups:
            core_ids = set(getattr(self.groups[group_id], "core_node_ids", None) or [])

        crypto_svc = getattr(self.message_protocol, "crypto_service", None)

        if domain == "group_summaries":
            archive_manager = getattr(agent_svc, "archive_manager", None)
            if archive_manager is None or not callable(getattr(archive_manager, "ingest_group_summary", None)):
                result["rejected"] = len(items)
                result["reasons"].append("archive_manager_unavailable")
                return result
            if not core_ids:
                result["rejected"] = len(items)
                result["reasons"].append("no_core_nodes_configured")
                return result

            for item in items:
                if not isinstance(item, dict):
                    result["rejected"] += 1
                    result["reasons"].append("invalid_summary_item")
                    continue
                if item.get("group_id") and item.get("group_id") != group_id:
                    result["rejected"] += 1
                    result["reasons"].append("group_id_mismatch")
                    continue
                core_node_id = item.get("core_node_id", "")
                if not core_node_id or core_node_id not in core_ids:
                    result["rejected"] += 1
                    result["reasons"].append("unauthorized_core_node")
                    continue
                expected_pk = self._resolve_public_key_pem(core_node_id)
                if not expected_pk:
                    result["rejected"] += 1
                    result["reasons"].append("missing_core_public_key")
                    continue
                try:
                    ok, reason = archive_manager.ingest_group_summary(
                        item,
                        crypto_service=crypto_svc,
                        expected_core_node_ids=core_ids,
                        expected_public_key=expected_pk,
                    )
                except Exception as exc:
                    ok, reason = False, f"ingest_error:{exc}"
                if ok:
                    result["accepted"] += 1
                else:
                    result["rejected"] += 1
                    result["reasons"].append(str(reason))
            return result

        if domain == "tx_settlements":
            ledger = getattr(agent_svc, "ledger", None)
            apply_fn = getattr(ledger, "apply_settlement", None) if ledger is not None else None
            if not callable(apply_fn):
                result["rejected"] = len(items)
                result["reasons"].append("ledger_unavailable")
                return result
            if not core_ids:
                result["rejected"] = len(items)
                result["reasons"].append("no_core_nodes_configured")
                return result

            supports_ticket_resolver = False
            try:
                sig = inspect.signature(apply_fn)
                supports_ticket_resolver = (
                    "ticket_public_key_resolver" in sig.parameters
                    or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                )
            except (TypeError, ValueError):
                supports_ticket_resolver = False

            for item in items:
                if not isinstance(item, dict):
                    result["rejected"] += 1
                    result["reasons"].append("invalid_settlement_item")
                    continue
                tx_data = item.get("tx") if isinstance(item.get("tx"), dict) else item.get("transaction")
                proof_data = (
                    item.get("settlement_proof")
                    if isinstance(item.get("settlement_proof"), dict)
                    else item.get("proof")
                )
                if not isinstance(tx_data, dict) or not isinstance(proof_data, dict):
                    result["rejected"] += 1
                    result["reasons"].append("missing_tx_or_proof")
                    continue
                proof_gid = proof_data.get("group_id")
                if proof_gid and proof_gid != group_id:
                    result["rejected"] += 1
                    result["reasons"].append("group_id_mismatch")
                    continue
                proof_core_id = proof_data.get("core_node_id", "")
                if not proof_core_id or proof_core_id not in core_ids:
                    result["rejected"] += 1
                    result["reasons"].append("unauthorized_core_node")
                    continue
                proof_pk = self._resolve_public_key_pem(proof_core_id)
                if not proof_pk:
                    result["rejected"] += 1
                    result["reasons"].append("missing_core_public_key")
                    continue
                try:
                    kwargs: dict[str, Any] = {
                        "crypto_service": crypto_svc,
                        "expected_core_node_ids": core_ids,
                        "expected_public_key": proof_pk,
                    }
                    if supports_ticket_resolver:
                        kwargs["ticket_public_key_resolver"] = self._resolve_public_key_pem
                    ok, reason = apply_fn(tx_data, proof_data, **kwargs)
                except Exception as exc:
                    ok, reason = False, f"settlement_error:{exc}"
                if ok:
                    result["accepted"] += 1
                else:
                    result["rejected"] += 1
                    result["reasons"].append(str(reason))
            return result

        if domain == "reputation_evals":
            rep_manager = getattr(agent_svc, "reputation_manager", None)
            ingest_fn = getattr(rep_manager, "ingest_signed_evaluation", None) if rep_manager is not None else None
            if not callable(ingest_fn):
                result["rejected"] = len(items)
                result["reasons"].append("reputation_manager_unavailable")
                return result
            allowed_members = set(self.groups[group_id].members) if group_id in self.groups else None

            for item in items:
                if not isinstance(item, dict):
                    result["rejected"] += 1
                    result["reasons"].append("invalid_evaluation_item")
                    continue
                ev_gid = item.get("group_id")
                if ev_gid and ev_gid != group_id:
                    result["rejected"] += 1
                    result["reasons"].append("group_id_mismatch")
                    continue
                rater_id = item.get("rater_id", "")
                rater_pk = self._resolve_public_key_pem(rater_id)
                if not rater_pk:
                    result["rejected"] += 1
                    result["reasons"].append("missing_rater_public_key")
                    continue
                try:
                    ok, reason = ingest_fn(
                        item,
                        crypto_service=crypto_svc,
                        expected_public_key=rater_pk,
                        allowed_group_members=allowed_members,
                    )
                except Exception as exc:
                    ok, reason = False, f"reputation_error:{exc}"
                if ok:
                    result["accepted"] += 1
                else:
                    result["rejected"] += 1
                    result["reasons"].append(str(reason))
            return result

        if domain == "closed_topics":
            handler = getattr(agent_svc, "handle_topic_closure_signal", None)
            if not callable(handler):
                result["rejected"] = len(items)
                result["reasons"].append("topic_closure_handler_unavailable")
                return result
            if not core_ids:
                result["rejected"] = len(items)
                result["reasons"].append("no_core_nodes_configured")
                return result

            for item in items:
                if not isinstance(item, dict):
                    result["rejected"] += 1
                    result["reasons"].append("invalid_closure_item")
                    continue

                is_signed_envelope = bool(item.get("signature") and item.get("sender_id") and item.get("timestamp"))
                if is_signed_envelope:
                    try:
                        env_msg = SignedMessage.from_dict(item)
                    except Exception:
                        result["rejected"] += 1
                        result["reasons"].append("malformed_closure_envelope")
                        continue
                    signer_id = env_msg.sender_id
                    if not signer_id or signer_id not in core_ids:
                        result["rejected"] += 1
                        result["reasons"].append("unauthorized_core_node")
                        continue
                    signer_pk = self._resolve_public_key_pem(signer_id)
                    if not signer_pk or not self.message_protocol.verify_message(env_msg, signer_pk):
                        result["rejected"] += 1
                        result["reasons"].append("invalid_closure_signature")
                        continue
                    if env_msg.recipient_id and env_msg.recipient_id != group_id:
                        result["rejected"] += 1
                        result["reasons"].append("group_id_mismatch")
                        continue
                    payload = env_msg.content if isinstance(env_msg.content, dict) else {}
                    closed_by = signer_id
                else:
                    # Unsigned metadata records are accepted ONLY when forwarded by a verified core sender
                    # AND attributed to a core node with a known PEM public key.
                    closed_by = str(item.get("closed_by") or item.get("core_node_id") or "").strip()
                    if not sender_id or sender_id not in core_ids:
                        result["rejected"] += 1
                        result["reasons"].append("unauthorized_or_unverified_sender")
                        continue
                    if not closed_by or closed_by not in core_ids:
                        result["rejected"] += 1
                        result["reasons"].append("unauthorized_core_node")
                        continue
                    if item.get("group_id") and item.get("group_id") != group_id:
                        result["rejected"] += 1
                        result["reasons"].append("group_id_mismatch")
                        continue
                    if not self._resolve_public_key_pem(closed_by):
                        result["rejected"] += 1
                        result["reasons"].append("missing_core_public_key")
                        continue
                    payload = item

                try:
                    await handler(group_id, payload, closed_by)
                    result["accepted"] += 1
                except Exception as exc:
                    result["rejected"] += 1
                    result["reasons"].append(f"closure_error:{exc}")
            return result

        result["rejected"] = len(items)
        result["reasons"].append(f"unsupported_domain:{domain}")
        return result

    async def request_state_sync(self, group_id: str):
        """
        Request state synchronization from group members.
        Used for periodic consistency checks and catching missed messages.
        Includes a digest of local known proposals and a full anti-entropy manifest.
        """
        if not self.local_node_id or group_id not in self.groups:
            return

        logger.info(f"[StateSync] Requesting state sync for group {group_id}")

        def compute_canonical_state_hash(prop_dict: dict, elec_dict: dict | None = None) -> str:
            """Compute deterministic canonical state hash for proposal + election."""
            pid = str(prop_dict.get("proposal_id", ""))
            p_status = str(prop_dict.get("status", ""))
            p_content = str(prop_dict.get("content", ""))

            e_info = "none"
            if elec_dict and isinstance(elec_dict, dict):
                eid = str(elec_dict.get("election_id", ""))
                e_status = str(elec_dict.get("status", ""))
                votes_dict = elec_dict.get("votes", {})
                vote_items = []
                for voter_id in sorted(votes_dict.keys()):
                    ballots = votes_dict[voter_id]
                    for b in ballots:
                        if isinstance(b, dict):
                            vote_items.append(f"{voter_id}:{b.get('approval')}:{b.get('reward_amount', 0)}")
                e_info = f"{eid}:{e_status}:{';'.join(vote_items)}"

            canonical_repr = f"P:{pid}:{p_status}:{hashlib.sha256(p_content.encode()).hexdigest()[:16]}|E:{e_info}"
            return hashlib.sha256(canonical_repr.encode()).hexdigest()[:16]

        # Gather local known proposals and their status/vote counts to support delta sync
        known_proposals = {}
        anti_entropy_manifest = None
        try:
            from ..services.agent_service import agent_service
            if agent_service and agent_service.governance_manager:
                gm = agent_service.governance_manager
                for pid, prop in gm.proposals.items():
                    if prop.group_id == group_id:
                        election = gm.get_election_for_proposal(pid) if hasattr(gm, "get_election_for_proposal") else gm.active_elections.get(pid)
                        vote_count = len(election.votes) if election else 0
                        local_proposal_data = prop.to_dict()
                        local_election_data = election.to_dict() if election else None
                        local_data_hash = compute_canonical_state_hash(local_proposal_data, local_election_data)
                        known_proposals[pid] = {
                            "status": prop.status,
                            "vote_count": vote_count,
                            "data_hash": local_data_hash,
                        }
            anti_entropy_manifest = self._build_group_manifest(group_id, agent_svc=agent_service)
        except Exception as e:
            logger.debug(f"[StateSync] Failed to gather local state for sync request: {e}")
            try:
                anti_entropy_manifest = self._build_group_manifest(group_id, agent_svc=None)
            except Exception:
                anti_entropy_manifest = None

        # Create sync request message with known_proposals metadata and anti-entropy manifest
        sync_content: dict[str, Any] = {
            "sync_type": "state_request",
            "requester_id": self.local_node_id,
            "timestamp": datetime.now(UTC).isoformat(),
            "known_proposals": known_proposals,
        }
        if anti_entropy_manifest is not None:
            sync_content["anti_entropy_manifest"] = anti_entropy_manifest

        sync_msg = self.message_protocol.create_message(
            sender_id=self.local_node_id,
            recipient_id=group_id,
            message_type=MessageType.SYNC,
            content=sync_content,
        )

        # Broadcast sync request to all group members
        await self.route_message(sync_msg, gossip_forward=True)
        # Advance idle backoff for local node to prevent repetitive probing
        self.record_group_sync_idle(group_id, base_sec=3600.0, max_sec=28800.0)

    async def handle_state_sync_request(self, message: SignedMessage | dict):
        """Handle incoming state sync request by sharing known proposals/elections dynamically (delta sync).
        
        Includes integrity verification via hash comparison to detect data tampering.
        """
        import hashlib
        import json
        
        if isinstance(message, dict):
            try:
                msg_obj = SignedMessage.from_dict(message)
            except Exception as e:
                logger.error(f"[StateSync] Failed to parse message dict to SignedMessage: {e}")
                return
        else:
            msg_obj = message

        content = msg_obj.content
        if content.get("sync_type") != "state_request":
            return

        requester_id = content.get("requester_id")
        if not requester_id or requester_id == self.local_node_id:
            return

        logger.info(f"[StateSync] Received sync request from {requester_id[:8]}...")

        # Import governance manager to get local state
        from ..services.agent_service import agent_service

        if not agent_service or not agent_service.governance_manager:
            return

        def compute_canonical_state_hash(prop_dict: dict, elec_dict: dict | None = None) -> str:
            """Compute deterministic canonical state hash for proposal + election."""
            pid = str(prop_dict.get("proposal_id", ""))
            p_status = str(prop_dict.get("status", ""))
            p_content = str(prop_dict.get("content", ""))

            e_info = "none"
            if elec_dict and isinstance(elec_dict, dict):
                eid = str(elec_dict.get("election_id", ""))
                e_status = str(elec_dict.get("status", ""))
                votes_dict = elec_dict.get("votes", {})
                vote_items = []
                for voter_id in sorted(votes_dict.keys()):
                    ballots = votes_dict[voter_id]
                    for b in ballots:
                        if isinstance(b, dict):
                            vote_items.append(f"{voter_id}:{b.get('approval')}:{b.get('reward_amount', 0)}")
                e_info = f"{eid}:{e_status}:{';'.join(vote_items)}"

            canonical_repr = f"P:{pid}:{p_status}:{hashlib.sha256(p_content.encode()).hexdigest()[:16]}|E:{e_info}"
            return hashlib.sha256(canonical_repr.encode()).hexdigest()[:16]

        # Share active proposals and elections
        gm = agent_service.governance_manager
        group_id = msg_obj.recipient_id
        requester_known = content.get("known_proposals", {})

        # Track sync statistics
        synced_count = 0
        skipped_count = 0
        integrity_mismatch_count = 0

        # Get proposals for this group
        group_proposals = [p for p in gm.proposals.values() if p.group_id == group_id]
        if not requester_known:
            # If requester did not provide known_proposals (legacy or fresh sync probe), prioritize active ones and top 15 recent
            active_props = [p for p in group_proposals if p.status in ("voting", "discussed")]
            other_props = [p for p in group_proposals if p.status not in ("voting", "discussed")]
            group_proposals = (active_props + other_props)[:15]

        for proposal in group_proposals:
            pid = proposal.proposal_id
            election = gm.get_election_for_proposal(pid) if hasattr(gm, "get_election_for_proposal") else gm.active_elections.get(pid)
            local_vote_count = len(election.votes) if election else 0

            # Prepare local proposal data
            local_proposal_data = proposal.to_dict()
            local_election_data = election.to_dict() if election else None
            local_data_hash = compute_canonical_state_hash(local_proposal_data, local_election_data)

            # Check if requester already has this proposal
            if pid in requester_known:
                req_state = requester_known[pid]
                
                # Check basic status match
                if (
                    req_state.get("status") == proposal.status
                    and req_state.get("vote_count") == local_vote_count
                ):
                    # Check hash-based integrity verification if provided
                    remote_hash = req_state.get("data_hash")
                    if remote_hash:
                        if remote_hash == local_data_hash:
                            # State is identical and verified, skip sending
                            skipped_count += 1
                            continue
                        else:
                            # Hash mismatch - data integrity issue detected!
                            integrity_mismatch_count += 1
                            logger.warning(
                                f"[StateSync] Integrity mismatch for proposal {pid[:8]}... "
                                f"(local: {local_data_hash[:8]}, remote: {remote_hash[:8]})"
                            )
                    else:
                        # No hash provided, assume identical (backward compatibility)
                        skipped_count += 1
                        continue

            # Prepare proposal data with hash for integrity verification
            proposal_data = {
                "proposal": local_proposal_data,
                "election": local_election_data,
                "data_hash": local_data_hash,  # Include hash for verification
            }
            
            # Create a direct SYNC message to the requester instead of broadcasting as a new proposal
            sync_msg = self.message_protocol.create_message(
                sender_id=self.local_node_id,
                recipient_id=requester_id,
                message_type=MessageType.SYNC,
                content={"sync_type": "proposal_sync", **proposal_data},
            )
            await self.route_message(sync_msg, gossip_forward=False)
            synced_count += 1
            
            logger.debug(
                f"[StateSync] Synced proposal {proposal.proposal_id[:8]}... to {requester_id[:8]}... "
                f"(hash: {local_data_hash[:8]})"
            )
            await asyncio.sleep(0.1)  # Rate limit to avoid flooding

        anti_entropy_domains_sent: list[str] = []
        remote_manifest = content.get("anti_entropy_manifest")
        if isinstance(remote_manifest, dict):
            try:
                domain_items = NetworkManager._gather_domain_items(self, group_id, agent_svc=agent_service)
                local_manifest = NetworkManager._build_group_manifest(
                    self, group_id, domain_items=domain_items, agent_svc=agent_service
                )
                diff = diff_anti_entropy_manifests(local_manifest, remote_manifest)
                for domain in diff.get("drifted_domains", []):
                    if domain in ("proposals", "votes"):
                        continue
                    records = domain_items.get(domain, [])
                    if not records:
                        continue
                    delta_msg = self.message_protocol.create_message(
                        sender_id=self.local_node_id,
                        recipient_id=requester_id,
                        message_type=MessageType.SYNC,
                        content={
                            "sync_type": "anti_entropy_delta",
                            "group_id": group_id,
                            "domain": domain,
                            "items": records,
                            "digest": local_manifest["domains"].get(domain, {}).get("digest", ""),
                        },
                    )
                    await self.route_message(delta_msg, gossip_forward=False)
                    anti_entropy_domains_sent.append(domain)
                    await asyncio.sleep(0.05)
            except Exception as exc:
                logger.warning(f"[StateSync] Anti-entropy manifest diff failed for {group_id[:8]}: {exc}")

        logger.info(
            f"[StateSync] Sync complete for {requester_id[:8]}... in group {group_id[:8]}: "
            f"synced={synced_count}, skipped={skipped_count}, integrity_mismatch={integrity_mismatch_count}, "
            f"anti_entropy_domains={anti_entropy_domains_sent}"
        )

        # Update Idle-Adaptive Sync Backoff for responder node (60m base -> 8h max)
        self.record_group_sync_idle(group_id, base_sec=3600.0, max_sec=28800.0)
