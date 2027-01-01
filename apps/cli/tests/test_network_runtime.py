from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import iroh

from openagent_cli import main
from openagent_cli.client import EXIT_NODE_GRACE, GatewayClient
from openagent_cli.network import user_store
from openagent_cli.network.client.session import NetworkBinding, SessionDialer
from openagent_cli.network.identity import Identity, user_identity_path
from openagent_cli.network.iroh_node import IrohNode, NetworkAlpn


class _Connection:
    def close(self, _code, _reason):
        return None


class _DialNode:
    def __init__(self):
        self.calls: list[dict] = []

    async def dial(self, node_id, alpn, *, relay_url=None, addresses=None):
        self.calls.append({
            "node_id": node_id,
            "alpn": alpn,
            "relay_url": relay_url,
            "addresses": addresses,
        })
        return _Connection()


class _LifecycleNode:
    def __init__(self):
        self.started = False
        self.stopped = False

    async def start(self):
        self.started = True

    async def stop(self, *, grace=None):
        self.stopped = True
        self.grace = grace


class _LifecycleDialer:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _Proxy:
    ws_url = "ws://127.0.0.1:1/ws"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.stopped = False

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True


class CoordinatorHintTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_dialer_uses_hints_only_for_coordinator_node(self):
        node = _DialNode()
        binding = NetworkBinding(
            network_id="network-1",
            network_name="local",
            coordinator_node_id="coordinator-node",
            coordinator_pubkey_bytes=b"x" * 32,
            our_handle="alice",
            coordinator_relay_url="https://relay.invalid",
            coordinator_addresses=("127.0.0.1:45000", "[::1]:45000"),
        )
        dialer = SessionDialer(node=node, binding=binding, cert_wire=b"cert")

        first = await dialer._get_or_open_connection("coordinator-node")
        self.assertIs(first, await dialer._get_or_open_connection("coordinator-node"))
        await dialer._get_or_open_connection("agent-node")

        self.assertEqual(node.calls, [
            {
                "node_id": "coordinator-node",
                "alpn": NetworkAlpn.GATEWAY,
                "relay_url": "https://relay.invalid",
                "addresses": ["127.0.0.1:45000", "[::1]:45000"],
            },
            {
                "node_id": "agent-node",
                "alpn": NetworkAlpn.GATEWAY,
                "relay_url": None,
                "addresses": None,
            },
        ])

    async def test_from_network_forwards_saved_hints_to_refresh_lookup_and_binding(self):
        relay = "https://relay.invalid"
        addresses = ["127.0.0.1:46000"]
        network = SimpleNamespace(
            network_id="network-1",
            name="local",
            handle="alice",
            coordinator_node_id="coordinator-node",
            coordinator_pubkey_bytes=b"x" * 32,
            coordinator_relay_url=relay,
            coordinator_addresses=addresses,
        )
        store = SimpleNamespace(active_agent=None)
        node = _LifecycleNode()
        dialer = _LifecycleDialer()
        captured: dict = {}

        def make_dialer(**kwargs):
            captured["binding"] = kwargs["binding"]
            return dialer

        async def list_agents(**kwargs):
            captured["lookup"] = kwargs
            return [{"handle": "agent", "node_id": "coordinator-node"}]

        refresh = AsyncMock(return_value=b"refreshed-cert")
        with (
            patch("openagent_cli.client.user_store.load", return_value=store),
            patch("openagent_cli.client.user_store.find", return_value=network),
            patch("openagent_cli.client.user_store.ensure_user_identity_dir"),
            patch("openagent_cli.client.user_store.user_identity_path", return_value="identity"),
            patch("openagent_cli.client.user_store.device_port", return_value=41234),
            patch("openagent_cli.client.user_store.read_cert", return_value=None),
            patch("openagent_cli.client.user_store.write_cert"),
            patch("openagent_cli.network.user_store.save"),
            patch("openagent_cli.client.load_or_create_identity", return_value=object()),
            patch("openagent_cli.client.IrohNode", return_value=node) as make_node,
            patch("openagent_cli.client.SessionDialer", side_effect=make_dialer),
            patch("openagent_cli.client.LoopbackProxy", side_effect=_Proxy),
            patch("openagent_cli.network.client.login.refresh_cert", refresh),
            patch("openagent_cli.network.client.login.list_agents", side_effect=list_agents),
        ):
            client = await GatewayClient.from_network(
                handle="alice",
                network_name="local",
                password="test-only-password",
            )

            with self.assertRaisesRegex(LookupError, "requested agent"):
                await GatewayClient.from_network(
                    handle="alice", network_name="local", password="test-only-password",
                    target_agent_handle="unlisted",
                )

        refresh_kwargs = refresh.await_args.kwargs
        self.assertEqual(refresh_kwargs["relay_url"], relay)
        self.assertEqual(refresh_kwargs["addresses"], addresses)
        self.assertEqual(captured["lookup"]["relay_url"], relay)
        self.assertEqual(captured["lookup"]["addresses"], addresses)
        self.assertEqual(captured["binding"].coordinator_relay_url, relay)
        self.assertEqual(
            captured["binding"].coordinator_addresses,
            tuple(addresses),
        )

        # A command comes back from the port its device used before.
        self.assertEqual(make_node.call_args.kwargs, {"bind_port": 41234})

        # A client that lives on waits for its node to drain.
        await client.disconnect()
        self.assertTrue(node.stopped)
        self.assertIsNone(node.grace)
        self.assertTrue(dialer.closed)

    async def test_agents_command_uses_saved_hints(self):
        network = SimpleNamespace(
            name="local",
            coordinator_node_id="coordinator-node",
            coordinator_relay_url="https://relay.invalid",
            coordinator_addresses=["127.0.0.1:47000"],
        )
        store = SimpleNamespace(
            active_network="local",
            active_agent=None,
            networks=[network],
        )
        node = _LifecycleNode()
        lookup = AsyncMock(return_value=[])
        with (
            patch("openagent_cli.network.user_store.load", return_value=store),
            patch("openagent_cli.network.user_store.find", return_value=network),
            patch("openagent_cli.network.user_store.ensure_user_identity_dir"),
            patch("openagent_cli.network.user_store.user_identity_path", return_value="identity"),
            patch("openagent_cli.network.user_store.device_port", return_value=41234),
            patch("openagent_cli.network.identity.load_or_create_identity", return_value=object()),
            patch("openagent_cli.network.iroh_node.IrohNode", return_value=node) as make_node,
            patch("openagent_cli.network.client.login.list_agents", lookup),
        ):
            await main._run_agents_cli("local")

        self.assertEqual(make_node.call_args.kwargs, {"bind_port": 41234})
        # The command exits after the listing: it does not wait for the drain.
        self.assertEqual(node.grace, EXIT_NODE_GRACE)

        self.assertEqual(lookup.await_args.kwargs, {
            "node": node,
            "coordinator_node_id": "coordinator-node",
            "relay_url": "https://relay.invalid",
            "addresses": ["127.0.0.1:47000"],
        })
        self.assertTrue(node.stopped)


