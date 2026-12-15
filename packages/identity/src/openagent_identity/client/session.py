"""Authenticated dialer: opens cert-prefixed Iroh streams to a target NodeId.

Built on top of ``IrohNode.dial`` — adds the cert framing the gateway
expects (4-byte length prefix + cert wire) and a small connection
pool so multiple concurrent HTTP requests share one Iroh connection.

Used by the CLI's ``GatewayClient``, the desktop-app sidecar, and any
agent acting as a federation client of another network.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from openagent_identity.auth.device_cert import (
    DeviceCert,
    verify_cert,
)
from openagent_identity.iroh_node import DialError, IrohNode, NetworkAlpn

logger = logging.getLogger(__name__)

_STREAM_SETUP_TIMEOUT = 12.0
_LOOPBACK_SHUTDOWN_GRACE = 0.25


@dataclass
class NetworkBinding:
    """Everything the dialer needs to talk to one network."""

    network_id: str
    network_name: str
    coordinator_node_id: str
    coordinator_pubkey_bytes: bytes
    our_handle: str
    # Invite hints apply only to the exact coordinator, never another peer.
    coordinator_relay_url: str | None = None
    coordinator_addresses: tuple[str, ...] = ()


class _StreamDialer:
    """Share connection recovery, never authorization, across the two HTTP protocols."""

    def __init__(self, node: IrohNode) -> None:
        self._node = node
        self._connections: dict[str, object] = {}
        self._connections_lock = asyncio.Lock()

    async def _dial(self, node_id: str) -> object:
        raise NotImplementedError

    async def _write_prefix(self, send: object) -> None:
        raise NotImplementedError

    async def _open_stream(self, target_node_id: str) -> "GatewayStream":
        # Only the handshake may be repeated. Once this stream is handed to
        # the caller the HTTP body has exactly one destination and one attempt.
        for attempt in range(2):
            connection = bi = None
            try:
                async with asyncio.timeout(_STREAM_SETUP_TIMEOUT):
                    connection = await self._get_or_open_connection(target_node_id)
                    bi = await connection.open_bi()
                    send, recv = bi.send(), bi.recv()
                    await self._write_prefix(send)
                    return GatewayStream(send=send, recv=recv, target_node_id=target_node_id)
            except Exception as error:
                if connection is not None:
                    # A single reset stream or exhausted stream credit must
                    # not close unrelated requests on the same connection.
                    await self._evict_connection(
                        target_node_id, connection, close=bi is None and not isinstance(error, TimeoutError),
                    )
                if attempt or (connection is None and not isinstance(error, (TimeoutError, DialError))):
                    raise
        raise AssertionError("unreachable")

    async def _get_or_open_connection(self, node_id: str) -> object:
        async with self._connections_lock:
            conn = self._connections.get(node_id)
            # Unlike closed(), the native close_reason() is a non-blocking
            # status check. In-process transports may not expose it.
            reason = getattr(conn, "close_reason", None)
            if reason is not None and reason() is not None:
                self._connections.pop(node_id, None)
                conn = None
            if conn is None:
                conn = await self._dial(node_id)
                self._connections[node_id] = conn
            return conn

    async def _evict_connection(self, node_id: str, connection: object, *, close: bool = True) -> None:
        """Remove only *connection*, preserving a concurrent replacement."""

        async with self._connections_lock:
            if self._connections.get(node_id) is connection:
                self._connections.pop(node_id, None)
        if not close:
            return
        try:
            # ``Connection.close`` is sync in iroh-py 0.35. It is harmless if
            # open_bi failed because the connection was already closed.
            connection.close(0, b"")
        except Exception:
            pass

    async def close(self) -> None:
        async with self._connections_lock:
            for conn in self._connections.values():
                try:
                    # ``Connection.close`` is sync in iroh-py 0.35.
                    conn.close(0, b"")
                except Exception:
                    pass
            self._connections.clear()


class SessionDialer(_StreamDialer):
    """Holds a cert + opens authed gateway streams to a target agent.

    The cert is mutable — ``update_cert`` swaps in a freshly-refreshed
    one without dropping in-flight HTTP keep-alives. All actively-used
    connections continue to use whatever cert was current at the time
    they were opened; new connections pick up the new cert.
    """

    def __init__(
        self,
        *,
        node: IrohNode,
        binding: NetworkBinding,
        cert_wire: bytes,
    ) -> None:
        super().__init__(node)
        self._binding = binding
        self._cert_wire = cert_wire
        self._cert_lock = asyncio.Lock()

    @property
    def binding(self) -> NetworkBinding:
        return self._binding

    @property
    def cert_wire(self) -> bytes:
        return self._cert_wire

    async def update_cert(self, cert_wire: bytes) -> None:
        async with self._cert_lock:
            self._cert_wire = cert_wire

    def parsed_cert(self) -> DeviceCert:
        """Return the parsed cert (verified against the pinned coordinator pubkey)."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        pubkey = Ed25519PublicKey.from_public_bytes(self._binding.coordinator_pubkey_bytes)
        return verify_cert(
            self._cert_wire,
            coordinator_pubkey=pubkey,
            expected_network_id=self._binding.network_id,
        )

    # ── Connection / stream pool ─────────────────────────────────

    async def open_gateway_stream(self, target_node_id: str) -> "GatewayStream":
        """Open one bi-stream to *target_node_id* with the cert prefix attached.

        Reuses the underlying Iroh connection if we already have one
        to the same NodeId; opens a fresh one otherwise.
        """
        return await self._open_stream(target_node_id)

    async def _write_prefix(self, send: object) -> None:
        async with self._cert_lock:
            cert = self._cert_wire
        await send.write_all(len(cert).to_bytes(4, "big") + cert)

    async def _dial(self, node_id: str) -> object:
        hints = {}
        if node_id == self._binding.coordinator_node_id:
            if self._binding.coordinator_relay_url:
                hints["relay_url"] = self._binding.coordinator_relay_url
            if self._binding.coordinator_addresses:
                hints["addresses"] = list(self._binding.coordinator_addresses)
        return await self._node.dial(node_id, NetworkAlpn.GATEWAY, **hints)


