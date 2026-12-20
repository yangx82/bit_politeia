import hashlib
import hmac
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc

try:
    import httpx
except ImportError:
    httpx = None

logger = logging.getLogger(__name__)


def _normalize_url(url: str) -> str:
    return url.strip().rstrip("/") if isinstance(url, str) else ""


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in urls:
        cleaned = _normalize_url(raw)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _compute_topology_checksum(topology: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(topology).encode("utf-8")).hexdigest()


def _cache_signable_payload(saved_at: str, topology: dict[str, Any], checksum: str) -> str:
    return _canonical_json(
        {
            "saved_at": saved_at,
            "topology": topology,
            "checksum": checksum,
        }
    )


def _is_pem_public_key(key: Any) -> bool:
    return isinstance(key, str) and key.strip().startswith("-----BEGIN")


@dataclass
class PeerAddress:
    node_id: str
    public_key: str
    ip_address: str
    port: int
    name: str | None = None
    last_seen: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: str = "ACTIVE"  # ACTIVE, PENDING

    @property
    def is_online(self) -> bool:
        """Check if the node has been seen in the last 5 minutes."""
        now = datetime.now(UTC)
        target_time = self.last_seen
        if target_time.tzinfo is None:
            target_time = target_time.replace(tzinfo=UTC)
        diff = (now - target_time).total_seconds()
        return diff < 300  # 5 minutes

    def to_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "public_key": self.public_key,
            "ip_address": self.ip_address,
            "port": self.port,
            "name": self.name,
            "last_seen": self.last_seen.isoformat(),
            "is_online": self.is_online,
            "status": self.status,
        }


@dataclass
class GroupInfo:
    group_id: str
    level: int
    member_count: int
    max_capacity: int
    parent_id: str | None = None
    name: str | None = None
    has_space: bool = False
    core_node_ids: list[str] = field(default_factory=list)
    node_rankings: list[str] = field(default_factory=list)  # Ordered list of IDs

    def to_dict(self) -> dict:
        return {
            "group_id": self.group_id,
            "level": self.level,
            "member_count": self.member_count,
            "max_capacity": self.max_capacity,
            "parent_id": self.parent_id,
            "name": self.name,
            "has_space": self.has_space,
            "core_node_ids": self.core_node_ids,
            "node_rankings": self.node_rankings,
        }


@dataclass
class NodeRegistration:
    node_id: str
    public_key: str
    ip_address: str
    port: int
    group_id: str | None = None
    name: str | None = None

    def to_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "public_key": self.public_key,
            "ip_address": self.ip_address,
            "port": self.port,
            "group_id": self.group_id,
            "name": self.name,
        }