class UserDirectoryOverrideTests(unittest.TestCase):
    def test_override_is_the_single_root_for_identity_store_and_certs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "isolated-user"
            with patch.dict(os.environ, {"OPENAGENT_USER_DIR": str(root)}):
                self.assertEqual(user_identity_path(), root / "identity.key")
                self.assertEqual(user_store.store_path(), root / "networks.toml")
                self.assertEqual(
                    user_store.cert_path_for("network/1", "Alice Smith"),
                    root / "certs" / "network_1__Alice_Smith.cert",
                )
                self.assertEqual(user_store.ensure_user_identity_dir(), root)

            self.assertTrue((root / "certs").is_dir())

    def test_saved_coordinator_hints_survive_reload_and_hintless_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"OPENAGENT_USER_DIR": tmp}):
                store = user_store.UserStore()
                user_store.add_or_update(
                    store,
                    name="local",
                    network_id="network-1",
                    coordinator_node_id="coordinator-node",
                    coordinator_pubkey_hex="00" * 32,
                    handle="alice",
                    coordinator_relay_url="https://relay.invalid",
                    coordinator_addresses=["127.0.0.1:48000"],
                )
                user_store.save(store)

                reloaded = user_store.load()
                updated = user_store.add_or_update(
                    reloaded,
                    name="local",
                    network_id="network-1",
                    coordinator_node_id="coordinator-node",
                    coordinator_pubkey_hex="00" * 32,
                    handle="alice",
                )

            self.assertEqual(updated.coordinator_relay_url, "https://relay.invalid")
            self.assertEqual(updated.coordinator_addresses, ["127.0.0.1:48000"])