class AgentDialer(_StreamDialer):
    """Dialer for the ``openagent/agent/1`` ALPN.

    Unlike ``SessionDialer``, no cert prefix is written — the Iroh QUIC
    handshake itself proves node_id ownership, so the remote ``AgentSite``
    authenticates the caller by the connection's ``remote_node_id()``.

    Used by ``handle_peer_chat`` for agent-type peer networks (those that
    joined via an agent invite ticket rather than SRP user login).
    """

    def __init__(
        self,
        *,
        node: IrohNode,
        target_node_id: str,
        relay_url: str | None = None,
        addresses: list[str] | None = None,
    ) -> None:
        super().__init__(node)
        self.target_node_id = target_node_id
        # First-contact hints (from an invite ticket or descriptor), passed to
        # ``IrohNode.dial``; None relies on iroh discovery.
        self.relay_url = relay_url
        self.addresses = list(addresses) if addresses else None

    async def open_agent_stream(self) -> "GatewayStream":
        """Open one bi-stream to the target using the AGENT ALPN (no cert prefix)."""
        return await self._open_stream(self.target_node_id)

    async def _write_prefix(self, send: object) -> None:
        # The peer verifies the node identity directly on the connection.
        return

    async def _dial(self, node_id: str) -> object:
        hints = {}
        if self.relay_url:
            hints["relay_url"] = self.relay_url
        if self.addresses:
            hints["addresses"] = self.addresses
        return await self._node.dial(node_id, NetworkAlpn.AGENT, **hints)


@dataclass
class GatewayStream:
    """One open bi-stream after the cert prefix has been written.

    Pass the ``send`` / ``recv`` objects to ``IrohStreamReader`` /
    ``IrohStreamWriter`` to wrap them in asyncio streams that aiohttp's
    HTTP client can consume.
    """

    send: object
    recv: object
    target_node_id: str

    async def close(self) -> None:
        try:
            finish = getattr(self.send, "finish", None) or getattr(self.send, "close", None)
            if finish is not None:
                await finish()
        except Exception:
            pass


# ── aiohttp ClientSession bound to a SessionDialer ────────────────────────
#
# The CLI / app talk to the gateway via HTTP+WS over Iroh. aiohttp's
# ``ClientSession`` is hard to retarget without monkey-patching: it
# wants a TCP connector. The cleanest path is to expose an HTTP/1.1
# endpoint over a Unix-domain socket (or, on Windows, a named pipe)
# that proxies bytes onto the Iroh stream — a "loopback adapter".
#
# We implement this proxy here so the CLI's existing aiohttp code keeps
# working unchanged. ``serve_loopback`` listens on an OS-assigned local
# port; every accepted TCP connection is wrapped in a fresh GatewayStream
# from the dialer.


