from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp

from openagent_cli.client import (
    CLI_CLIENT_CAPABILITIES,
    EXIT_NODE_GRACE,
    GatewayClient,
    _StreamCollector,
    _session_open_frame,
    _text_final_frame,
)


class _WebSocket:
    def __init__(self, auth_reply=None, frames=()):
        self.closed = False
        self.auth_reply = auth_reply or {"type": "auth_ok"}
        self.frames = list(frames)
        self.sent = []

    async def send_json(self, payload):
        self.sent.append(payload)

    async def receive_json(self):
        return self.auth_reply

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)


async def _noop(*_args, **_kwargs):
    return None


class _Session:
    def __init__(self, ws=None, block=False):
        self.ws = ws
        self.block = block
        self.started = asyncio.Event()
        self.closed = False

    async def ws_connect(self, _url):
        self.started.set()
        if self.block:
            await asyncio.Event().wait()
        return self.ws

    async def close(self):
        self.closed = True


class _Node:
    def __init__(self):
        self.started = False
        self.stopped = False

    async def start(self):
        self.started = True

    async def stop(self, *, grace=None):
        self.stopped = True
        self.grace = grace


class _Dialer:
    def __init__(self, **_kwargs):
        self.closed = False

    async def close(self):
        self.closed = True


class GatewayLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_cli_session_open_advertises_attachment_only_surface(self):
        frame = _session_open_frame(
            "session-1",
            profile="batched",
            language=None,
            client_kind="cli",
        )
        self.assertEqual(frame["client_capabilities"], CLI_CLIENT_CAPABILITIES)
        self.assertTrue(frame["client_capabilities"]["attachments"])
        self.assertFalse(frame["client_capabilities"]["inline_ui"])
        # A client that does not say leaves the burst window to the server.
        self.assertNotIn("coalesce_window_ms", frame)

    async def test_a_complete_message_tells_the_server_not_to_wait_for_a_burst(self):
        frame = _session_open_frame(
            "session-1", profile="batched", language=None, client_kind="cli", coalesce_window_ms=0,
        )
        self.assertEqual(frame["coalesce_window_ms"], 0)

    async def test_text_final_carries_durable_structured_attachments(self):
        attachment = {
            "artifact_id": "artifact-1",
            "filename": "report.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 42,
            "sha256": "a" * 64,
            "type": "file",
        }
        frame = _text_final_frame(
            "session-1", "Inspect the attached report.", "user_typed", [attachment]
        )
        self.assertEqual(frame["attachments"], [attachment])
        self.assertNotIn("path", frame["attachments"][0])

    async def test_from_network_cancellation_closes_node_and_dialer(self):
        node = _Node()
        dialer = _Dialer()
        lookup_started = asyncio.Event()

        async def blocked_agent_lookup(**_kwargs):
            lookup_started.set()
            await asyncio.Event().wait()

        network = SimpleNamespace(
            network_id="network-1",
            name="test-network",
            handle="alice",
            coordinator_node_id="coordinator-node",
            coordinator_pubkey_bytes=b"x" * 32,
        )
        store = SimpleNamespace(active_agent=None)
        with (
            patch("openagent_cli.client.user_store.load", return_value=store),
            patch("openagent_cli.client.user_store.find", return_value=network),
            patch("openagent_cli.client.user_store.ensure_user_identity_dir"),
            patch("openagent_cli.client.user_store.user_identity_path", return_value="identity"),
            patch("openagent_cli.client.user_store.device_port", return_value=None),
            patch("openagent_cli.client.user_store.read_cert", return_value=b"cert"),
            patch("openagent_cli.client.load_or_create_identity", return_value=object()),
            patch("openagent_cli.client.IrohNode", return_value=node),
            patch("openagent_cli.client.SessionDialer", return_value=dialer),
            patch("openagent_cli.network.auth.device_cert.verify_cert", return_value=object()),
            patch(
                "cryptography.hazmat.primitives.asymmetric.ed25519."
                "Ed25519PublicKey.from_public_bytes",
                return_value=object(),
            ),
            patch(
                "openagent_cli.network.client.login.list_agents",
                side_effect=blocked_agent_lookup,
            ),
        ):
            task = asyncio.create_task(GatewayClient.from_network(
                handle="alice", network_name="test-network",
            ))
            await lookup_started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertTrue(node.started)
        self.assertTrue(node.stopped)
        self.assertTrue(dialer.closed)

    async def test_auth_failure_closes_websocket_and_session(self):
        ws = _WebSocket({"type": "auth_error", "reason": "private input"})
        session = _Session(ws)
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session):
            with self.assertRaisesRegex(ConnectionError, "authentication failed"):
                await client.connect()
        self.assertTrue(ws.closed)
        self.assertTrue(session.closed)

    async def test_a_gateway_that_is_still_starting_is_dialed_again_on_the_same_node(self):
        class Refusing(_Session):
            dials = 0

            async def ws_connect(self, _url):
                self.dials += 1
                if self.dials < 3:
                    raise aiohttp.ClientConnectionError("gateway not listening yet")
                return self.ws

        session = Refusing(_WebSocket({"type": "auth_ok", "agent_name": "a"}))
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        client._node = node = _Node()
        with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session), \
                patch("openagent_cli.client.GATEWAY_DIAL_INTERVAL", 0.01), \
                patch.object(GatewayClient, "_start_local_capabilities", new=_noop), \
                patch.object(GatewayClient, "_listen", new=_noop):
            await client.connect(wait_seconds=5)
        self.assertEqual(session.dials, 3)
        self.assertFalse(node.stopped)
        self.assertFalse(session.closed)
        await client.disconnect()

    async def test_a_command_that_exits_does_not_wait_for_its_node_to_drain(self):
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        client._node = node = _Node()
        await client.disconnect(exiting=True)
        self.assertTrue(node.stopped)
        self.assertEqual(node.grace, EXIT_NODE_GRACE)
        self.assertIsNone(client._node)

    async def test_a_client_that_lives_on_waits_for_its_node_to_drain(self):
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        client._node = node = _Node()
        await client.disconnect()
        self.assertTrue(node.stopped)
        self.assertIsNone(node.grace)

    async def test_a_refused_gateway_fails_at_once_without_a_wait(self):
        class Refusing(_Session):
            dials = 0

            async def ws_connect(self, _url):
                self.dials += 1
                raise aiohttp.ClientConnectionError("gateway not listening yet")

        for wait, least in ((0.0, 1), (0.05, 2)):
            session = Refusing()
            client = GatewayClient(url="ws://127.0.0.1:1/ws")
            with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session), \
                    patch("openagent_cli.client.GATEWAY_DIAL_INTERVAL", 0.01):
                with self.assertRaises(aiohttp.ClientConnectionError):
                    await client.connect(wait_seconds=wait)
            self.assertGreaterEqual(session.dials, least)
            if not wait:
                self.assertEqual(session.dials, 1)
            self.assertTrue(session.closed)

    async def test_a_gateway_that_answers_with_a_refusal_is_not_dialed_again(self):
        def handshake(status):
            return aiohttp.WSServerHandshakeError(None, (), status=status, message="refused")

        class Answering(_Session):
            def __init__(self, statuses, ws=None):
                super().__init__(ws)
                self.statuses = list(statuses)
                self.dials = 0

            async def ws_connect(self, _url):
                self.dials += 1
                if self.statuses:
                    raise handshake(self.statuses.pop(0))
                return self.ws

        for status in (401, 403, 404):
            session = Answering([status, status, status])
            client = GatewayClient(url="ws://127.0.0.1:1/ws")
            with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session), \
                    patch("openagent_cli.client.GATEWAY_DIAL_INTERVAL", 0.01):
                with self.assertRaises(aiohttp.WSServerHandshakeError):
                    await client.connect(wait_seconds=5)
            self.assertEqual(session.dials, 1, status)
            self.assertTrue(session.closed)

        session = Answering([503, 502], _WebSocket({"type": "auth_ok", "agent_name": "a"}))
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session), \
                patch("openagent_cli.client.GATEWAY_DIAL_INTERVAL", 0.01), \
                patch.object(GatewayClient, "_start_local_capabilities", new=_noop), \
                patch.object(GatewayClient, "_listen", new=_noop):
            await client.connect(wait_seconds=5)
        self.assertEqual(session.dials, 3)
        await client.disconnect()

    async def test_one_dial_cannot_outlast_the_wait(self):
        session = _Session(block=True)
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        started = asyncio.get_running_loop().time()
        with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session), \
                patch("openagent_cli.client.GATEWAY_DIAL_INTERVAL", 0.01):
            with self.assertRaises(asyncio.TimeoutError):
                await client.connect(wait_seconds=0.2)
        self.assertLess(asyncio.get_running_loop().time() - started, 5)
        self.assertTrue(session.closed)

    async def test_connect_cancellation_closes_session(self):
        session = _Session(block=True)
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        with patch("openagent_cli.client.aiohttp.ClientSession", return_value=session):
            task = asyncio.create_task(client.connect())
            await session.started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(session.closed)

    async def test_listener_protocol_failure_releases_pending_turn(self):
        bad_frame = aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, "not-json", "")
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        client._ws = _WebSocket(frames=(bad_frame,))  # type: ignore[assignment]
        collector = _StreamCollector()
        client._stream_pending["session-1"] = collector
        client._listener_task = asyncio.current_task()

        await client._listen()

        self.assertTrue(collector.done.is_set())
        self.assertTrue(collector.errored)
        self.assertEqual(collector.error_text, "Gateway connection closed")

    async def test_gateway_error_text_is_not_logged(self):
        frame = aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps({
            "type": "error", "text": "database locked private query",
        }), "")
        client = GatewayClient(url="ws://127.0.0.1:1/ws")
        client._ws = _WebSocket(frames=(frame,))  # type: ignore[assignment]
        with self.assertLogs("openagent_cli.client", level="WARNING") as captured:
            await client._listen()
        self.assertNotIn("database locked", "\n".join(captured.output))