class _Endpoint:
    def node_id(self):
        return "local-node"


class _RuntimeNode:
    def __init__(self):
        self.shutdown_called = False

    def endpoint(self):
        return _Endpoint()

    async def shutdown(self):
        self.shutdown_called = True


class _IrohRuntime:
    def __init__(self):
        self.runtime_node = _RuntimeNode()

    def node(self):
        return self.runtime_node


class DiscoveryOverrideTests(unittest.IsolatedAsyncioTestCase):
    async def test_none_override_builds_node_with_discovery_disabled(self):
        runtime = _IrohRuntime()
        options: dict = {}

        def capture_options(**kwargs):
            options.update(kwargs)
            return object()

        with (
            patch.dict(os.environ, {"OPENAGENT_IROH_DISCOVERY": " NoNe "}),
            patch("iroh.iroh_ffi.uniffi_set_event_loop"),
            patch("openagent_cli.network.iroh_node.iroh.NodeOptions", side_effect=capture_options),
            patch(
                "openagent_cli.network.iroh_node.iroh.Iroh.memory_with_options",
                new=AsyncMock(return_value=runtime),
            ),
        ):
            node = IrohNode(Identity.generate())
            await node.start()
            await node.stop()

        self.assertIs(options["node_discovery"], iroh.NodeDiscoveryConfig.NONE)
        self.assertTrue(runtime.runtime_node.shutdown_called)


class _ProvisioningNode:
    """Stands in for the node that ``connect`` logs in with."""

    made: list["_ProvisioningNode"] = []

    def __init__(self, identity, *, bind_port=None):
        self.bind_port = bind_port
        self.stops: list[float | None] = []
        type(self).made.append(self)

    async def start(self):
        return None

    async def stop(self, *, grace=None):
        self.stops.append(grace)