class LoopbackProxy:
    """Tiny TCP↔Iroh proxy so aiohttp can talk to the gateway via HTTP.

    ``start`` returns the (host, port) we bound on. Hand
    ``http://host:port`` to aiohttp's ``ClientSession`` — every TCP connection
    gets a fresh Iroh stream opened by *stream_factory*.

    Two factory patterns:

    - Cert-based (GATEWAY ALPN): pass ``dialer`` + ``target_node_id``
      and the proxy calls ``dialer.open_gateway_stream(target_node_id)``.
    - Agent-based (AGENT ALPN): pass ``stream_factory`` directly —
      typically ``AgentDialer.open_agent_stream``.
    """

    def __init__(
        self,
        *,
        dialer: "SessionDialer | None" = None,
        target_node_id: str | None = None,
        stream_factory=None,
    ) -> None:
        if stream_factory is not None:
            self._stream_factory = stream_factory
        elif dialer is not None and target_node_id is not None:
            # Legacy / cert-based path: capture as a lambda so the
            # factory is always an async callable with no arguments.
            _d, _t = dialer, target_node_id
            self._stream_factory = lambda: _d.open_gateway_stream(_t)
        else:
            raise ValueError(
                "LoopbackProxy requires either stream_factory or both dialer and target_node_id"
            )
        self._target = target_node_id or "unknown"
        self._server: asyncio.AbstractServer | None = None
        self._sockname: tuple[str, int] | None = None
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}

    @property
    def base_url(self) -> str:
        if self._sockname is None:
            raise RuntimeError("LoopbackProxy.start() not awaited")
        host, port = self._sockname
        return f"http://{host}:{port}"

    @property
    def ws_url(self) -> str:
        if self._sockname is None:
            raise RuntimeError("LoopbackProxy.start() not awaited")
        host, port = self._sockname
        return f"ws://{host}:{port}/ws"

    async def start(self) -> tuple[str, int]:
        if self._sockname is not None:
            return self._sockname
        self._server = await asyncio.start_server(
            self._accept_local, host="127.0.0.1", port=0,
        )
        sock = self._server.sockets[0].getsockname()
        # ``getsockname`` returns (host, port[, ...]) — keep the first 2.
        self._sockname = (sock[0], sock[1])
        return self._sockname

    def _accept_local(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._server is None:
            writer.close()
            return
        task = asyncio.create_task(self._handle_local(reader, writer), name="iroh-loopback-client")
        self._clients[task] = writer
        task.add_done_callback(self._client_done)

    def _client_done(self, task: asyncio.Task) -> None:
        self._clients.pop(task).close()
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.debug("Loopback client disconnected (%s)", type(error).__name__)

    async def stop(self) -> None:
        server, self._server = self._server, None
        self._sockname = None
        if server is None:
            return
        server.close()
        # A listener close does not release accepted sockets. In recent
        # asyncio versions wait_closed() itself waits for them to leave.
        if self._clients:
            _, pending = await asyncio.wait(tuple(self._clients), timeout=_LOOPBACK_SHUTDOWN_GRACE)
            for task in pending:
                self._clients[task].transport.abort()
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()

    async def _handle_local(
        self,
        local_reader: asyncio.StreamReader,
        local_writer: asyncio.StreamWriter,
    ) -> None:
        """Forward exactly one TCP connection onto its own Iroh stream."""
        try:
            async with asyncio.timeout(30):
                stream = await self._stream_factory()
        except Exception as error:
            logger.warning("Loopback dial failed (%s)", type(error).__name__)
            return

        async def local_to_iroh() -> None:
            while data := await local_reader.read(64 * 1024):
                await stream.send.write_all(data)
            finish = getattr(stream.send, "finish", None)
            if finish:
                await finish()

        async def iroh_to_local() -> None:
            while chunk := await stream.recv.read(64 * 1024):
                local_writer.write(chunk)
                await local_writer.drain()
            local_writer.close()

        # If either pump fails, stop its sibling instead of leaving a local
        # socket waiting forever. A normal TCP FIN still permits a response.
        async with asyncio.TaskGroup() as group:
            group.create_task(local_to_iroh())
            group.create_task(iroh_to_local())
