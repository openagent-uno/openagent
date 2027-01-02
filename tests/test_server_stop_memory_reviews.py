"""A stop closes the conversations and lets the running memory review finish before what it saves through."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from openagent_server import server as server_module
from openagent_server.server import AgentServer


class StopOrderTests(unittest.IsolatedAsyncioTestCase):
    def build(self, config=None, *, drain=None, close_sessions=None):
        self.order = []

        def step(name, effect=None):
            async def run(*args, **kwargs):
                self.order.append((name, *args))
                if effect is not None:
                    await effect()
            return run

        self.agent = SimpleNamespace(
            name="stop-order-fixture", shutdown=step("agent.shutdown"),
            drain_memory_reviews=step("reviews.drain", drain),
        )
        self.gateway = SimpleNamespace(
            runtime_service=SimpleNamespace(runtime=None),
            close_stream_sessions=step("sessions.close", close_sessions),
            stop=step("gateway.stop"),
        )
        self.server = AgentServer(self.agent, config or {})
        self.server._gateway = self.gateway
        self.server._stop_event = asyncio.Event()
        patches = [
            patch("openagent_server.server.elog"),
            patch("openagent_core.memory.vault.service.get_service",
                  return_value=SimpleNamespace(autocommit=step("vault.autocommit"))),
            patch("openagent_core.memory.vault.service.close_all", new=step("vault.close")),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def names(self):
        return [entry[0] for entry in self.order]

    async def test_sessions_and_reviews_end_before_the_vault_and_the_gateway_close(self):
        self.build()
        await asyncio.wait_for(self.server.stop(), 3)
        self.assertEqual(self.names(), [
            "sessions.close", "reviews.drain", "vault.autocommit", "vault.close",
            "gateway.stop", "agent.shutdown",
        ])
        # The grace is the one of the agent's settings: five seconds by default.
        self.assertEqual(self.order[1], ("reviews.drain", 5.0))
        self.assertTrue(self.server._stop_event.is_set())

    async def test_the_grace_follows_the_configuration(self):
        self.build({"memory": {"vault_reminder": {"review_stop_grace_seconds": 1.5}}})
        await asyncio.wait_for(self.server.stop(), 3)
        self.assertEqual(self.order[1], ("reviews.drain", 1.5))
        self.build({"memory": {"vault_reminder": {"enabled": False}}})
        await asyncio.wait_for(self.server.stop(), 3)
        self.assertEqual(self.order[1], ("reviews.drain", 0.0))

    async def test_a_drain_that_outlasts_its_budget_is_cancelled_and_skips_nothing(self):
        cancelled = []

        async def hang():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        self.build({"memory": {"vault_reminder": {"review_stop_grace_seconds": 0.1}}}, drain=hang)
        with patch.object(server_module, "_REVIEW_CANCEL_SECONDS", 0.1):
            with self.assertLogs("openagent_server.server", level="WARNING"):
                await asyncio.wait_for(self.server.stop(), 3)
        self.assertEqual(cancelled, [True])
        self.assertEqual(self.names()[2:], ["vault.autocommit", "vault.close", "gateway.stop", "agent.shutdown"])

    async def test_sessions_that_do_not_close_still_leave_the_rest_of_the_stop(self):
        async def hang():
            await asyncio.Future()

        async def fail():
            raise RuntimeError("a session refused to close")

        for effect in (hang, fail):
            self.build(close_sessions=effect)
            with patch.object(server_module, "_SESSIONS_STOP_SECONDS", 0.1):
                with self.assertLogs("openagent_server.server", level="WARNING"):
                    await asyncio.wait_for(self.server.stop(), 3)
            self.assertEqual(self.names(), [
                "sessions.close", "reviews.drain", "vault.autocommit", "vault.close",
                "gateway.stop", "agent.shutdown",
            ])

    async def test_a_step_that_ignores_its_cancellation_is_left_behind_at_its_bound(self):
        released = asyncio.Event()

        async def deaf():
            # What a step does that waits for a run whose model call swallows cancellations.
            while not released.is_set():
                try:
                    await asyncio.sleep(.02)
                except asyncio.CancelledError:
                    pass

        self.build()
        for name in ("sessions.close", "reviews.drain", "gateway.stop"):
            owner, attribute = {"sessions.close": (self.gateway, "close_stream_sessions"),
                                "reviews.drain": (self.agent, "drain_memory_reviews"),
                                "gateway.stop": (self.gateway, "stop")}[name]
            real = getattr(owner, attribute)

            async def never(*args, real=real, **kwargs):
                await real(*args, **kwargs)
                await deaf()

            setattr(owner, attribute, never)
        self.server.config = {"memory": {"vault_reminder": {"review_stop_grace_seconds": 0.1}}}
        loop = asyncio.get_running_loop()
        started = loop.time()
        with patch.object(server_module, "_SESSIONS_STOP_SECONDS", 0.1), \
                patch.object(server_module, "_REVIEW_CANCEL_SECONDS", 0.1), \
                patch.object(server_module, "_GATEWAY_STOP_SECONDS", 0.1), \
                patch.object(server_module, "_STEP_SETTLE_SECONDS", 0.1):
            with self.assertLogs("openagent_server.server", level="WARNING"):
                await asyncio.wait_for(self.server.stop(), 5)
        # Three steps at their bound, each waited for a moment more, and none skipped.
        self.assertLess(loop.time() - started, 2)
        self.assertEqual(self.names(), [
            "sessions.close", "reviews.drain", "vault.autocommit", "vault.close",
            "gateway.stop", "agent.shutdown",
        ])
        released.set()
        await asyncio.sleep(.1)

    async def test_a_bounded_step_returns_what_it_returns_and_goes_when_the_stop_is_cancelled(self):
        async def value():
            return 7

        self.assertEqual(await server_module._within(value(), 1), 7)

        async def fail():
            raise RuntimeError("no")

        with self.assertRaises(RuntimeError):
            await server_module._within(fail(), 1)
        cancelled = []

        async def hang():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        with self.assertRaises(asyncio.TimeoutError):
            await server_module._within(hang(), .05)
        outer = asyncio.create_task(server_module._within(hang(), 30))
        await asyncio.sleep(.05)
        outer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await outer
        await asyncio.sleep(0)
        self.assertEqual(cancelled, [True, True])

    async def test_an_agent_or_gateway_without_the_step_stops_as_before(self):
        self.build()
        del self.agent.drain_memory_reviews
        del self.gateway.close_stream_sessions
        await asyncio.wait_for(self.server.stop(), 3)
        self.assertEqual(self.names(), ["vault.autocommit", "vault.close", "gateway.stop", "agent.shutdown"])


class GatewayCloseSessionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_open_session_is_closed_once_and_a_second_call_finds_none(self):
        from openagent_server.gateway.server import Gateway

        closed = []

        def holder(name, error=None):
            async def close():
                closed.append(name)
                if error is not None:
                    raise error
            return SimpleNamespace(channel=SimpleNamespace(close=close))

        gateway = Gateway.__new__(Gateway)
        gateway._stream_sessions = {
            ("device", "one"): holder("one", RuntimeError("already gone")),
            ("device", "two"): holder("two"),
        }
        gateway._live_replays = {"one": object(), "two": object()}
        await gateway.close_stream_sessions()
        await gateway.close_stream_sessions()
        self.assertEqual(closed, ["one", "two"])
        self.assertEqual((gateway._stream_sessions, gateway._live_replays), ({}, {}))


if __name__ == "__main__":
    unittest.main()