class CommandExitTests(unittest.IsolatedAsyncioTestCase):
    """Which commands wait for their network node to drain, and which leave at once."""

    def setUp(self):
        _ProvisioningNode.made = []

    def _membership(self):
        return SimpleNamespace(
            name="homelab", network_id="n1", handle="alice", coordinator_node_id="c" * 64,
            coordinator_pubkey_bytes=b"p" * 32, coordinator_pubkey_hex="70" * 32,
            coordinator_relay_url=None, coordinator_addresses=[],
        )

    def _provisioning(self, opened, login):
        return (
            patch("openagent_cli.network.iroh_node.IrohNode", _ProvisioningNode),
            patch("openagent_cli.network.identity.load_or_create_identity", return_value=object()),
            patch("openagent_cli.network.client.login.login", new=login),
            patch.object(user_store, "load", return_value=SimpleNamespace()),
            patch.object(user_store, "find", return_value=self._membership()),
            patch.object(user_store, "ensure_user_identity_dir"),
            patch.object(user_store, "user_identity_path", return_value=Path("identity.key")),
            patch.object(user_store, "device_port", return_value=41234),
            patch.object(user_store, "write_cert"),
            patch.object(user_store, "save"),
            patch.object(GatewayClient, "from_network", new=opened),
        )

    async def _connect(self, *, interactive, opened, login=None):
        from contextlib import ExitStack

        with ExitStack() as stack:
            for item in self._provisioning(opened, login or AsyncMock(return_value=b"cert")):
                stack.enter_context(item)
            return await main._run_connect(
                target="alice@homelab", password="secret", handle_override=None,
                target_agent_handle=None, interactive=interactive,
            )

    async def test_scripted_connect_prefers_the_device_port_and_leaves_without_the_drain(self):
        opened = AsyncMock(side_effect=AssertionError("scripted connect opens no gateway"))
        self.assertTrue(await self._connect(interactive=False, opened=opened))
        (node,) = _ProvisioningNode.made
        self.assertEqual(node.bind_port, 41234)
        self.assertEqual(node.stops, [EXIT_NODE_GRACE])

    async def test_interactive_connect_drains_its_first_node_before_it_starts_the_next(self):
        seen = []

        async def opened(**_kwargs):
            # The client that follows starts a node of its own in this process:
            # the first one must be gone, socket and all, by now.
            seen.append(list(_ProvisioningNode.made[0].stops))
            raise RuntimeError("stop here")

        self.assertFalse(await self._connect(interactive=True, opened=opened))
        self.assertEqual(seen, [[None]])

    async def test_a_failed_login_stops_the_node(self):
        from openagent_cli.network.client.login import LoginError

        opened = AsyncMock(side_effect=AssertionError("no gateway after a failed login"))
        joined = await self._connect(
            interactive=False, opened=opened, login=AsyncMock(side_effect=LoginError("no")),
        )
        self.assertFalse(joined)
        (node,) = _ProvisioningNode.made
        self.assertEqual(len(node.stops), 1)

    def _rest_client(self, **responses):
        client = SimpleNamespace(
            target_handle="racer", agent_name="racer", agent_version="1", shared_repl=None,
            disconnect=AsyncMock(), rest_get=AsyncMock(side_effect=lambda path: responses.get(path, {})),
            rest_post=AsyncMock(return_value={"ticket": "oa1x"}),
        )
        return client

    async def test_the_listing_commands_leave_through_the_one_shot_exit(self):
        net = SimpleNamespace(name="homelab", handle="alice")
        for run in (
            lambda: main._run_users_cli(None, None),
            lambda: main._run_members_cli(None, None),
            lambda: main._run_invitations_cli(None, None),
        ):
            client = self._rest_client()
            with patch.object(main, "_open_gateway_for_rest", new=AsyncMock(return_value=(client, net))):
                await run()
            client.disconnect.assert_awaited_once_with(exiting=True)

    async def test_the_terminal_waits_for_the_drain(self):
        client = self._rest_client()
        net = SimpleNamespace(name="homelab", handle="alice")
        with (
            patch.object(main, "_open_gateway_for_rest", new=AsyncMock(return_value=(client, net))),
            patch.object(main, "_run_terminal", new=AsyncMock()),
        ):
            await main._run_terminal_cli(None, None, None, None)
        client.disconnect.assert_awaited_once_with()

    async def test_the_interactive_client_waits_for_the_drain(self):
        client = self._rest_client()
        client.collaboration = lambda: SimpleNamespace(supported=AsyncMock(return_value=False))
        with patch.object(main.Prompt, "ask", side_effect=EOFError):
            await main._interactive_loop(client, network_name="homelab", handle="alice")
        client.disconnect.assert_awaited_once_with()

    def test_the_exit_grace_is_a_fraction_of_a_second(self):
        self.assertGreater(EXIT_NODE_GRACE, 0)
        self.assertLessEqual(EXIT_NODE_GRACE, 0.5)


if __name__ == "__main__":
    unittest.main()
