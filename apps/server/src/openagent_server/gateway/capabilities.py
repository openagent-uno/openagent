"""Authenticated client-capability registry and dispatch protocol.

The Gateway owns this registry.  Each entry is an exact
``(device certificate pubkey, client instance id, generation)`` connection;
there is intentionally no "last device" lookup and no fallback to another
client or to a server MCP.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, NamedTuple

from openagent_core.core.execution_origin import TurnExecutionOrigin
from openagent_core.core.logging import elog
from openagent_core.contracts import ExecutionContext
from openagent_core.jobs import BackgroundJobs, JobEvent


CAPABILITY_PROTOCOL = "client-capabilities/1"
DEFAULT_CALL_TIMEOUT_S = 120.0
MAX_CALL_TIMEOUT_S = 600.0
# Extra time a foreground shell call gets beyond the shell's own ``timeout``,
# so the shell's timeout result arrives before the call deadline.
SHELL_TIMEOUT_MARGIN_S = 5.0
# Older hosts can omit the default from their catalog.
DEFAULT_SHELL_TIMEOUT_MS = 120_000
TOOL_CANCEL_SEND_TIMEOUT_S = 1.0
MAX_PENDING_CALLS_PER_CONNECTION = 64
CAPABILITY_HEARTBEAT_TIMEOUT_S = 90.0
MAX_ACTIVE_CAPABILITY_CONNECTIONS = 128
MAX_ACTIVE_CAPABILITY_CONNECTIONS_PER_DEVICE = 8
MAX_KNOWN_CLIENT_INSTANCES = 4096
MAX_KNOWN_CLIENT_INSTANCES_PER_DEVICE = 64
MAX_CAPABILITY_CATALOG_BYTES = 1024 * 1024
MAX_CAPABILITY_SERVERS = 128
MAX_CAPABILITY_TOOLS = 4096
MAX_TOOLS_PER_CAPABILITY_SERVER = 1024
MAX_CAPABILITY_NAME_LENGTH = 200
MAX_CAPABILITY_DESCRIPTION_LENGTH = 64 * 1024
MAX_CAPABILITY_INSTRUCTIONS_LENGTH = 128 * 1024
MAX_ARTIFACT_BYTES_PER_CALL = 64 * 1024 * 1024
MAX_ARTIFACT_BYTES_PER_CONNECTION = 128 * 1024 * 1024
MAX_ARTIFACT_BYTES_PER_DEVICE = 256 * 1024 * 1024
MAX_ARTIFACT_BYTES_GLOBAL = 512 * 1024 * 1024
MAX_ARTIFACT_CHUNK_BYTES = 1024 * 1024
MAX_ARTIFACT_TRANSFERS_PER_CALL = 64
MAX_ARTIFACT_REFERENCES_PER_CALL = 64
MAX_ARTIFACT_RESULT_NODES = 100_000
MAX_ARTIFACT_MIME_LENGTH = 255
CLIENT_SHELL_RECONNECT_GRACE_S = 300.0
# How long a running turn keeps an exact device origin's capability leases
# after that origin's transport drops, waiting for the same origin to return.
CLIENT_ORIGIN_RECONNECT_GRACE_S = 300.0
MAX_DETACHED_SHELL_HOSTS = 256
MAX_DETACHED_CATALOGS = 32
MAX_DETACHED_SHELLS = 4096


class ClientCapabilityError(RuntimeError):
    """Typed client-host failure; ``code`` is stable on the public wire."""

    def __init__(self, code: str, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.data is not None:
            out["data"] = self.data
        return out


def _normalise_canonical_json(value: Any) -> Any:
    """Normalise JSON values before hashing across Python/JavaScript hops.

    JavaScript parses both ``1`` and ``1.0`` as the same Number and serialises
    ``-0.0`` as ``0``. Without this pass the Python server could hash different
    bytes from the local broker after an Electron JSON parse/stringify cycle.
    """

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("tool arguments cannot contain NaN or Infinity")
        if value == 0.0:
            return 0
        if value.is_integer():
            return int(value)
        return value
    if isinstance(value, list):
        return [_normalise_canonical_json(item) for item in value]
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("tool argument object keys must be strings")
        return {
            key: _normalise_canonical_json(item)
            for key, item in value.items()
        }
    raise ValueError(
        f"tool arguments must be JSON values, got {type(value).__name__}",
    )


def _canonical_json_sha256(value: Any) -> str:
    payload = json.dumps(
        _normalise_canonical_json(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _normalise_tools(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list):
        raise ClientCapabilityError("INVALID_CATALOG", "tools must be a list")
    if len(raw) > MAX_TOOLS_PER_CAPABILITY_SERVER:
        raise ClientCapabilityError(
            "CATALOG_QUOTA",
            "tool count exceeds the per-server catalog limit",
        )
    tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ClientCapabilityError("INVALID_CATALOG", "each tool must be an object")
        name = str(item.get("name") or "").strip()
        if not name or len(name) > MAX_CAPABILITY_NAME_LENGTH or name in seen:
            raise ClientCapabilityError(
                "INVALID_CATALOG",
                f"tool name is empty, too long, or duplicated: {name!r}",
            )
        seen.add(name)
        schema = item.get("input_schema", item.get("inputSchema", {}))
        if schema is None:
            schema = {}
        if not isinstance(schema, dict):
            raise ClientCapabilityError(
                "INVALID_CATALOG", f"input_schema for {name!r} must be an object",
            )
        raw_classification = item.get("classification")
        if raw_classification is None:
            # A client that omits safety metadata is treated conservatively:
            # after dispatch we cannot assume retrying it is safe.
            classification = "mutating"
        else:
            classification = str(raw_classification).strip().lower().replace("-", "_")
            if classification == "readonly":
                classification = "read_only"
            if classification not in {"read_only", "idempotent", "mutating"}:
                raise ClientCapabilityError(
                    "INVALID_CATALOG",
                    f"unsupported classification for {name!r}: {raw_classification!r}",
                )
        description = str(item.get("description") or "")
        if len(description) > MAX_CAPABILITY_DESCRIPTION_LENGTH:
            raise ClientCapabilityError(
                "CATALOG_QUOTA", f"description for {name!r} exceeds the limit",
            )
        normalised = {
            "name": name,
            "description": description,
            "input_schema": schema,
            "classification": classification,
            "classification_by_argument": _normalise_classification_rules(
                item.get("classification_by_argument"),
                tool_name=name,
            ),
        }
        metadata = item.get("_meta") or {}
        if not isinstance(metadata, dict) or len(json.dumps(metadata, allow_nan=False).encode()) > 65536:
            raise ClientCapabilityError("INVALID_CATALOG", "Tool presentation metadata exceeds its bound")
        if metadata: normalised["_meta"] = metadata
        tools.append(normalised)
    return tuple(tools)


def _normalise_classification_rules(
    raw: Any,
    *,
    tool_name: str,
) -> dict[str, dict[str, str]]:
    """Validate invocation-specific safety metadata from the host manifest.

    Some canonical MCPs multiplex reads and mutations behind an ``action``
    argument. The base classification remains the conservative fallback; a
    rule may only select one of the three protocol classifications for an
    exact string value.
    """

    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ClientCapabilityError(
            "INVALID_CATALOG",
            f"classification_by_argument for {tool_name!r} must be an object",
        )
    rules: dict[str, dict[str, str]] = {}
    for argument, raw_options in raw.items():
        if (
            not isinstance(argument, str)
            or not argument
            or len(argument) > MAX_CAPABILITY_NAME_LENGTH
            or not isinstance(raw_options, dict)
        ):
            raise ClientCapabilityError(
                "INVALID_CATALOG",
                f"invalid classification rule for {tool_name!r}",
            )
        options: dict[str, str] = {}
        for option, raw_classification in raw_options.items():
            if (
                not isinstance(option, str)
                or not option
                or len(option) > MAX_CAPABILITY_NAME_LENGTH
            ):
                raise ClientCapabilityError(
                    "INVALID_CATALOG",
                    f"invalid classification option for {tool_name!r}",
                )
            classification = (
                str(raw_classification).strip().lower().replace("-", "_")
            )
            if classification == "readonly":
                classification = "read_only"
            if classification not in {"read_only", "idempotent", "mutating"}:
                raise ClientCapabilityError(
                    "INVALID_CATALOG",
                    f"unsupported classification rule for {tool_name!r}: "
                    f"{raw_classification!r}",
                )
            options[option] = classification
        rules[argument] = options
    return rules


def _classification_for_arguments(
    tool_manifest: dict[str, Any],
    args: dict[str, Any],
) -> str:
    classification = str(tool_manifest.get("classification") or "mutating")
    matches: list[str] = []
    for argument, options in (
        tool_manifest.get("classification_by_argument") or {}
    ).items():
        value = args.get(argument)
        if isinstance(value, str):
            matched = options.get(value)
            if matched is not None:
                matches.append(matched)
    if not matches:
        return classification
    risk = {"read_only": 0, "idempotent": 1, "mutating": 2}
    return max(matches, key=risk.__getitem__)


def _desktop_arguments(
    manifest: dict[str, Any], args: dict[str, Any],
) -> dict[str, Any]:
    schema = manifest["input_schema"]
    properties = schema.get("properties")
    action_schema = properties.get("action") if isinstance(properties, dict) else None
    if not isinstance(action_schema, dict):
        return args

    # The native sidecar describes actions through a local const union. Older
    # catalog snapshots use an inline enum. Do not follow arbitrary refs.
    choices = action_schema.get("enum")
    if action_schema.get("$ref") == "#/$defs/Action":
        definitions = schema.get("$defs")
        definition = definitions.get("Action") if isinstance(definitions, dict) else None
        variants = definition.get("oneOf") if isinstance(definition, dict) else None
        choices = [item.get("const") for item in variants if isinstance(item, dict)] if isinstance(variants, list) else None
    if not isinstance(choices, list) or "get_screenshot" not in choices:
        return args

    action = args.get("action")
    if isinstance(action, str) and action in choices:
        return args
    if action == "screenshot":
        canonical = {**args, "action": "get_screenshot"}
        if _classification_for_arguments(manifest, canonical) == "read_only":
            return canonical
    raise ClientCapabilityError(
        "INVALID_ARGUMENTS",
        "Unsupported desktop action. Use the exact action from the tool schema, "
        "such as get_screenshot for a screenshot.",
    )


def normalise_catalog(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate a client catalog and return it keyed by MCP server name."""

    if not isinstance(raw, list):
        raise ClientCapabilityError("INVALID_CATALOG", "servers must be a list")
    try:
        encoded_size = len(json.dumps(
            raw,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8"))
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ClientCapabilityError(
            "INVALID_CATALOG", "catalog must contain only finite JSON values",
        ) from exc
    if encoded_size > MAX_CAPABILITY_CATALOG_BYTES:
        raise ClientCapabilityError(
            "CATALOG_QUOTA", "catalog exceeds the encoded-size limit",
        )
    if len(raw) > MAX_CAPABILITY_SERVERS:
        raise ClientCapabilityError(
            "CATALOG_QUOTA", "server count exceeds the catalog limit",
        )
    servers: dict[str, dict[str, Any]] = {}
    tool_count = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ClientCapabilityError("INVALID_CATALOG", "each server must be an object")
        name = str(item.get("name") or item.get("id") or "").strip()
        if (
            not name
            or len(name) > MAX_CAPABILITY_NAME_LENGTH
            or name in servers
            or ":" in name
        ):
            raise ClientCapabilityError(
                "INVALID_CATALOG", f"server name is empty, duplicated, or contains ':': {name!r}",
            )
        version = str(item.get("version") or "")
        instructions = str(item.get("instructions") or "")
        if len(version) > MAX_CAPABILITY_NAME_LENGTH:
            raise ClientCapabilityError(
                "CATALOG_QUOTA", f"version for {name!r} exceeds the limit",
            )
        if len(instructions) > MAX_CAPABILITY_INSTRUCTIONS_LENGTH:
            raise ClientCapabilityError(
                "CATALOG_QUOTA", f"instructions for {name!r} exceed the limit",
            )
        tools = _normalise_tools(item.get("tools") or [])
        tool_count += len(tools)
        if tool_count > MAX_CAPABILITY_TOOLS:
            raise ClientCapabilityError(
                "CATALOG_QUOTA", "total tool count exceeds the catalog limit",
            )
        resource_protocol = item.get("resource_protocol")
        if resource_protocol not in {None, "mcp-app-resources/1"}:
            raise ClientCapabilityError("INVALID_CATALOG", "Unsupported resource transport protocol")
        servers[name] = {
            "name": name,
            "version": version,
            "instructions": instructions,
            "tools": tools,
            **({"resource_protocol": resource_protocol} if resource_protocol else {}),
        }
    return servers


@dataclass
class _PendingCall:
    future: asyncio.Future[Any]
    generation: int
    arguments_sha256: str
    server_name: str
    tool_name: str
    session_id: str | None
    classification: str
    dispatch_started: bool = False
    determinate_response_received: bool = False
    background_requested: bool = False
    context_key: str | None = None
    source_id: str | None = None
    artifacts: dict[str, "_ArtifactBuffer"] = field(default_factory=dict)

    @property
    def result_may_be_indeterminate(self) -> bool:
        return self.dispatch_started and self.classification == "mutating"


class _HostIdentity(NamedTuple):
    device_id: str
    instance_id: str
    generation: int
    auth_epoch: int
    account_id: str
    network_id: str | None
    owner_handle: str
    owner_kind: str

    @property
    def origin_key(self) -> tuple[str, str, int, int]:
        return self.device_id, self.instance_id, self.generation, self.auth_epoch


@dataclass
class _ClientShellBinding:
    """Trusted correlation for one client-local background shell.

    ``session_id`` and ``client_host`` originate from the server-side tool
    call. They are never accepted from a later event frame.
    """

    client_shell_id: str
    internal_shell_id: str
    session_id: str
    client_host: _HostIdentity
    context_key: str
    source_id: str
    completed: bool = False


@dataclass
class _DetachedClientShells:
    disconnected_at: float
    bindings: dict[str, _ClientShellBinding]


@dataclass(frozen=True)
class _DetachedCatalog:
    host_identity: _HostIdentity
    catalog: dict[str, dict[str, Any]]
    expires_at: float


@dataclass
class _ArtifactBuffer:
    transfer_id: str
    mime_type: str
    expected_size: int
    expected_sha256: str
    next_seq: int = 0
    data: bytearray = field(default_factory=bytearray)
    complete: bool = False

    def materialise(self) -> dict[str, Any]:
        digest = hashlib.sha256(self.data).hexdigest()
        return {
            "type": "blob",
            "data": base64.b64encode(bytes(self.data)).decode("ascii"),
            "mimeType": self.mime_type or "application/octet-stream",
            "size": len(self.data),
            "sha256": digest,
            "location": "client",
        }


@dataclass
class CapabilityConnection:
    device_id: str
    account_id: str
    client_instance_id: str
    generation: int
    device_label: str
    ws: Any
    send_json: Callable[[Any, dict[str, Any]], Awaitable[bool]]
    catalog: dict[str, dict[str, Any]]
    media_protocols: tuple[str, ...] = ()
    platform: str = "unknown"
    media: dict[str, asyncio.Queue] = field(default_factory=dict)
    owner_handle: str = ""
    owner_kind: str = "user"
    network_id: str | None = None
    # Snapshot from NetworkAuthState.  A disconnect advances the epoch before
    # its async close callback, making late WebSocket registration detectable.
    auth_epoch: int = 0
    ready: bool = True
    connected_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    pending: dict[str, _PendingCall] = field(default_factory=dict)
    client_shells: dict[str, _ClientShellBinding] = field(default_factory=dict)

    @property
    def host_identity(self) -> _HostIdentity:
        return _HostIdentity(self.device_id, self.client_instance_id, self.generation, self.auth_epoch,
                             self.account_id, self.network_id, self.owner_handle, self.owner_kind)

    def origin(self, registry: "CapabilityRegistry") -> TurnExecutionOrigin:
        return TurnExecutionOrigin(
            device_id=self.device_id,
            client_instance_id=self.client_instance_id,
            generation=self.generation,
            device_label=self.device_label,
            platform=self.platform,
            registry=registry,
            auth_epoch=self.auth_epoch,
        )


class CapabilityRegistry:
    """Live client hosts plus exact-target dispatch and result correlation."""

    def __init__(self, *, background_jobs: BackgroundJobs | None = None) -> None:
        self.background_jobs = background_jobs
        self._connections: dict[tuple[str, str], CapabilityConnection] = {}
        # Highest generation ever accepted for an exact instance during this
        # Gateway lifetime. Disconnecting a newer socket must not let an old
        # delayed hello roll the instance back.
        self._generation_floor: dict[tuple[str, str], int] = {}
        # Highest authorization epoch that invalidated a device. A fresh
        # authenticated connection after a reversible suspension may register
        # at the same epoch; a request authenticated before it is rejected.
        self._device_block_epoch: dict[str, int] = {}
        # A normal capability-WebSocket reconnect happens after the old
        # handler's unregister finally block. Keep only exact-host shell
        # correlation for a short bounded grace period so a surviving local
        # broker can replay completion events without moving work elsewhere.
        self._detached_shells: dict[
            _HostIdentity, _DetachedClientShells
        ] = {}
        self._detached_catalogs: dict[tuple[str, str], _DetachedCatalog] = {}
        self._offline_waiters: dict[_HostIdentity, int] = {}
        self._lock = asyncio.Lock()
        # Replaced (rather than merely cleared) on every registry mutation so
        # exact-host retry waiters cannot miss a reconnect edge.
        self._connection_changed = asyncio.Event()

    def _signal_connection_changed(self) -> None:
        previous = self._connection_changed
        self._connection_changed = asyncio.Event()
        previous.set()

    def connection(
        self, device_id: str, client_instance_id: str,
    ) -> CapabilityConnection | None:
        conn = self._connections.get((device_id, client_instance_id))
        return conn if conn is not None and conn.ready and not getattr(conn.ws, "closed", False) else None

    def activate(self, conn: CapabilityConnection) -> bool:
        """Publish a WebSocket only after its registration ACK is written."""
        key = (conn.device_id, conn.client_instance_id)
        if (self._connections.get(key) is not conn or getattr(conn.ws, "closed", False)
                or conn.auth_epoch < self._device_block_epoch.get(conn.device_id, -1)):
            return False
        conn.ready = True
        conn.last_seen_at = time.time()
        self._detached_catalogs.pop(key, None)
        self._signal_connection_changed()
        return True

    def origin_for(
        self, device_id: str, client_instance_id: str | None,
    ) -> TurnExecutionOrigin | None:
        """Resolve the exact advertised instance; never choose a fallback."""

        if not client_instance_id:
            return None
        conn = self.connection(device_id, client_instance_id)
        return conn.origin(self) if conn is not None else None

    def device_block_epoch(self, device_id: str) -> int:
        """Authorization epoch below which ``device_id`` may never register."""
        return self._device_block_epoch.get(device_id, -1)

    def origin_status(self, conn: CapabilityConnection) -> str:
        """How a closing connection's exact origin may continue.

        ``"live"``: the same device, instance, generation and authorization
        epoch is already registered on another socket.
        ``"reconnectable"``: only the transport was lost; that same exact
        origin may still register again.
        ``"ended"``: the device was revoked or the instance moved to a newer
        generation or authorization; this origin can never return.
        """
        if conn.auth_epoch < self._device_block_epoch.get(conn.device_id, -1):
            return "ended"
        key = (conn.device_id, conn.client_instance_id)
        if self._generation_floor.get(key, 0) > conn.generation:
            return "ended"
        current = self._connections.get(key)
        if current is not None and current is not conn:
            if current.host_identity == conn.host_identity:
                return "live"
            return "ended"
        return "reconnectable"

    def owned_connections(self, identity) -> tuple[CapabilityConnection, ...]:
        """Only certificate-owned, consented and live devices of this human."""
        if identity.auth_kind != "device_cert" or identity.principal_type != "user":
            return ()
        return self.connections_for_owner(identity.tenant_id, identity.handle)

    def connections_for_owner(self, tenant_id: str, handle: str) -> tuple[CapabilityConnection, ...]:
        """Host-authorized owner lookup; callers must validate ingress and policy.

        No certificate or channel identity is manufactured by this lookup.
        Each destination retains its original certificate, consent and epoch.
        """
        return tuple(conn for conn in self._connections.values()
                     if conn.network_id == tenant_id
                     and conn.owner_handle == handle
                     and conn.owner_kind == "user"
                     and conn.ready
                     and not getattr(conn.ws, "closed", False)
                     and time.time() - conn.last_seen_at < CAPABILITY_HEARTBEAT_TIMEOUT_S)

    async def register(
        self,
        *,
        device_id: str,
        account_id: str,
        client_instance_id: str,
        generation: int,
        device_label: str,
        ws: Any,
        send_json: Callable[[Any, dict[str, Any]], Awaitable[bool]],
        servers: Any,
        network_id: str | None = None,
        auth_epoch: int = 0,
        auth_epoch_reader: Callable[[], int] | None = None,
        media_protocols: Any = None,
        platform: str = "unknown",
        owner_handle: str = "",
        owner_kind: str = "user",
        ready: bool = True,
    ) -> CapabilityConnection:
        client_instance_id = str(client_instance_id or "").strip()
        device_label = str(device_label or "").strip() or "Client device"
        if not client_instance_id or len(client_instance_id) > 200:
            raise ClientCapabilityError(
                "INVALID_HELLO", "client_instance_id is required (max 200 characters)",
            )
        try:
            generation = int(generation)
        except (TypeError, ValueError):
            generation = 0
        if generation < 1:
            raise ClientCapabilityError("INVALID_HELLO", "generation must be >= 1")
        try:
            auth_epoch = int(auth_epoch)
        except (TypeError, ValueError):
            auth_epoch = -1
        if auth_epoch < 0:
            raise ClientCapabilityError("INVALID_HELLO", "auth_epoch must be non-negative")
        catalog = normalise_catalog(servers)
        if media_protocols not in (None, [], ["openagent-video/1"]):
            raise ClientCapabilityError("INVALID_HELLO", "Unsupported live media protocol")
        if media_protocols:
            for server in catalog.values():
                for tool in server["tools"]:
                    if server["name"] == "computer-control" and tool["name"] == "computer":
                        tool["_meta"] = {**tool.get("_meta", {}), "openagent/liveMedia": "openagent-video/1"}
        conn = CapabilityConnection(
            media_protocols=tuple(media_protocols or ()),
            owner_handle=owner_handle,
            owner_kind=owner_kind,
            device_id=device_id,
            account_id=str(account_id or ""),
            client_instance_id=client_instance_id,
            generation=generation,
            device_label=device_label[:200],
            platform=platform if platform in ("darwin", "macos", "win32", "windows", "linux") else "unknown",
            ws=ws,
            send_json=send_json,
            catalog=catalog,
            network_id=(
                str(network_id).strip() if network_id is not None else None
            ),
            auth_epoch=auth_epoch,
            ready=ready,
        )
        key = (device_id, client_instance_id)
        detached_to_restore: _DetachedClientShells | None = None
        detached_to_orphan: list[_DetachedClientShells] = []
        async with self._lock:
            current_auth_epoch = (
                auth_epoch_reader() if auth_epoch_reader is not None else auth_epoch
            )
            blocked_epoch = self._device_block_epoch.get(device_id, -1)
            if current_auth_epoch != auth_epoch or auth_epoch < blocked_epoch:
                raise ClientCapabilityError(
                    "CLIENT_REVOKED",
                    "device authorization changed before capability registration",
                    {"retryable": False},
                )
            old = self._connections.get(key)
            snapshot = self._detached_catalogs.get(key)
            established_host = snapshot.host_identity if snapshot is not None else None
            if old is not None:
                established_host = old.host_identity
            host_identity = conn.host_identity
            if (established_host is not None and established_host.origin_key == host_identity.origin_key
                    and established_host != host_identity):
                raise ClientCapabilityError(
                    "CLIENT_REVOKED", "The same client origin cannot change its authenticated scope",
                    {"retryable": False},
                )
            generation_floor = self._generation_floor.get(key, 0)
            if key not in self._generation_floor:
                if len(self._generation_floor) >= MAX_KNOWN_CLIENT_INSTANCES:
                    raise ClientCapabilityError(
                        "CLIENT_INSTANCE_QUOTA",
                        "gateway client-instance history limit reached",
                    )
                known_for_device = sum(
                    1 for known_device, _ in self._generation_floor
                    if known_device == device_id
                )
                if known_for_device >= MAX_KNOWN_CLIENT_INSTANCES_PER_DEVICE:
                    raise ClientCapabilityError(
                        "CLIENT_INSTANCE_QUOTA",
                        "device client-instance history limit reached",
                    )
            if old is None:
                if len(self._connections) >= MAX_ACTIVE_CAPABILITY_CONNECTIONS:
                    raise ClientCapabilityError(
                        "CAPABILITY_CONNECTION_QUOTA",
                        "gateway capability connection limit reached",
                    )
                active_for_device = sum(
                    1 for registered_device, _ in self._connections
                    if registered_device == device_id
                )
                if active_for_device >= MAX_ACTIVE_CAPABILITY_CONNECTIONS_PER_DEVICE:
                    raise ClientCapabilityError(
                        "CAPABILITY_CONNECTION_QUOTA",
                        "device capability connection limit reached",
                    )
            if generation < generation_floor:
                raise ClientCapabilityError(
                    "STALE_GENERATION",
                    f"generation {generation} is older than accepted generation "
                    f"{generation_floor}",
                )
            now = time.time()
            exact_detached_key = host_identity
            candidate_detached = self._detached_shells.pop(
                exact_detached_key, None,
            )
            if candidate_detached is not None:
                if (
                    now - candidate_detached.disconnected_at
                    <= CLIENT_SHELL_RECONNECT_GRACE_S
                ):
                    detached_to_restore = candidate_detached
                else:
                    detached_to_orphan.append(candidate_detached)
            # A different generation, authority or scope never inherits shell correlation.
            for detached_key, detached in list(self._detached_shells.items()):
                if detached_key[:2] == key and detached_key != exact_detached_key:
                    self._detached_shells.pop(detached_key, None)
                    detached_to_orphan.append(detached)
            if not ready and old is not None and old.host_identity == conn.host_identity:
                self._remember_detached_catalog(old)
            snapshot = self._detached_catalogs.get(key)
            if snapshot is not None and (ready or snapshot.host_identity != exact_detached_key):
                self._detached_catalogs.pop(key, None)
            self._connections[key] = conn
            self._generation_floor[key] = max(generation_floor, generation)
        if detached_to_restore is not None:
            conn.client_shells.update(detached_to_restore.bindings)
        for detached in detached_to_orphan:
            self._orphan_shell_bindings(
                detached.bindings.values(), signal="CLIENT_REPLACED",
            )
        self._signal_connection_changed()
        if old is not None and old is not conn:
            # A duplicate socket for the same exact generation can be a clean
            # transport reconnect while the local single-instance broker (and
            # its background processes) kept running. Preserve correlation in
            # that one case. A new generation is a new execution host.
            if old.host_identity == conn.host_identity:
                conn.client_shells.update(old.client_shells)
                old.client_shells.clear()
            else:
                self._orphan_client_shells(old, signal="CLIENT_REPLACED")
            self._fail_pending(old, "CLIENT_REPLACED", "capability host was replaced")
            if old.ws is not ws and not getattr(old.ws, "closed", False):
                try:
                    async with asyncio.timeout(2.0):
                        await old.ws.close(code=4001, message=b"capability host replaced")
                except Exception:
                    pass
        return conn

    async def update_catalog(
        self, conn: CapabilityConnection, *, generation: int, servers: Any,
    ) -> bool:
        if int(generation or 0) != conn.generation:
            raise ClientCapabilityError("STALE_GENERATION", "catalog generation does not match connection")
        catalog = normalise_catalog(servers)
        if conn.media_protocols:
            for server in catalog.values():
                for tool in server["tools"]:
                    if server["name"] == "computer-control" and tool["name"] == "computer":
                        tool["_meta"] = {**tool.get("_meta", {}), "openagent/liveMedia": "openagent-video/1"}
        key = (conn.device_id, conn.client_instance_id)
        async with self._lock:
            if self._connections.get(key) is not conn:
                raise ClientCapabilityError(
                    "CLIENT_OFFLINE", "capability connection is no longer current",
                )
            if self._device_block_epoch.get(conn.device_id, -1) > conn.auth_epoch:
                raise ClientCapabilityError(
                    "CLIENT_REVOKED", "device authorization was revoked",
                    {"retryable": False},
                )
            changed = conn.catalog != catalog
            conn.catalog = catalog
            # Catalog mutation is not a liveness proof. Only the authenticated
            # heartbeat (which rechecks the live roster) and correlated tool
            # traffic may refresh ``last_seen_at``; otherwise a suspended host
            # could spam catalog_update forever to evade the heartbeat reaper.
            return changed

    async def unregister(
        self,
        conn: CapabilityConnection,
        *,
        error_code: str = "CLIENT_OFFLINE",
        error_message: str = "client capability host disconnected",
    ) -> None:
        key = (conn.device_id, conn.client_instance_id)
        removed = False
        async with self._lock:
            if self._connections.get(key) is conn:
                if error_code == "CLIENT_OFFLINE":
                    self._remember_detached_catalog(conn)
                self._connections.pop(key, None)
                removed = True
                self._detach_shells_locked(conn)
        if removed:
            self._signal_connection_changed()
        self._fail_pending(conn, error_code, error_message)

    async def close_device(
        self,
        device_id: str,
        *,
        reason: str = "device revoked",
        revocation_epoch: int | None = None,
    ) -> None:
        """Immediately revoke every capability instance owned by a device."""

        detached: list[_DetachedClientShells] = []
        async with self._lock:
            previous_block = self._device_block_epoch.get(device_id, -1)
            if revocation_epoch is None:
                block_epoch = max(1, previous_block + 1)
                current_epochs = [
                    conn.auth_epoch for (registered_device, _), conn
                    in self._connections.items()
                    if registered_device == device_id
                ]
                current_epochs.extend(snapshot.host_identity.auth_epoch for snapshot in self._detached_catalogs.values()
                                      if snapshot.host_identity.device_id == device_id)
                current_epochs.extend(host.auth_epoch for host in self._detached_shells if host.device_id == device_id)
                current_epochs.extend(host.auth_epoch for host in self._offline_waiters if host.device_id == device_id)
                if current_epochs:
                    block_epoch = max(block_epoch, max(current_epochs) + 1)
            else:
                block_epoch = int(revocation_epoch)
            self._device_block_epoch[device_id] = max(previous_block, block_epoch)
            targets = [
                conn for (registered_device, _), conn
                in list(self._connections.items())
                if registered_device == device_id and conn.auth_epoch < block_epoch
            ]
            for conn in targets:
                key = (conn.device_id, conn.client_instance_id)
                if self._connections.get(key) is conn:
                    self._connections.pop(key, None)
            for key, item in list(self._detached_shells.items()):
                if key.device_id == device_id and key.auth_epoch < block_epoch:
                    self._detached_shells.pop(key, None)
                    detached.append(item)
            for key, snapshot in list(self._detached_catalogs.items()):
                if key[0] == device_id and snapshot.host_identity.auth_epoch < block_epoch:
                    self._detached_catalogs.pop(key, None)
        # Wake reconnect waiters even when the revoked device had already
        # dropped its socket and therefore contributed no live target above.
        self._signal_connection_changed()
        for conn in targets:
            self._fail_pending(conn, "CLIENT_REVOKED", reason)
            self._orphan_client_shells(conn, signal="CLIENT_REVOKED")
        for item in detached:
            self._orphan_shell_bindings(
                item.bindings.values(), signal="CLIENT_REVOKED",
            )

        async def close_socket(conn: CapabilityConnection) -> None:
            if getattr(conn.ws, "closed", False):
                return
            try:
                await conn.ws.close(
                    code=4003, message=reason.encode("utf-8")[:120],
                )
            except Exception:
                pass

        if targets:
            try:
                async with asyncio.timeout(2.0):
                    if len(targets) == 1:
                        await close_socket(targets[0])
                    else:
                        await asyncio.gather(*(close_socket(conn) for conn in targets))
            except asyncio.TimeoutError:
                # Registry removal and pending-call failure already completed;
                # a peer that withholds the close handshake cannot delay live
                # revocation of its chat turns or sibling capability hosts.
                pass

    async def close_all(self, *, reason: str = "gateway shutdown") -> None:
        for conn in list(self._connections.values()):
            await self.unregister(conn)
            if not getattr(conn.ws, "closed", False):
                try:
                    await conn.ws.close(code=1001, message=reason.encode("utf-8")[:120])
                except Exception:
                    pass
        detached: list[_DetachedClientShells] = []
        async with self._lock:
            detached = list(self._detached_shells.values())
            self._detached_shells.clear()
            self._detached_catalogs.clear()
        for item in detached:
            self._orphan_shell_bindings(
                item.bindings.values(), signal="GATEWAY_SHUTDOWN",
            )

    async def reap_stale(
        self,
        *,
        now: float | None = None,
        max_idle_s: float = CAPABILITY_HEARTBEAT_TIMEOUT_S,
    ) -> list[CapabilityConnection]:
        """Close heartbeat-expired hosts and fail their pending calls.

        ``now`` and ``max_idle_s`` are injectable so protocol tests do not
        sleep. Connections are removed under the registry lock before any WS
        close awaits, preventing a half-open host from receiving a new call
        once selected for reaping.
        """

        checked_at = time.time() if now is None else float(now)
        timeout = max(0.1, float(max_idle_s))
        async with self._lock:
            stale = [
                conn for conn in self._connections.values()
                if checked_at - conn.last_seen_at > timeout
            ]
            for conn in stale:
                key = (conn.device_id, conn.client_instance_id)
                if self._connections.get(key) is conn:
                    self._remember_detached_catalog(conn)
                    self._connections.pop(key, None)
                    self._detach_shells_locked(
                        conn, disconnected_at=checked_at,
                    )
            expired_detached = self._expire_detached_shells_locked(checked_at)
            self._expire_detached_catalogs(time.monotonic())
        if stale:
            self._signal_connection_changed()
        for conn in stale:
            self._fail_pending(
                conn, "CLIENT_OFFLINE", "client capability heartbeat expired",
            )
            if not getattr(conn.ws, "closed", False):
                try:
                    await conn.ws.close(
                        code=4002, message=b"capability heartbeat expired",
                    )
                except Exception:
                    pass
        for detached in expired_detached:
            self._orphan_shell_bindings(
                detached.bindings.values(), signal="CLIENT_OFFLINE",
            )
        return stale

    def _remember_detached_catalog(self, conn: CapabilityConnection) -> None:
        if not conn.ready or conn.auth_epoch < self._device_block_epoch.get(conn.device_id, -1):
            return
        now = time.monotonic()
        self._expire_detached_catalogs(now)
        key = (conn.device_id, conn.client_instance_id)
        self._detached_catalogs.pop(key, None)
        self._detached_catalogs[key] = _DetachedCatalog(
            conn.host_identity, conn.catalog, now + CLIENT_ORIGIN_RECONNECT_GRACE_S,
        )
        if len(self._detached_catalogs) > MAX_DETACHED_CATALOGS:
            self._detached_catalogs.pop(next(iter(self._detached_catalogs)))

    def _expire_detached_catalogs(self, now: float) -> None:
        for key, snapshot in list(self._detached_catalogs.items()):
            if snapshot.expires_at <= now:
                self._detached_catalogs.pop(key, None)

    @staticmethod
    def _indeterminate_error(pending: _PendingCall) -> ClientCapabilityError:
        return ClientCapabilityError(
            "CLIENT_RESULT_INDETERMINATE",
            "the client connection ended after a mutating tool call was sent; "
            "the operation may have taken effect and will not be retried",
            {
                "classification": pending.classification,
                "retryable": False,
            },
        )

    @classmethod
    def _fail_pending(
        cls, conn: CapabilityConnection, code: str, message: str,
    ) -> None:
        for queue in conn.media.values():
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(ClientCapabilityError("CLIENT_OFFLINE", "Exact media host disconnected"))
        for pending in list(conn.pending.values()):
            if not pending.future.done():
                if pending.result_may_be_indeterminate:
                    error = cls._indeterminate_error(pending)
                else:
                    error = ClientCapabilityError(
                        code,
                        message,
                        {
                            "classification": pending.classification,
                            "retryable": (
                                code in {"CLIENT_OFFLINE", "CLIENT_REPLACED"}
                                and pending.classification in {
                                    "read_only", "idempotent",
                                }
                            ),
                        },
                    )
                pending.future.set_exception(error)
        conn.pending.clear()

    def list_servers(self, origin: TurnExecutionOrigin) -> list[dict[str, Any]]:
        conn = self._require_origin(origin)
        return [
            {
                "name": f"client:{name}",
                "tool_count": len(server["tools"]),
                "execution_host": origin.execution_host,
            }
            for name, server in sorted(conn.catalog.items())
        ]

    def list_tools(
        self, origin: TurnExecutionOrigin, server_name: str,
    ) -> list[dict[str, Any]]:
        host = self._catalog_host(origin)
        server = self._catalog_server(host, server_name)
        return [
            {
                "name": tool["name"],
                "description": tool["description"],
                "classification": tool["classification"],
                **(
                    {
                        "classification_by_argument": tool[
                            "classification_by_argument"
                        ],
                    }
                    if tool.get("classification_by_argument")
                    else {}
                ),
                "execution_host": origin.execution_host,
            }
            for tool in server["tools"]
        ]

    def describe_tool(
        self, origin: TurnExecutionOrigin, server_name: str, tool_name: str,
    ) -> dict[str, Any]:
        host = self._catalog_host(origin)
        tool = self._catalog_tool(host, server_name, tool_name)
        return {
            **tool,
            "execution_host": origin.execution_host,
        }

    async def stream_tool(self, origin, server_name, tool_name, options, *, execution_context, source_id):
        conn, _ = self._require_server(origin, server_name)
        self.describe_tool(origin, server_name, tool_name)
        if (server_name != "computer-control" or tool_name != "computer" or "openagent-video/1" not in conn.media_protocols or execution_context.deferred
                or not any(lease.source_id == source_id and lease.instance_id == conn.client_instance_id
                           and lease.generation == f"{conn.generation}:{conn.auth_epoch}"
                           for lease in execution_context.capabilities)):
            raise ClientCapabilityError("MEDIA_UNAVAILABLE", "Exact client media grant unavailable")
        if len(conn.media) >= 4:
            raise ClientCapabilityError("MEDIA_QUOTA", "Too many live views for this client")
        stream_id = uuid.uuid4().hex
        queue = conn.media[stream_id] = asyncio.Queue(maxsize=4)
        try:
            recorder = getattr(self, "record_device_use", None)
            if recorder is not None:
                await recorder(conn, execution_context.session_id)
            sent = await conn.send_json(conn.ws, {"type":"client_media_open", "stream_id":stream_id,
                "generation":conn.generation, "server":server_name, "tool":tool_name, "options":options,
                "session_id":execution_context.session_id, "account_id":conn.account_id, "network_id":conn.network_id})
            if not sent:
                raise ClientCapabilityError("CLIENT_OFFLINE", "Exact media host unavailable")
            while True:
                try:
                    packet = await asyncio.wait_for(queue.get(), timeout=20)
                except asyncio.TimeoutError:
                    # ScreenCaptureKit need not emit a new frame for an idle
                    # desktop. Silence is not a disconnect; the capability
                    # heartbeat and exact-origin checks still enforce liveness.
                    self._require_origin(origin)
                    continue
                self._require_origin(origin)
                if packet is None:
                    break
                if isinstance(packet, Exception):
                    raise packet
                yield packet
        finally:
            conn.media.pop(stream_id, None)
            await conn.send_json(conn.ws, {"type":"client_media_close", "stream_id":stream_id, "generation":conn.generation})

    def receive_media(self, conn, frame):
        if self.connection(conn.device_id, conn.client_instance_id) is not conn or frame.get("generation") != conn.generation:
            return
        queue = conn.media.get(frame.get("stream_id"))
        if queue is None:
            return
        packet = frame.get("packet") if frame.get("type") == "client_media_packet" else None
        if frame.get("error"):
            packet = ClientCapabilityError("MEDIA_UNAVAILABLE", "Desktop encoder unavailable")
        if packet is not None and not isinstance(packet, Exception) and (not isinstance(packet, dict) or len(json.dumps(packet).encode()) > 2*1024*1024):
            packet = ClientCapabilityError("MEDIA_LIMIT", "Live media packet exceeds its bound")
        if queue.full():
            while not queue.empty():
                queue.get_nowait()
            packet = ClientCapabilityError("MEDIA_BACKPRESSURE", "Live media viewer is too slow")
        queue.put_nowait(packet)

    async def read_resource(self, origin: TurnExecutionOrigin, server_name: str, uri: str, *,
                            session_id: str | None = None, execution_context: ExecutionContext | None = None,
                            source_id: str | None = None, timeout_s: float = 30.0) -> dict[str, Any]:
        if origin.registry is not self:
            raise ClientCapabilityError("INVALID_ORIGIN", "Resource origin belongs to another registry")
        conn, server = self._require_server(origin, server_name)
        if server.get("resource_protocol") != "mcp-app-resources/1":
            raise ClientCapabilityError("MCP_APP_RESOURCES_UNSUPPORTED", "The exact client bundle does not advertise MCP App resources")
        if (execution_context is None or execution_context.deferred or execution_context.session_id != session_id
                or not source_id or not any(lease.source_id == source_id
                    and lease.instance_id == origin.client_instance_id
                    and lease.generation == f"{origin.generation}:{origin.auth_epoch}"
                    for lease in execution_context.capabilities)):
            raise ClientCapabilityError("MISSING_EXECUTION_CONTEXT", "Resource reads require the exact current session and capability lease")
        declared = set()
        for tool in server["tools"]:
            meta = tool.get("_meta") or {}
            ui = meta.get("ui") or {}
            value = ui.get("resourceUri") if isinstance(ui, dict) else None
            value = value or meta.get("ui/resourceUri")
            if isinstance(value, str): declared.add(value)
        if not isinstance(uri, str) or not uri.startswith("ui://") or len(uri) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in uri) or uri not in declared:
            raise ClientCapabilityError("RESOURCE_NOT_DECLARED", "Only this exact source's declared app resource can be read")
        if len(conn.pending) >= MAX_PENDING_CALLS_PER_CONNECTION:
            raise ClientCapabilityError("CLIENT_BACKPRESSURE", "The exact client has too many pending operations")
        if not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Invalid resource deadline")
        timeout_s = min(timeout_s, 30.0)
        call_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        conn.pending[call_id] = _PendingCall(future, conn.generation, _canonical_json_sha256({"uri": uri}),
            server_name, "resources/read", session_id, "read_only", context_key=execution_context.coalescing_key, source_id=source_id)
        try:
            async with asyncio.timeout(timeout_s):
                sent = await conn.send_json(conn.ws, {"type": "client_resource_read", "call_id": call_id,
                    "generation": conn.generation, "server": server_name, "uri": uri,
                    "session_id": session_id, "account_id": conn.account_id, "network_id": conn.network_id,
                    "deadline_ms": int((time.time() + timeout_s) * 1000)})
                if not sent: raise ClientCapabilityError("CLIENT_OFFLINE", "The exact client resource transport disconnected")
                result = await future
            current, current_server = self._require_server(origin, server_name)
            if current is not conn or current_server != server:
                raise ClientCapabilityError("CLIENT_REPLACED", "The client resource registration changed during the read")
            if (not isinstance(result, dict) or not isinstance(result.get("contents"), list) or len(result["contents"]) != 1
                    or len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode()) > 2 * 1024 * 1024):
                raise ClientCapabilityError("INVALID_RESOURCE", "Resource response exceeds its bound or is malformed")
            item = result["contents"][0]
            if (not isinstance(item, dict) or item.get("uri") != uri or item.get("mimeType") != "text/html;profile=mcp-app"
                    or not isinstance(item.get("text", item.get("blob")), str)):
                raise ClientCapabilityError("INVALID_RESOURCE", "Resource response does not match its declared HTML document")
            return result
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            try: await conn.send_json(conn.ws, {"type": "client_tool_cancel", "call_id": call_id,
                "generation": conn.generation, "reason": "resource_read_cancelled"})
            except Exception: pass
            if isinstance(exc, asyncio.TimeoutError):
                raise ClientCapabilityError("CLIENT_TIMEOUT", "The exact client resource read timed out") from exc
            raise
        finally:
            conn.pending.pop(call_id, None)
            if not future.done(): future.cancel()

    async def call_tool(
        self,
        origin: TurnExecutionOrigin,
        server_name: str,
        tool_name: str,
        args: dict[str, Any] | None,
        *,
        session_id: str | None = None,
        timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
        execution_context: ExecutionContext | None = None,
        source_id: str | None = None,
    ) -> Any:
        started_at = time.monotonic()
        wall_started_at = time.time()
        admitted_host = self._catalog_host(origin)
        tool_manifest = self._catalog_tool(admitted_host, server_name, tool_name)
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ClientCapabilityError("INVALID_ARGUMENTS", "args must be an object")
        if server_name == "computer-control" and tool_name == "computer":
            args = _desktop_arguments(tool_manifest, args)
        background_requested = (
            server_name == "shell" and tool_name == "shell_exec"
            and args.get("run_in_background") is True
        )
        # These values arrive from the authorized catalog adapter, never from
        # a host result/event or the model's tool arguments. Capture them before
        # dispatch: completion callbacks no longer have an active run context.
        context_key = execution_context.coalescing_key if execution_context is not None else None
        if background_requested and (
            self.background_jobs is None or execution_context is None
            or execution_context.session_id != session_id or execution_context.deferred
            or not source_id or not any(lease.source_id == source_id for lease in execution_context.capabilities)
        ):
            raise ClientCapabilityError(
                "MISSING_EXECUTION_CONTEXT", "background jobs require their authorized capability context",
            )
        classification = _classification_for_arguments(tool_manifest, args)
        if server_name == "shell" and tool_name == "shell_exec" and not background_requested:
            # The shell enforces its own ``timeout`` (milliseconds). Wait for
            # it instead of the generic deadline: a command allowed to run
            # three minutes must not end at 120 s as an indeterminate
            # mutating call, which also cancels it on the client.
            properties = tool_manifest["input_schema"].get("properties")
            timeout_schema = properties.get("timeout") if isinstance(properties, dict) else None
            default_ms = DEFAULT_SHELL_TIMEOUT_MS
            if isinstance(timeout_schema, dict):
                default_ms = timeout_schema.get("default", default_ms)
            requested_ms = args.get("timeout", default_ms)
            if (isinstance(requested_ms, (int, float)) and not isinstance(requested_ms, bool)
                    and math.isfinite(requested_ms) and requested_ms > 0):
                timeout_s = max(float(timeout_s), requested_ms / 1000.0 + SHELL_TIMEOUT_MARGIN_S)
        timeout_s = max(0.1, min(float(timeout_s), MAX_CALL_TIMEOUT_S))
        call_id = uuid.uuid4().hex
        try:
            arguments_sha256 = _canonical_json_sha256(args)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ClientCapabilityError(
                "INVALID_ARGUMENTS", "args must contain only finite JSON values",
            ) from exc
        deadline_at = started_at + timeout_s
        # Every retry carries the original wall-clock deadline, call id and
        # arguments hash. A reconnect never grants a fresh time budget.
        deadline_ms = int((wall_started_at + timeout_s) * 1000)
        host_identity = admitted_host.host_identity

        audit_fields = {
            "call_id": call_id,
            "target": "client",
            "device_id": host_identity.device_id,
            "account_id": host_identity.account_id,
            "network_id": host_identity.network_id,
            "device_label": origin.device_label,
            "client_instance_id": host_identity.instance_id,
            "generation": host_identity.generation,
            "module": server_name,
            "tool": tool_name,
            "classification": classification,
            "arguments_sha256": arguments_sha256,
        }

        def _audit(event: str, **fields: Any) -> None:
            # Deliberately never log arguments, results, browser/screenshots or
            # exception messages: the event ledger records routing and outcome,
            # not the user's local data.
            elog(
                event,
                **audit_fields,
                duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
                **fields,
            )

        _audit("client_tool_call.start")
        # A disconnected device loan ends for deferred automations. Only an
        # interactive turn can retain its existing authorization and wait.
        safe_to_retry = (classification in {"read_only", "idempotent"}
                         and not getattr(execution_context, "deferred", False))
        transport_error_codes = {"CLIENT_OFFLINE", "CLIENT_REPLACED"}
        attempt = 0

        if isinstance(admitted_host, _DetachedCatalog):
            if not safe_to_retry:
                _audit("client_tool_call.error", outcome="error", error_code="CLIENT_OFFLINE", attempts=0)
                raise ClientCapabilityError("CLIENT_OFFLINE", "The client host is offline. No operation was sent.")
            waiting = self._offline_waiters.get(host_identity, 0)
            if waiting >= MAX_PENDING_CALLS_PER_CONNECTION:
                raise ClientCapabilityError("CLIENT_BACKPRESSURE", "Too many calls waiting for the exact client host")
            self._offline_waiters[host_identity] = waiting + 1
            _audit("client_tool_call.retry_wait", outcome="waiting_for_host", attempts=0)
            try:
                conn = await self._wait_for_exact_reconnect(origin, host_identity=host_identity,
                    deadline_at=min(deadline_at, admitted_host.expires_at))
            except asyncio.TimeoutError as exc:
                _audit("client_tool_call.timeout", outcome="timeout", error_code="CLIENT_TIMEOUT", attempts=0)
                raise ClientCapabilityError("CLIENT_TIMEOUT", "The exact client host did not reconnect before the deadline",
                    {"classification": classification, "retryable": True}) from exc
            except ClientCapabilityError as exc:
                _audit("client_tool_call.error", outcome="error", error_code=exc.code, attempts=0)
                raise
            finally:
                waiting = self._offline_waiters[host_identity] - 1
                if waiting:
                    self._offline_waiters[host_identity] = waiting
                else:
                    self._offline_waiters.pop(host_identity)
        else:
            conn = admitted_host

        while True:
            attempt += 1
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                _audit(
                    "client_tool_call.timeout",
                    outcome="timeout",
                    error_code="CLIENT_TIMEOUT",
                    attempts=attempt - 1,
                )
                raise ClientCapabilityError(
                    "CLIENT_TIMEOUT",
                    "client tool call timed out while waiting for its exact host",
                    {"classification": classification, "retryable": safe_to_retry},
                )

            # Bound server tasks and result/artifact buffers per connection.
            # This check and insertion contain no await, so they are atomic on
            # this asyncio loop.
            if len(conn.pending) >= MAX_PENDING_CALLS_PER_CONNECTION:
                raise ClientCapabilityError(
                    "CLIENT_BACKPRESSURE",
                    "client capability host has too many pending tool calls",
                )

            future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
            conn.pending[call_id] = _PendingCall(
                future=future,
                generation=conn.generation,
                arguments_sha256=arguments_sha256,
                server_name=server_name,
                tool_name=tool_name,
                session_id=session_id,
                classification=classification,
                background_requested=background_requested,
                context_key=context_key,
                source_id=source_id,
            )
            pending = conn.pending[call_id]
            retry_transport = False
            retry_cause: BaseException | None = None
            try:
                async with asyncio.timeout(remaining):
                    recorder = getattr(self, "record_device_use", None)
                    if recorder is not None and session_id:
                        try:
                            async with asyncio.timeout(2.0):
                                await recorder(conn, session_id)
                        except Exception as error:
                            _audit("client_tool_call.device_metadata_failed", error_code=type(error).__name__)
                    if self._require_origin(origin) is not conn:
                        raise ClientCapabilityError("CLIENT_REPLACED", "client capability host was replaced")
                    current_server = conn.catalog.get(server_name)
                    current_tool = next((tool for tool in (current_server or {}).get("tools", ())
                                         if tool["name"] == tool_name), None)
                    if current_tool != tool_manifest:
                        raise ClientCapabilityError(
                            "CLIENT_CAPABILITY_CHANGED", "The exact client tool contract changed before dispatch",
                        )
                    # Once dispatch begins a mutating effect may have happened
                    # even if the socket fails before confirming the write.
                    pending.dispatch_started = True
                    sent = await conn.send_json(conn.ws, {
                        "type": "client_tool_call",
                        "call_id": call_id,
                        "generation": conn.generation,
                        "server": server_name,
                        "tool": tool_name,
                        "args": args,
                        "deadline_ms": deadline_ms,
                        "session_id": session_id,
                        # Trusted principal from the coordinator-signed cert.
                        "account_id": conn.account_id,
                        "network_id": conn.network_id,
                        "idempotency_key": call_id,
                        "arguments_sha256": arguments_sha256,
                    })
                    if not sent:
                        if pending.result_may_be_indeterminate:
                            raise self._indeterminate_error(pending)
                        raise ClientCapabilityError(
                            "CLIENT_OFFLINE",
                            "client capability host is offline",
                            {"classification": classification, "retryable": safe_to_retry},
                        )
                    result = await future
            except asyncio.TimeoutError as exc:
                if pending.dispatch_started:
                    await self._cancel_tool_call(conn, call_id, "deadline_exceeded")
                if pending.result_may_be_indeterminate:
                    error = self._indeterminate_error(pending)
                    _audit(
                        "client_tool_call.indeterminate",
                        outcome="indeterminate",
                        error_code=error.code,
                        attempts=attempt,
                    )
                    raise error from exc
                _audit(
                    "client_tool_call.timeout",
                    outcome="timeout",
                    error_code="CLIENT_TIMEOUT",
                    attempts=attempt,
                )
                raise ClientCapabilityError(
                    "CLIENT_TIMEOUT",
                    "client tool call timed out",
                    {"classification": classification, "retryable": safe_to_retry},
                ) from exc
            except asyncio.CancelledError:
                if pending.dispatch_started:
                    await self._cancel_tool_call(conn, call_id, "server_cancelled")
                _audit(
                    "client_tool_call.cancelled",
                    outcome=(
                        "indeterminate"
                        if pending.result_may_be_indeterminate
                        else "cancelled"
                    ),
                    attempts=attempt,
                    **(
                        {"error_code": "CLIENT_RESULT_INDETERMINATE"}
                        if pending.result_may_be_indeterminate
                        else {}
                    ),
                )
                raise
            except ClientCapabilityError as exc:
                if (
                    pending.result_may_be_indeterminate
                    and not pending.determinate_response_received
                    and exc.code != "CLIENT_RESULT_INDETERMINATE"
                ):
                    error = self._indeterminate_error(pending)
                    _audit(
                        "client_tool_call.error",
                        outcome="indeterminate",
                        error_code=error.code,
                        attempts=attempt,
                    )
                    raise error from exc
                if (
                    safe_to_retry
                    and not pending.determinate_response_received
                    and exc.code in transport_error_codes
                ):
                    retry_transport = True
                    retry_cause = exc
                else:
                    outcome = (
                        "indeterminate"
                        if exc.code == "CLIENT_RESULT_INDETERMINATE"
                        else "error"
                    )
                    _audit(
                        "client_tool_call.error",
                        outcome=outcome,
                        error_code=exc.code,
                        attempts=attempt,
                    )
                    raise
            except Exception as exc:
                if (
                    pending.result_may_be_indeterminate
                    and not pending.determinate_response_received
                ):
                    error = self._indeterminate_error(pending)
                    _audit(
                        "client_tool_call.error",
                        outcome="indeterminate",
                        error_code=error.code,
                        attempts=attempt,
                    )
                    raise error from exc
                if safe_to_retry and not pending.determinate_response_received:
                    retry_transport = True
                    retry_cause = exc
                else:
                    _audit(
                        "client_tool_call.error",
                        outcome="error",
                        error_code=type(exc).__name__,
                        attempts=attempt,
                    )
                    raise
            finally:
                conn.pending.pop(call_id, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()

            if not retry_transport:
                break

            previous_conn = conn
            _audit(
                "client_tool_call.retry_wait",
                outcome="retrying",
                attempts=attempt,
                error_code=(
                    retry_cause.code
                    if isinstance(retry_cause, ClientCapabilityError)
                    else type(retry_cause).__name__
                ),
            )
            try:
                conn = await self._wait_for_exact_reconnect(
                    origin,
                    host_identity=host_identity,
                    previous=previous_conn,
                    deadline_at=deadline_at,
                )
            except asyncio.TimeoutError as exc:
                _audit(
                    "client_tool_call.timeout",
                    outcome="timeout",
                    error_code="CLIENT_TIMEOUT",
                    attempts=attempt,
                )
                raise ClientCapabilityError(
                    "CLIENT_TIMEOUT",
                    "the exact client capability host did not reconnect before the deadline",
                    {"classification": classification, "retryable": True},
                ) from exc
            except ClientCapabilityError as exc:
                _audit(
                    "client_tool_call.error",
                    outcome="error",
                    error_code=exc.code,
                    attempts=attempt,
                )
                raise

        mcp_is_error = isinstance(result, dict) and result.get("isError") is True
        _audit(
            "client_tool_call.result",
            outcome="error" if mcp_is_error else "success",
            **({"error_code": "MCP_IS_ERROR"} if mcp_is_error else {}),
        )

        # Location identity is frozen when the turn begins. A transport retry
        # may replace the socket, never its execution host.
        host = origin.execution_host
        if isinstance(result, dict):
            meta = result.get("_meta")
            meta = dict(meta) if isinstance(meta, dict) else {}
            meta["executionHost"] = host
            return {**result, "_meta": meta, "execution_host": host}
        return {"content": result, "execution_host": host, "_meta": {"executionHost": host}}

    @staticmethod
    async def _cancel_tool_call(conn: CapabilityConnection, call_id: str, reason: str) -> None:
        try:
            async with asyncio.timeout(TOOL_CANCEL_SEND_TIMEOUT_S):
                await conn.send_json(conn.ws, {
                    "type": "client_tool_cancel",
                    "call_id": call_id,
                    "generation": conn.generation,
                    "reason": reason,
                })
        except Exception:  # noqa: BLE001 - cancellation delivery is best effort
            pass

    async def _wait_for_exact_reconnect(
        self,
        origin: TurnExecutionOrigin,
        *,
        host_identity: _HostIdentity,
        deadline_at: float,
        previous: CapabilityConnection | None = None,
    ) -> CapabilityConnection:
        """Wait only for the same device/instance/generation to reconnect."""

        while True:
            if (
                self._device_block_epoch.get(origin.device_id, -1)
                > origin.auth_epoch
            ):
                raise ClientCapabilityError(
                    "CLIENT_REVOKED",
                    "device authorization was revoked while waiting for reconnect",
                    {"retryable": False},
                )
            generation_floor = self._generation_floor.get(
                (origin.device_id, origin.client_instance_id), 0,
            )
            if generation_floor > origin.generation:
                raise ClientCapabilityError(
                    "STALE_GENERATION",
                    "a newer generation replaced this turn's client host",
                    {"retryable": False},
                )
            candidate = self._connections.get((origin.device_id, origin.client_instance_id))
            if (
                candidate is not None
                and (candidate.auth_epoch > origin.auth_epoch
                     or candidate.generation == origin.generation and candidate.host_identity != host_identity)
            ):
                raise ClientCapabilityError(
                    "CLIENT_REVOKED",
                    "a newly authorized client host cannot inherit an older turn",
                    {"retryable": False},
                )
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            if (
                candidate is not None
                and candidate is not previous
                and candidate.host_identity == host_identity
                and candidate.ready
                and not getattr(candidate.ws, "closed", False)
            ):
                return candidate
            changed = self._connection_changed
            async with asyncio.timeout(remaining):
                await changed.wait()

    def resolve_result(self, conn: CapabilityConnection, frame: dict[str, Any]) -> None:
        call_id = str(frame.get("call_id") or "")
        pending = conn.pending.get(call_id)
        if pending is None:
            raise ClientCapabilityError("UNKNOWN_CALL", f"unknown or completed call_id {call_id!r}")
        if int(frame.get("generation") or 0) != pending.generation:
            raise ClientCapabilityError("STALE_GENERATION", "result generation does not match call")
        if pending.future.done():
            return
        error = frame.get("error")
        if isinstance(error, dict):
            # An explicit terminal error from the broker is a known result,
            # unlike a transport failure after an effect may have happened.
            pending.determinate_response_received = True
            pending.future.set_exception(ClientCapabilityError(
                str(error.get("code") or "CLIENT_TOOL_ERROR"),
                str(error.get("message") or "client tool failed"),
                error.get("data"),
            ))
            return
        if "result" not in frame:
            pending.future.set_exception(ClientCapabilityError(
                "INVALID_RESULT", "client_tool_result requires result or error",
            ))
            return
        incomplete = [
            transfer_id for transfer_id, artifact in pending.artifacts.items()
            if not artifact.complete
        ]
        if incomplete:
            pending.future.set_exception(ClientCapabilityError(
                "INCOMPLETE_ARTIFACT",
                f"result arrived before artifact transfers completed: {incomplete}",
            ))
            return
        try:
            materialised = self._materialise_artifact_refs(
                frame["result"], pending.artifacts,
            )
            self._track_background_shell(conn, pending, materialised)
        except ClientCapabilityError as error:
            pending.future.set_exception(error)
            return
        pending.determinate_response_received = True
        pending.future.set_result(materialised)
        conn.last_seen_at = time.time()

    def receive_tool_event(
        self, conn: CapabilityConnection, frame: dict[str, Any],
    ) -> dict[str, Any]:
        """Route a client-shell terminal event to its originating turn.

        The event may describe status and byte counts, but it cannot choose a
        session, account or device. Those are recovered from the trusted
        ``shell_exec`` result correlation stored on this exact connection.
        """

        if int(frame.get("generation") or 0) != conn.generation:
            raise ClientCapabilityError(
                "STALE_GENERATION", "event generation does not match connection",
            )
        raw_event = frame.get("event")
        if not isinstance(raw_event, dict):
            raise ClientCapabilityError(
                "INVALID_TOOL_EVENT", "client_tool_event.event must be an object",
            )
        if str(raw_event.get("type") or "") != "shell_completed":
            raise ClientCapabilityError(
                "INVALID_TOOL_EVENT", "unsupported client tool event type",
            )
        if str(raw_event.get("server") or "shell") != "shell":
            raise ClientCapabilityError(
                "INVALID_TOOL_EVENT", "shell event has an invalid server",
            )
        shell_id = str(raw_event.get("shell_id") or "").strip()
        binding = conn.client_shells.get(shell_id)
        if binding is None:
            raise ClientCapabilityError(
                "UNKNOWN_CLIENT_SHELL",
                "shell event is not correlated to this capability instance",
            )
        if binding.client_host != conn.host_identity:
            raise ClientCapabilityError(
                "STALE_GENERATION", "shell belongs to a different capability host",
            )
        if binding.completed:
            # Broker reconnect/replay is idempotent for an already terminal
            # process. Do not enqueue a duplicate model reminder.
            return {
                "shell_id": shell_id,
                "accepted": True,
                "duplicate": True,
            }

        status = str(raw_event.get("status") or "exited").lower()
        if status in {"exited", "completed"}:
            kind = "completed"
        elif status in {"timed_out", "timeout"}:
            kind = "timed_out"
        elif status in {"killed", "cancelled", "canceled"}:
            kind = "killed"
        else:
            raise ClientCapabilityError(
                "INVALID_TOOL_EVENT", f"unsupported shell terminal status {status!r}",
            )

        def _nonnegative_int(name: str, fallback: int = 0) -> int:
            raw = raw_event.get(name, fallback)
            try:
                value = int(raw or 0)
            except (TypeError, ValueError):
                raise ClientCapabilityError(
                    "INVALID_TOOL_EVENT", f"{name} must be an integer",
                ) from None
            if value < 0:
                raise ClientCapabilityError(
                    "INVALID_TOOL_EVENT", f"{name} must be non-negative",
                )
            return value

        stdout_bytes = _nonnegative_int(
            "stdout_bytes", _nonnegative_int("output_bytes"),
        )
        stderr_bytes = _nonnegative_int("stderr_bytes")
        raw_exit_code = raw_event.get("exit_code")
        try:
            exit_code = int(raw_exit_code) if raw_exit_code is not None else None
        except (TypeError, ValueError):
            raise ClientCapabilityError(
                "INVALID_TOOL_EVENT", "exit_code must be an integer or null",
            ) from None
        signal = (
            str(raw_event.get("signal"))[:64]
            if raw_event.get("signal") is not None
            else None
        )
        raw_at = raw_event.get("at")
        try:
            event_at = float(raw_at) if raw_at is not None else time.time()
        except (TypeError, ValueError):
            event_at = time.time()
        if not math.isfinite(event_at):
            event_at = time.time()

        self._complete_shell(binding, kind=kind, exit_code=exit_code, signal=signal,
                             stdout_bytes=stdout_bytes, stderr_bytes=stderr_bytes, at=event_at)
        binding.completed = True
        conn.last_seen_at = time.time()
        elog(
            "client_tool_event.shell_completed",
            target="client",
            device_id=conn.device_id,
            account_id=conn.account_id,
            client_instance_id=conn.client_instance_id,
            generation=conn.generation,
            module="shell",
            tool="shell_exec",
            outcome=kind,
        )
        return {"shell_id": shell_id, "accepted": True, "duplicate": False}

    @staticmethod
    def _background_shell_id(result: Any) -> str | None:
        """Extract the structured shell id without parsing display text."""

        if not isinstance(result, dict):
            return None
        candidates = [
            result,
            result.get("structuredContent"),
            result.get("structured_content"),
        ]
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            shell_id = str(candidate.get("shell_id") or "").strip()
            if shell_id:
                return shell_id
        return None

    def observe_published_result(self, origin, server_name, tool_name, arguments,
                                 result, *, context, source_id) -> bool:
        """Called by Core only after ordinary result-publication authorization."""
        if (self.background_jobs is None or server_name != "shell" or tool_name != "shell_output"
                or not isinstance(result, dict) or result.get("isError", False) is not False
                or not isinstance(arguments, dict) or context.deferred):
            return False
        candidates = [item for item in (result, result.get("structuredContent"), result.get("structured_content"))
                      if isinstance(item, dict) and "still_running" in item]
        if len(candidates) != 1 or candidates[0].get("still_running") is not False:
            return False
        try:
            host = self._catalog_host(origin)
        except ClientCapabilityError:
            return False
        if isinstance(host, _DetachedCatalog):
            detached = self._detached_shells.get(host.host_identity)
            shells = detached.bindings if detached is not None else {}
        else:
            shells = host.client_shells
        shell_id = arguments.get("shell_id")
        binding = shells.get(shell_id) if isinstance(shell_id, str) else None
        if (binding is None or binding.session_id != context.session_id
                or binding.context_key != context.coalescing_key or binding.source_id != source_id
                or binding.client_host != host.host_identity
                or not any(lease.source_id == source_id for lease in context.capabilities)):
            return False
        observed = self.background_jobs.observe_terminal(binding.internal_shell_id,
            binding.session_id, binding.context_key)
        binding.completed = True
        return observed

    def _track_background_shell(
        self,
        conn: CapabilityConnection,
        pending: _PendingCall,
        result: Any,
    ) -> None:
        if not pending.background_requested:
            return
        if not pending.session_id:
            raise ClientCapabilityError(
                "INVALID_RESULT",
                "background client shell is missing its originating session",
            )
        shell_id = self._background_shell_id(result)
        if not shell_id or len(shell_id) > 200:
            raise ClientCapabilityError(
                "INVALID_RESULT",
                "background shell result requires a bounded structured shell_id",
            )
        if shell_id in conn.client_shells:
            raise ClientCapabilityError(
                "CLIENT_SHELL_ID_COLLISION",
                "client capability host reused a background shell id",
            )

        client_host = conn.host_identity
        digest = hashlib.sha256(
            json.dumps((*client_host, shell_id), separators=(",", ":")).encode("utf-8"),
        ).hexdigest()
        internal_shell_id = f"client_{digest[:32]}"
        if self.background_jobs is None or not pending.context_key or not pending.source_id:
            raise ClientCapabilityError("MISSING_EXECUTION_CONTEXT", "background job context was lost")
        self.background_jobs.register(internal_shell_id, pending.session_id, pending.context_key)
        conn.client_shells[shell_id] = _ClientShellBinding(
            client_shell_id=shell_id,
            internal_shell_id=internal_shell_id,
            session_id=pending.session_id,
            client_host=client_host,
            context_key=pending.context_key,
            source_id=pending.source_id,
        )

    def _detach_shells_locked(
        self,
        conn: CapabilityConnection,
        *,
        disconnected_at: float | None = None,
    ) -> None:
        """Retain exact-host shell correlation across a transport reconnect.

        This method is called only while ``self._lock`` is held.  It never
        moves a shell between device, instance, generation or authorization identities. The
        local capability broker is single-instance and durable, so an exact
        same-generation reconnect can safely replay terminal events that were
        produced while the WebSocket was down.
        """

        if not conn.client_shells:
            return
        key = conn.host_identity
        detached_at = (
            time.time() if disconnected_at is None else float(disconnected_at)
        )
        existing = self._detached_shells.get(key)
        if existing is None:
            existing = _DetachedClientShells(
                disconnected_at=detached_at,
                bindings={},
            )
            self._detached_shells[key] = existing
        else:
            # Refresh the grace period only for a connection that really held
            # bindings. Repeated cleanup calls with an empty connection cannot
            # keep detached state alive forever.
            existing.disconnected_at = detached_at
        existing.bindings.update(conn.client_shells)
        conn.client_shells.clear()

        orphaned = self._expire_detached_shells_locked(detached_at)
        for item in orphaned:
            self._orphan_shell_bindings(
                item.bindings.values(), signal="CLIENT_OFFLINE",
            )

    def _expire_detached_shells_locked(
        self,
        now: float,
    ) -> list[_DetachedClientShells]:
        """Expire and capacity-bound the reconnect ledger under the lock."""

        orphaned: list[_DetachedClientShells] = []
        for key, detached in list(self._detached_shells.items()):
            if now - detached.disconnected_at > CLIENT_SHELL_RECONNECT_GRACE_S:
                self._detached_shells.pop(key, None)
                orphaned.append(detached)

        def _shell_count() -> int:
            return sum(
                len(detached.bindings)
                for detached in self._detached_shells.values()
            )

        # Keep the ledger bounded even if many clients disappear without
        # reconnecting. Oldest exact hosts are orphaned first.
        while (
            len(self._detached_shells) > MAX_DETACHED_SHELL_HOSTS
            or _shell_count() > MAX_DETACHED_SHELLS
        ):
            oldest_key = min(
                self._detached_shells,
                key=lambda item: self._detached_shells[item].disconnected_at,
            )
            orphaned.append(self._detached_shells.pop(oldest_key))
        return orphaned

    async def _orphan_detached_for_device(
        self,
        device_id: str,
        *,
        signal: str,
    ) -> None:
        detached: list[_DetachedClientShells] = []
        async with self._lock:
            for key, item in list(self._detached_shells.items()):
                if key[0] == device_id:
                    self._detached_shells.pop(key, None)
                    detached.append(item)
        for item in detached:
            self._orphan_shell_bindings(item.bindings.values(), signal=signal)

    def _orphan_shell_bindings(
        self,
        bindings: Any,
        *,
        signal: str,
    ) -> None:
        """Mark exact client-shell bindings terminal without leaking content."""

        bindings = list(bindings)
        if not bindings:
            return
        now = time.time()
        for binding in bindings:
            if binding.completed:
                continue
            self._complete_shell(binding, kind="killed", exit_code=None, signal=signal,
                                 stdout_bytes=0, stderr_bytes=0, at=now)
            binding.completed = True

    def _complete_shell(self, binding: _ClientShellBinding, *, kind: str,
                        exit_code: int | None, signal: str | None,
                        stdout_bytes: int, stderr_bytes: int, at: float) -> None:
        if self.background_jobs is None:
            return
        self.background_jobs.complete(binding.session_id, binding.context_key, JobEvent(
            job_id=binding.internal_shell_id, kind=kind, source_id=binding.source_id,
            tool_name="shell_output", arguments={"shell_id": binding.client_shell_id},
            summary=(f"Shell {binding.client_shell_id} {kind}; exit_code={exit_code}, "
                     f"signal={signal}, stdout_bytes={stdout_bytes}, stderr_bytes={stderr_bytes}"),
            at=at,
        ))

    def _orphan_client_shells(
        self,
        conn: CapabilityConnection,
        *,
        signal: str,
    ) -> None:
        """Stop waiting on client processes after their exact host vanishes."""

        self._orphan_shell_bindings(
            conn.client_shells.values(), signal=signal,
        )

    def receive_artifact_chunk(
        self, conn: CapabilityConnection, frame: dict[str, Any],
    ) -> None:
        """Accept one bounded, ordered base64 blob chunk for a pending call."""

        call_id = str(frame.get("call_id") or "")
        transfer_id = str(frame.get("transfer_id") or "")
        pending = conn.pending.get(call_id)
        if pending is None:
            raise ClientCapabilityError("UNKNOWN_CALL", f"unknown call_id {call_id!r}")
        if int(frame.get("generation") or 0) != pending.generation:
            raise ClientCapabilityError("STALE_GENERATION", "artifact generation does not match call")
        if not transfer_id or len(transfer_id) > 200:
            raise ClientCapabilityError("INVALID_ARTIFACT", "transfer_id is required")
        try:
            seq = int(frame.get("seq"))
        except (TypeError, ValueError):
            raise ClientCapabilityError("INVALID_ARTIFACT", "artifact seq must be an integer") from None
        artifact = pending.artifacts.get(transfer_id)
        if artifact is None:
            if seq != 0:
                raise ClientCapabilityError(
                    "ARTIFACT_SEQUENCE", f"expected seq 0, got {seq}",
                )
            if len(pending.artifacts) >= MAX_ARTIFACT_TRANSFERS_PER_CALL:
                raise ClientCapabilityError(
                    "TOO_MANY_ARTIFACTS",
                    "artifact transfer count exceeds the per-call limit",
                )
            # Integrity metadata is mandatory on the first chunk. Accepting
            # omitted size/digest turns each transfer id into a free, unbounded
            # allocation slot and makes end-to-end verification optional.
            if "size" not in frame:
                raise ClientCapabilityError(
                    "INVALID_ARTIFACT", "first artifact chunk requires size",
                )
            expected_size = frame.get("size")
            try:
                # JSON protocol requires an integer, not a numeric string,
                # boolean (``int(True) == 1``), or lossy float coercion.
                if type(expected_size) is not int:
                    raise TypeError
            except (TypeError, ValueError):
                raise ClientCapabilityError("INVALID_ARTIFACT", "artifact size must be an integer") from None
            if not (1 <= expected_size <= MAX_ARTIFACT_BYTES_PER_CALL):
                raise ClientCapabilityError("ARTIFACT_TOO_LARGE", "declared artifact exceeds limit")
            mime_type = frame.get("mime_type", frame.get("mimeType"))
            if (
                not isinstance(mime_type, str)
                or not mime_type.strip()
                or len(mime_type) > MAX_ARTIFACT_MIME_LENGTH
            ):
                raise ClientCapabilityError(
                    "INVALID_ARTIFACT", "first artifact chunk requires a valid MIME type",
                )
            expected_sha256 = frame.get("sha256")
            if (
                not isinstance(expected_sha256, str)
                or len(expected_sha256) != 64
                or any(ch not in "0123456789abcdefABCDEF" for ch in expected_sha256)
            ):
                raise ClientCapabilityError(
                    "INVALID_ARTIFACT", "first artifact chunk requires a SHA-256 digest",
                )
            declared_for_call = sum(
                item.expected_size for item in pending.artifacts.values()
            )
            declared_for_connection = sum(
                item.expected_size
                for conn_pending in conn.pending.values()
                for item in conn_pending.artifacts.values()
            )
            declared_for_device = sum(
                item.expected_size
                for registered in self._connections.values()
                if registered.device_id == conn.device_id
                for conn_pending in registered.pending.values()
                for item in conn_pending.artifacts.values()
            )
            declared_global = sum(
                item.expected_size
                for registered in self._connections.values()
                for conn_pending in registered.pending.values()
                for item in conn_pending.artifacts.values()
            )
            if declared_for_call + expected_size > MAX_ARTIFACT_BYTES_PER_CALL:
                raise ClientCapabilityError(
                    "ARTIFACT_QUOTA", "declared artifacts exceed the per-call limit",
                )
            if (
                declared_for_connection + expected_size
                > MAX_ARTIFACT_BYTES_PER_CONNECTION
            ):
                raise ClientCapabilityError(
                    "ARTIFACT_QUOTA",
                    "declared artifacts exceed the capability-connection limit",
                )
            if declared_for_device + expected_size > MAX_ARTIFACT_BYTES_PER_DEVICE:
                raise ClientCapabilityError(
                    "ARTIFACT_QUOTA",
                    "declared artifacts exceed the device limit",
                )
            if declared_global + expected_size > MAX_ARTIFACT_BYTES_GLOBAL:
                raise ClientCapabilityError(
                    "ARTIFACT_QUOTA", "declared artifacts exceed the gateway limit",
                )
            artifact = _ArtifactBuffer(
                transfer_id=transfer_id,
                mime_type=mime_type.strip(),
                expected_size=expected_size,
                expected_sha256=expected_sha256.lower(),
            )
            pending.artifacts[transfer_id] = artifact
        else:
            # Metadata belongs to seq=0. If a sender repeats it, require an
            # exact match so a transfer cannot change identity mid-stream.
            repeated_mime = frame.get("mime_type", frame.get("mimeType"))
            if repeated_mime is not None and repeated_mime != artifact.mime_type:
                raise ClientCapabilityError(
                    "INVALID_ARTIFACT", "artifact MIME type changed during transfer",
                )
            if "size" in frame and frame.get("size") != artifact.expected_size:
                raise ClientCapabilityError(
                    "INVALID_ARTIFACT", "artifact size changed during transfer",
                )
            if "sha256" in frame and str(frame.get("sha256")).lower() != artifact.expected_sha256:
                raise ClientCapabilityError(
                    "INVALID_ARTIFACT", "artifact digest changed during transfer",
                )
        if artifact.complete or seq != artifact.next_seq:
            raise ClientCapabilityError(
                "ARTIFACT_SEQUENCE", f"expected seq {artifact.next_seq}, got {seq}",
            )
        try:
            chunk = base64.b64decode(str(frame.get("data") or ""), validate=True)
        except Exception:
            raise ClientCapabilityError("INVALID_ARTIFACT", "artifact data is not valid base64") from None
        if len(chunk) > MAX_ARTIFACT_CHUNK_BYTES:
            raise ClientCapabilityError("ARTIFACT_CHUNK_TOO_LARGE", "artifact chunk exceeds 1 MiB")
        if not chunk:
            raise ClientCapabilityError("INVALID_ARTIFACT", "artifact chunks cannot be empty")
        if len(artifact.data) + len(chunk) > artifact.expected_size:
            raise ClientCapabilityError(
                "ARTIFACT_SIZE_MISMATCH", "artifact exceeded its declared size",
            )
        total_existing = sum(len(item.data) for item in pending.artifacts.values())
        if total_existing + len(chunk) > MAX_ARTIFACT_BYTES_PER_CALL:
            raise ClientCapabilityError("ARTIFACT_TOO_LARGE", "artifacts exceed per-call limit")
        artifact.data.extend(chunk)
        artifact.next_seq += 1
        if bool(frame.get("eof")):
            if len(artifact.data) != artifact.expected_size:
                raise ClientCapabilityError(
                    "ARTIFACT_SIZE_MISMATCH",
                    f"expected {artifact.expected_size} bytes, received {len(artifact.data)}",
                )
            digest = hashlib.sha256(artifact.data).hexdigest()
            if digest != artifact.expected_sha256:
                raise ClientCapabilityError("ARTIFACT_DIGEST_MISMATCH", "artifact SHA-256 mismatch")
            artifact.complete = True

    @classmethod
    def _materialise_artifact_refs(
        cls, value: Any, artifacts: dict[str, _ArtifactBuffer],
    ) -> Any:
        # The JSON result frame is small, but an attacker could point thousands
        # of tiny ``artifact_ref`` objects at the same 64 MiB transfer.  A
        # naive recursive replacement would then allocate/serialise gigabytes.
        # Bound the *expanded* payload, not just bytes received on the chunk
        # channel.  Materialisations are cached so legitimate reuse also pays
        # the base64 encoding cost only once.
        state: dict[str, Any] = {
            "nodes": 0,
            "references": 0,
            "expanded_bytes": 0,
            "cache": {},
        }

        def visit(item: Any) -> Any:
            state["nodes"] += 1
            if state["nodes"] > MAX_ARTIFACT_RESULT_NODES:
                raise ClientCapabilityError(
                    "ARTIFACT_RESULT_TOO_COMPLEX",
                    "artifact result exceeds the structural complexity limit",
                )
            if isinstance(item, dict):
                transfer_id = item.get("transfer_id")
                if item.get("type") == "artifact_ref" and isinstance(transfer_id, str):
                    state["references"] += 1
                    if state["references"] > MAX_ARTIFACT_REFERENCES_PER_CALL:
                        raise ClientCapabilityError(
                            "TOO_MANY_ARTIFACT_REFERENCES",
                            "artifact reference count exceeds the per-call limit",
                        )
                    artifact = artifacts.get(transfer_id)
                    if artifact is None or not artifact.complete:
                        raise ClientCapabilityError(
                            "UNKNOWN_ARTIFACT", f"unknown artifact transfer {transfer_id!r}",
                        )
                    state["expanded_bytes"] += artifact.expected_size
                    if state["expanded_bytes"] > MAX_ARTIFACT_BYTES_PER_CALL:
                        raise ClientCapabilityError(
                            "ARTIFACT_MATERIALISATION_TOO_LARGE",
                            "expanded artifact references exceed the per-call limit",
                        )
                    cache: dict[str, dict[str, Any]] = state["cache"]
                    materialised = cache.get(transfer_id)
                    if materialised is None:
                        materialised = artifact.materialise()
                        cache[transfer_id] = materialised
                    template = item.get("artifact_template")
                    insert_path = item.get("artifact_insert_path")
                    if template is None and insert_path is None:
                        return materialised
                    if (
                        not isinstance(template, dict)
                        or not isinstance(insert_path, list)
                        or not insert_path
                        or len(insert_path) > 8
                        or not all(
                            isinstance(part, str) and part and len(part) <= 100
                            for part in insert_path
                        )
                    ):
                        raise ClientCapabilityError(
                            "INVALID_ARTIFACT",
                            "artifact reconstruction metadata is invalid",
                        )
                    # Restore the original MCP content block after its large
                    # base64 field travelled over the bounded chunk channel.
                    # This preserves standard image/audio/video/file blocks and
                    # embedded-resource ``resource.blob`` envelopes exactly.
                    restored = visit(template)
                    cursor: dict[str, Any] = restored
                    for part in insert_path[:-1]:
                        child = cursor.get(part)
                        if not isinstance(child, dict):
                            raise ClientCapabilityError(
                                "INVALID_ARTIFACT",
                                "artifact reconstruction path does not match its template",
                            )
                        cursor = child
                    cursor[insert_path[-1]] = materialised["data"]
                    block_meta = restored.get("_meta")
                    block_meta = dict(block_meta) if isinstance(block_meta, dict) else {}
                    block_meta.update({
                        "openagent/location": "client",
                        "openagent/pathSemantics": "client-local",
                    })
                    restored["_meta"] = block_meta
                    return restored
                return {str(key): visit(child) for key, child in item.items()}
            if isinstance(item, list):
                return [visit(child) for child in item]
            return item

        return visit(value)

    def _require_origin(self, origin: TurnExecutionOrigin) -> CapabilityConnection:
        if origin.registry is not self:
            raise ClientCapabilityError("CLIENT_OFFLINE", "This turn belongs to another capability registry")
        conn = self.connection(origin.device_id, origin.client_instance_id)
        if (
            conn is None
            or conn.generation != origin.generation
            or conn.auth_epoch != origin.auth_epoch
        ):
            if (self._device_block_epoch.get(origin.device_id, -1) > origin.auth_epoch
                    or conn is not None and conn.auth_epoch > origin.auth_epoch):
                raise ClientCapabilityError(
                    "CLIENT_REVOKED",
                    "this turn predates the client's current authorization",
                    {"retryable": False},
                )
            raise ClientCapabilityError(
                "CLIENT_OFFLINE", "the client capability host for this turn is offline",
            )
        return conn

    def _catalog_host(self, origin: TurnExecutionOrigin) -> CapabilityConnection | _DetachedCatalog:
        try:
            return self._require_origin(origin)
        except ClientCapabilityError as error:
            if error.code != "CLIENT_OFFLINE" or origin.registry is not self:
                raise
            key = (origin.device_id, origin.client_instance_id)
            snapshot = self._detached_catalogs.get(key)
            if (snapshot is not None and snapshot.expires_at > time.monotonic()
                    and snapshot.host_identity.origin_key == (*key, origin.generation, origin.auth_epoch)):
                return snapshot
            raise

    @staticmethod
    def _catalog_server(host: CapabilityConnection | _DetachedCatalog, server_name: str) -> dict[str, Any]:
        server = host.catalog.get(server_name)
        if server is None:
            raise ClientCapabilityError(
                "MCP_NOT_FOUND", f"client MCP {server_name!r} is not advertised by this host",
            )
        return server

    def _catalog_tool(self, host: CapabilityConnection | _DetachedCatalog,
                      server_name: str, tool_name: str) -> dict[str, Any]:
        server = self._catalog_server(host, server_name)
        tool = next((item for item in server["tools"] if item["name"] == tool_name), None)
        if tool is None:
            raise ClientCapabilityError("TOOL_NOT_FOUND", f"client MCP {server_name!r} has no tool {tool_name!r}")
        return tool

    def _require_server(
        self, origin: TurnExecutionOrigin, server_name: str,
    ) -> tuple[CapabilityConnection, dict[str, Any]]:
        conn = self._require_origin(origin)
        return conn, self._catalog_server(conn, server_name)