class BootstrapClient:
    """
    Client for interacting with one or more P2P Bootstrap Servers (Cloud or Local LAN),
    with deterministic failover and checksum/signature-verified local peer cache.
    """

    def __init__(
        self,
        server_url: str = "http://localhost:8000",
        verify: bool = True,
        server_urls: list[str] | None = None,
        cache_path: str | Path | None = None,
        request_timeout: float = 15.0,
    ):
        primary = _normalize_url(server_url) or "http://localhost:8000"
        if server_urls is None:
            env_raw = os.getenv("AGENT_BOOTSTRAP_URLS", "")
            env_urls = [u for u in env_raw.split(",") if u.strip()] if env_raw else []
            combined = _dedupe_urls([primary, *env_urls])
        else:
            combined = _dedupe_urls(list(server_urls))
            if not combined:
                combined = [primary]

        self.server_urls: list[str] = combined
        self.server_url: str = self.server_urls[0]
        self.verify = verify
        self.request_timeout = float(request_timeout)

        if cache_path is None:
            backend_dir = Path(__file__).resolve().parents[2]
            self.cache_path = backend_dir / "data" / "peer_cache.json"
        else:
            self.cache_path = Path(cache_path)

        # httpx handles verify=False to disable SSL cert checking
        self.client = (
            httpx.AsyncClient(
                timeout=self.request_timeout, verify=verify, trust_env=False
            )
            if httpx
            else None
        )

    def get_server_urls(self) -> list[str]:
        """Return ordered list of configured bootstrap URLs."""
        return list(self.server_urls)

    def set_server_urls(self, urls: list[str]) -> list[str]:
        """Replace configured bootstrap URLs (deduped, order-preserving)."""
        deduped = _dedupe_urls(list(urls or []))
        if not deduped:
            return list(self.server_urls)
        self.server_urls = deduped
        self.server_url = self.server_urls[0]
        logger.info(f"BootstrapClient: Server URLs updated to {self.server_urls}")
        return list(self.server_urls)

    def add_fallback_url(self, url: str) -> list[str]:
        """Append a fallback bootstrap URL if not already configured."""
        cleaned = _normalize_url(url)
        if cleaned and cleaned not in self.server_urls:
            self.server_urls.append(cleaned)
            logger.info(f"BootstrapClient: Added fallback server URL {cleaned}")
        return list(self.server_urls)

    async def set_server_url(self, url: str):
        """Dynamically update the primary bootstrap server URL."""
        cleaned = _normalize_url(url)
        if cleaned:
            self.server_urls = _dedupe_urls([cleaned, *self.server_urls])
            self.server_url = self.server_urls[0]
            logger.info(f"BootstrapClient: Server URL updated to {self.server_url}")

    async def set_verify(self, verify: bool):
        """Update SSL verification setting and recreate client."""
        self.verify = verify
        if self.client is not None:
            await self.client.aclose()
        self.client = (
            httpx.AsyncClient(
                timeout=self.request_timeout, verify=verify, trust_env=False
            )
            if httpx
            else None
        )
        logger.info(f"BootstrapClient: SSL verification set to {verify}")

    def _ordered_candidates(self) -> list[str]:
        return _dedupe_urls([self.server_url, *self.server_urls])

    def _promote_server(self, url: str) -> None:
        cleaned = _normalize_url(url)
        if not cleaned or cleaned == self.server_url:
            return
        old = self.server_url
        self.server_urls = _dedupe_urls([cleaned, *self.server_urls])
        self.server_url = self.server_urls[0]
        logger.info(f"BootstrapClient: Promoted healthy bootstrap {cleaned} (was {old})")

    async def _request_with_failover(self, method: str, path: str, **kwargs):
        """
        Execute an HTTP request across configured bootstrap URLs in order.
        Promotes the first healthy server returning HTTP 200.
        Returns None safely if client is unavailable or all servers raise errors.
        """
        if self.client is None:
            logger.warning("BootstrapClient: HTTP client unavailable; skipping request.")
            return None

        norm_path = path if path.startswith("/") else f"/{path}"
        method_upper = method.upper()
        method_lower = method.lower()
        candidates = self._ordered_candidates()
        last_response = None

        for idx, base_url in enumerate(candidates):
            full_url = f"{base_url}{norm_path}"
            try:
                method_fn = getattr(self.client, method_lower, None)
                if callable(method_fn) and method_lower in ("get", "post", "put", "delete", "patch"):
                    resp = await method_fn(full_url, **kwargs)
                else:
                    resp = await self.client.request(method_upper, full_url, **kwargs)

                if resp.status_code == 200:
                    if idx > 0 or base_url != self.server_url:
                        self._promote_server(base_url)
                    return resp

                last_response = resp
                logger.warning(
                    f"BootstrapClient: {method_upper} {full_url} returned HTTP {resp.status_code}; trying next server"
                )
            except Exception as exc:
                logger.warning(
                    f"BootstrapClient: {method_upper} {full_url} failed ({type(exc).__name__}: {exc}); trying next server"
                )

        return last_response

    def save_peer_cache(
        self,
        topology: dict[str, Any],
        crypto_service=None,
        signer_public_key: str = "",
        path: str | Path | None = None,
    ) -> bool:
        """Atomically persist topology cache with canonical SHA-256 checksum and optional signature."""
        if not isinstance(topology, dict):
            logger.warning("BootstrapClient: Refusing to cache non-dict topology.")
            return False

        target_path = Path(path) if path is not None else self.cache_path
        tmp_path: str | None = None
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            saved_at = datetime.now(UTC).isoformat()
            checksum = _compute_topology_checksum(topology)

            envelope: dict[str, Any] = {
                "saved_at": saved_at,
                "topology": topology,
                "checksum": checksum,
            }

            if crypto_service is not None:
                sign_fn = getattr(crypto_service, "sign_message", None)
                if callable(sign_fn):
                    pub_key = signer_public_key
                    if not pub_key:
                        get_pk = getattr(crypto_service, "get_public_key_string", None)
                        if callable(get_pk):
                            pub_key = get_pk()
                    signable = _cache_signable_payload(saved_at, topology, checksum)
                    envelope["signer_public_key"] = pub_key or ""
                    envelope["signature"] = sign_fn(signable)

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target_path.parent),
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                json.dump(envelope, tmp_file, indent=2, sort_keys=True, default=str)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(tmp_path, target_path)
            tmp_path = None
            return True
        except Exception as exc:
            logger.warning(f"BootstrapClient: Failed to save peer cache to {target_path}: {exc}")
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            return False

    def load_peer_cache(
        self,
        crypto_service=None,
        expected_public_key: str | None = None,
        require_signature: bool = False,
        path: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """
        Load and strictly verify local topology cache.
        Always fails closed on corrupted JSON or SHA-256 checksum mismatch.
        Verifies signature when `require_signature=True` or when signature + `crypto_service` are provided.
        """
        target_path = Path(path) if path is not None else self.cache_path
        if not target_path.exists():
            return None

        try:
            with open(target_path, "r", encoding="utf-8") as f:
                envelope = json.load(f)
        except Exception as exc:
            logger.warning(f"BootstrapClient: Failed to read peer cache {target_path}: {exc}")
            return None

        if not isinstance(envelope, dict):
            logger.warning("BootstrapClient: Peer cache rejected (envelope is not a dict).")
            return None

        saved_at = envelope.get("saved_at")
        topology = envelope.get("topology")
        checksum = envelope.get("checksum")

        if (
            not isinstance(saved_at, str)
            or not saved_at.strip()
            or not isinstance(topology, dict)
            or not isinstance(checksum, str)
            or not checksum.strip()
        ):
            logger.warning("BootstrapClient: Peer cache rejected (missing required fields).")
            return None

        expected_checksum = _compute_topology_checksum(topology)
        if not hmac.compare_digest(checksum.strip(), expected_checksum):
            logger.warning("BootstrapClient: Peer cache rejected (checksum mismatch / tampered).")
            return None

        signature = envelope.get("signature")
        signer_public_key = envelope.get("signer_public_key")
        has_signature = isinstance(signature, str) and bool(signature.strip())
        must_verify_sig = require_signature or (has_signature and crypto_service is not None)

        if must_verify_sig:
            if not has_signature:
                logger.warning("BootstrapClient: Peer cache rejected (missing required signature).")
                return None
            if not _is_pem_public_key(signer_public_key):
                logger.warning("BootstrapClient: Peer cache rejected (invalid signer_public_key).")
                return None
            if expected_public_key is not None:
                if not _is_pem_public_key(expected_public_key):
                    logger.warning("BootstrapClient: Peer cache rejected (invalid expected_public_key).")
                    return None
                if signer_public_key.strip() != expected_public_key.strip():
                    logger.warning("BootstrapClient: Peer cache rejected (signer_public_key mismatch).")
                    return None

            verify_fn = getattr(crypto_service, "verify_signature", None)
            if not callable(verify_fn):
                logger.warning("BootstrapClient: Peer cache rejected (crypto_service unavailable).")
                return None

            signable = _cache_signable_payload(saved_at, topology, checksum)
            try:
                ok = verify_fn(signable, signature, signer_public_key)
            except Exception as exc:
                logger.warning(f"BootstrapClient: Peer cache signature verification error: {exc}")
                return None

            if ok is not True:
                logger.warning("BootstrapClient: Peer cache rejected (invalid signature).")
                return None
        elif expected_public_key is not None and has_signature:
            if (
                not _is_pem_public_key(expected_public_key)
                or not _is_pem_public_key(signer_public_key)
                or signer_public_key.strip() != expected_public_key.strip()
            ):
                logger.warning("BootstrapClient: Peer cache rejected (signer_public_key mismatch).")
                return None

        return topology

    async def get_joinable_groups(
        self, preferred_level: int = 1, my_node_id: str | None = None
    ) -> list[GroupInfo]:
        """Fetch topology and filter for joinable groups."""
        try:
            data = await self.get_network_topology(my_node_id=my_node_id)
            if not data:
                return []

            groups_data = data.get("groups", {})
            joinable = []
            for _gid, g_dict in groups_data.items():
                g_info = GroupInfo(
                    group_id=g_dict["group_id"],
                    level=g_dict["level"],
                    member_count=g_dict["member_count"],
                    max_capacity=g_dict["max_capacity"],
                    parent_id=g_dict.get("parent_id"),
                    name=g_dict.get("name"),
                    has_space=g_dict.get("has_space", True),
                    core_node_ids=g_dict.get("core_node_ids", []),
                    node_rankings=g_dict.get("node_rankings", []),
                )

                if g_info.level == preferred_level and g_info.has_space:
                    joinable.append(g_info)

            return joinable
        except Exception as e:
            logger.error(f"Bootstrap client error: {e}")
            return []

    async def register_node(self, registration: NodeRegistration) -> bool:
        """Register local node with server."""
        try:
            resp = await self._request_with_failover(
                "POST", "/register", json=registration.to_dict()
            )
            return resp is not None and resp.status_code == 200 and resp.json().get("success", False)
        except Exception as e:
            logger.error(f"Bootstrap registration error: {e}")
            return False

    async def request_join(self, group_id: str, node_id: str, reason: str = "") -> bool:
        """Submit a request to join a group."""
        try:
            payload = {"node_id": node_id, "reason": reason}
            resp = await self._request_with_failover(
                "POST", f"/groups/{group_id}/request", json=payload
            )
            return resp is not None and resp.status_code == 200 and resp.json().get("success", False)
        except Exception as e:
            logger.error(f"Error requesting join: {e}")
            return False

    async def get_pending_joins(self, group_id: str) -> list[dict]:
        """Fetch pending join requests for a group."""
        try:
            resp = await self._request_with_failover("GET", f"/groups/{group_id}/pending")
            if resp is not None and resp.status_code == 200:
                return resp.json().get("pending", [])
            return []
        except Exception as e:
            logger.error(f"Error fetching pending joins: {e}")
            return []

    async def approve_join(self, group_id: str, node_id: str, approver_id: str) -> bool:
        """Approve a pending join request."""
        try:
            payload = {"node_id": node_id, "approver_id": approver_id}
            resp = await self._request_with_failover(
                "POST", f"/groups/{group_id}/approve", json=payload
            )
            return resp is not None and resp.status_code == 200 and resp.json().get("success", False)
        except Exception as e:
            logger.error(f"Error approving join: {e}")
            return False

    async def set_group_rankings(
        self, group_id: str, rankings: list[str], requester_id: str
    ) -> bool:
        """Set the node rankings for a group (must be a core node)."""
        try:
            payload = {"rankings": rankings, "requester_id": requester_id}
            resp = await self._request_with_failover(
                "POST", f"/groups/{group_id}/rankings", json=payload
            )
            return resp is not None and resp.status_code == 200 and resp.json().get("success", False)
        except Exception as e:
            logger.error(f"Error setting group rankings: {e}")
            return False

    async def set_core_nodes(
        self, group_id: str, core_node_ids: list[str], requester_id: str
    ) -> bool:
        """Update core nodes for a group after election (must be a core node)."""
        try:
            payload = {"core_nodes": core_node_ids, "requester_id": requester_id}
            resp = await self._request_with_failover(
                "POST", f"/groups/{group_id}/core-nodes", json=payload
            )
            return resp is not None and resp.status_code == 200 and resp.json().get("success", False)
        except Exception as e:
            logger.error(f"Error setting core nodes: {e}")
            return False

    async def get_candidates(self, group_id: str) -> list[str]:
        """Fetch candidate suggestions for a core node election based on reputation."""
        try:
            resp = await self._request_with_failover("GET", f"/groups/{group_id}/candidates")
            if resp is not None and resp.status_code == 200:
                return resp.json().get("candidates", [])
            return []
        except Exception as e:
            logger.error(f"Error fetching candidates: {e}")
            return []

    async def get_network_topology(self, my_node_id: str | None = None) -> dict:
        """Fetch full network topology dictionary from server."""
        try:
            params = {"node_id": my_node_id} if my_node_id else {}
            resp = await self._request_with_failover("GET", "/topology", params=params)
            if resp is not None and resp.status_code == 200:
                return resp.json()
            return {}
        except Exception as e:
            logger.error(f"Bootstrap topology fetch error: {type(e).__name__}: {e}")
            return {}

    async def get_node_public_key(self, node_id: str) -> str | None:
        """Fetch public key for a specific node."""
        try:
            topo = await self.get_network_topology()
            nodes = topo.get("nodes", {})
            node_info = nodes.get(node_id)
            if node_info:
                return node_info.get("public_key")
            return None
        except Exception as e:
            logger.error(f"Bootstrap public key fetch error: {e}")
            return None

    async def get_community_rules(self) -> dict:
        """Fetch community rules."""
        try:
            resp = await self._request_with_failover("GET", "/rules")
            if resp is not None and resp.status_code == 200:
                return resp.json()
            return {}
        except Exception as e:
            logger.error(f"Bootstrap rules fetch error: {e}")
            return {}


# Global instance
bootstrap_client = BootstrapClient()

# Backward compatibility alias
LocalBootstrapSimulator = BootstrapClient
