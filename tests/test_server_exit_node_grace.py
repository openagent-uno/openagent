"""A server whose process exits after stop bounds the drain of its network node; any other waits for it."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner

from openagent_identity.state import NetworkState
from openagent_server import cli as stock
from openagent_server.server import AgentServer


class _Node:
    def __init__(self):
        self.graces = []

    async def stop(self, *, grace=None):
        self.graces.append(grace)


def _state(node):
    state = NetworkState.__new__(NetworkState)
    state._device_revocation_task = None
    state.coordinator_service = SimpleNamespace(stop=AsyncMock())
    state.iroh_node = node
    return state


class ServerExitNodeGraceTests(unittest.IsolatedAsyncioTestCase):
    def _server(self):
        agent = SimpleNamespace(name="fixture", shutdown=AsyncMock())
        server = AgentServer(agent, {})
        server._stop_event = asyncio.Event()
        for item in (
            patch("openagent_server.server.elog"),
            patch("openagent_core.memory.vault.service.get_service",
                  return_value=SimpleNamespace(autocommit=AsyncMock())),
            patch("openagent_core.memory.vault.service.close_all", new=AsyncMock()),
        ):
            item.start()
            self.addCleanup(item.stop)
        return server

    async def test_a_server_that_lives_on_waits_for_the_whole_drain(self):
        server = self._server()
        self.assertIsNone(server.node_exit_grace)
        node = _Node()
        server._network_state = _state(node)
        await asyncio.wait_for(server.stop(), 5)
        self.assertEqual(node.graces, [None])
        self.assertIsNone(server._network_state)

    async def test_a_host_that_exits_next_bounds_the_drain(self):
        server = self._server()
        server.node_exit_grace = 0.5
        node = _Node()
        state = _state(node)
        server._network_state = state
        await asyncio.wait_for(server.stop(), 5)
        self.assertEqual(node.graces, [0.5])
        # The services in front of the node are still stopped first, in full.
        state.coordinator_service.stop.assert_awaited_once_with()

    async def test_a_network_state_without_the_bound_is_stopped_as_before(self):
        server = self._server()
        network = SimpleNamespace(stop=AsyncMock())
        server._network_state = network
        await asyncio.wait_for(server.stop(), 5)
        network.stop.assert_awaited_once_with()

    async def test_a_network_state_that_takes_no_bound_is_still_stopped_by_an_exiting_host(self):
        class Plain:
            stopped = 0

            async def stop(self):
                self.stopped += 1

        server = self._server()
        server.node_exit_grace = 0.5
        network = Plain()
        server._network_state = network
        await asyncio.wait_for(server.stop(), 5)
        self.assertEqual(network.stopped, 1)
        self.assertIsNone(server._network_state)

    async def test_the_bound_in_force_at_the_stop_is_the_one_used(self):
        server = self._server()
        server.node_exit_grace = 5.0
        node = _Node()
        server._network_state = _state(node)
        server.node_exit_grace = 0.25
        await asyncio.wait_for(server.stop(), 5)
        self.assertEqual(node.graces, [0.25])


class ServeSetsTheBoundTests(unittest.TestCase):
    def test_serve_bounds_the_drain_because_it_ends_the_process(self):
        class StopBeforeStart(Exception):
            pass

        class Server:
            node_exit_grace = None
            seen = None
            agent = SimpleNamespace()

            async def __aenter__(self):
                Server.seen = self.node_exit_grace
                raise StopBeforeStart

            async def __aexit__(self, *exc):
                return None

        def load(ctx, path):
            ctx.obj.update(config={"name": "fixture"}, config_path="fixture.yaml")

        with patch.object(stock, "_setup_agent_dir"), patch.object(stock, "setup_logging"), \
                patch.object(stock, "_startup_cleanup"), patch.object(stock, "_reload_context_config", load), \
                patch.object(stock, "_managed_temp_root", return_value=None), \
                patch.object(stock.paths, "get_agent_dir", return_value=None), \
                patch("openagent_server.update_guard.boot_guard", return_value=None), \
                patch.object(stock.AgentServer, "from_config", return_value=Server()):
            result = CliRunner().invoke(stock.main, ["serve", "--no-auto-init"])
        self.assertIsInstance(result.exception, StopBeforeStart, result.exception)
        self.assertEqual(Server.seen, stock.SERVE_EXIT_NODE_GRACE)
        self.assertEqual(stock.SERVE_EXIT_NODE_GRACE, 0.5)


if __name__ == "__main__":
    unittest.main()
