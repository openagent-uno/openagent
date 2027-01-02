import asyncio
from dataclasses import replace
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from openagent_core.contracts import IdempotencyConflict, PrincipalRef, ResourceRef
from openagent_core.core.on_behalf_context import (
    install_on_behalf_identity,
    reset_on_behalf_identity,
)
from openagent_server.runtime_service import NativeRuntimeService
from test_runtime_access import Request


class FakeAgent:
    name = "test-agent"
    config = {}
    capability_pool = None

    def __init__(self, path):
        async def list_mcps():
            return []

        self.memory_db = SimpleNamespace(db_path=str(path), list_mcps=list_mcps)
        self.config = {"_local_e2e": True}
        self.calls = []
        self.running = asyncio.Event()
        self.release = asyncio.Event()

    async def initialize(self):
        pass

    def set_capability_pool(self, pool):
        self.capability_pool = pool

    async def run_stream(self, message, **kwargs):
        self.calls.append((message, kwargs))
        await kwargs["on_status"]("Working")
        yield {"kind": "delta", "text": "answer: "}
        if message == "wait":
            self.running.set()
            await self.release.wait()
        yield {
            "kind": "done",
            "text": "answer: " + message,
            "attachments": [{"id": "artifact"}],
        }


class RuntimeServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.agent = FakeAgent(Path(self.directory.name) / "state.sqlite3")
        from openagent_storage_sqlite import SqliteRuntimeStore

        seed = SqliteRuntimeStore(self.agent.memory_db.db_path)
        await seed.start()
        await seed.close()

        async def authorized(request, certificate):
            return True

        self.gateway = SimpleNamespace(
            agent=self.agent, _request_device_still_authorized=authorized
        )
        self.service = NativeRuntimeService(self.gateway, self.agent)
        self.closed = False
        await self.service.start()
        self.identity = await self.service.authorizer.bind_request(
            Request(self.gateway, "alice")
        )
        self.token = install_on_behalf_identity(self.identity)

    async def asyncTearDown(self):
        reset_on_behalf_identity(self.token)
        if not self.closed:
            await self.service.close()
        self.directory.cleanup()

    async def policy_read(self):
        return [tuple(row) for row in await self.service.authorizer._policy_reader.rows("SELECT 1")]

    async def test_closing_ends_the_policy_connection_as_its_last_step(self):
        """Every part of the service can still be authorized while it closes."""
        self.assertEqual(await self.policy_read(), [(1,)])
        thread = self.service.authorizer._policy_reader._worker._thread
        order = []

        def watched(name, close):
            async def closing():
                self.assertEqual(await self.policy_read(), [(1,)])
                order.append(name)
                await close()
                self.assertEqual(await self.policy_read(), [(1,)])
            return closing

        names = [name for name in ("project_tasks", "official_connectors", "runtime", "code_executor")
                 if getattr(self.service, name) is not None]
        self.assertIn("official_connectors", names)
        self.assertIn("runtime", names)
        for name in names:
            part = getattr(self.service, name)
            part.close = watched(name, part.close)
        await self.service.close()
        self.closed = True
        self.assertEqual(order, names)
        await asyncio.to_thread(thread.join, 20)
        self.assertFalse(thread.is_alive())
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await self.policy_read()

    async def test_a_part_that_fails_to_close_does_not_keep_the_policy_connection_open(self):
        self.assertEqual(await self.policy_read(), [(1,)])
        thread = self.service.authorizer._policy_reader._worker._thread
        close = self.service.runtime.close

        async def failing():
            await close()
            raise RuntimeError("the runtime did not close")

        self.service.runtime.close = failing
        with self.assertRaisesRegex(RuntimeError, "the runtime did not close"):
            await self.service.close()
        self.closed = True
        await asyncio.to_thread(thread.join, 20)
        self.assertFalse(thread.is_alive())
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await self.policy_read()

    async def test_redelivered_whatsapp_text_reuses_the_durable_turn(self):
        from dataclasses import replace
        from openagent_channel_bridges.contracts import BridgeContext
        from openagent_server.bridges.gateway_transport import GatewayBridgeTransport

        incoming = BridgeContext("inbox", "whatsapp", "business", "customer",
                                 "conversation", "notification", conversation_kind="direct")

        async def deliver(context, text):
            # Each delivery reconnects and creates a new bridge collector.
            transport = GatewayBridgeTransport()
            transport.name = "whatsapp"
            session = await transport.resolve_session(context)
            request_ids = []

            async def wire(frame):
                if frame["type"] == "text_final":
                    request_ids.append(frame["request_id"])
                    await self.service.facade.run(frame["text"], session_id=frame["session_id"],
                                                  run_id=frame["request_id"])
                    transport._stream_pending[session].done.set()

            transport._send_gateway_json = wire
            await transport._legacy_send_message(text, session, routing_context=context)
            return request_ids[0]

        first = await deliver(incoming, "same words")
        self.assertEqual(await deliver(incoming, "same words"), first)
        with self.assertRaises(IdempotencyConflict):
            await deliver(incoming, "changed")
        second = await deliver(replace(incoming, event_id="second"), "same words")
        self.assertNotEqual(second, first)
        self.assertEqual([text for text, _ in self.agent.calls], ["same words", "same words"])

    async def test_lost_response_replays_same_run_without_reexecuting(self):
        status = []

        async def progress(value):
            status.append(value)

        args = dict(
            session_id="session",
            run_id="same-request",
            attachments=[{"id": "input-artifact"}],
        )
        first = [
            e
            async for e in self.service.facade.run_stream(
                "hello", on_status=progress, **args
            )
        ]
        second = [e async for e in self.service.facade.run_stream("hello", **args)]
        self.assertEqual(first, second)
        self.assertEqual(len(self.agent.calls), 1)
        self.assertEqual(
            self.agent.calls[0][1]["attachments"], [{"id": "input-artifact"}]
        )
        self.assertEqual(first[-1]["attachments"], [{"id": "artifact"}])
        self.assertEqual(status, ["Working"])
        context = await self.service.authorizer.context_for_identity(
            self.identity, "session"
        )
        self.assertEqual(
            (await self.service.runtime.get_run("same-request", context)).status,
            "success",
        )
        with self.assertRaises(IdempotencyConflict):
            await self.service.facade.run("different input", **args)

    async def test_cancel_stops_exact_run_and_another_session_completes(self):
        waiting = asyncio.create_task(
            self.service.facade.run("wait", session_id="one", run_id="waiting")
        )
        await asyncio.wait_for(self.agent.running.wait(), 3)
        answer = await asyncio.wait_for(
            self.service.facade.run("hello", session_id="two", run_id="other"), 3
        )
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertEqual(answer, "answer: hello")
        context = await self.service.authorizer.context_for_identity(
            self.identity, "one"
        )
        self.assertEqual(
            (await self.service.runtime.get_run("waiting", context)).status, "cancelled"
        )
        other = await self.service.authorizer.context_for_identity(self.identity, "two")
        self.assertEqual(
            (await self.service.runtime.get_run("other", other)).status, "success"
        )

    async def test_no_certificate_context_cannot_start_an_agent(self):
        token = install_on_behalf_identity(None)
        try:
            with self.assertRaises(PermissionError):
                await self.service.facade.run(
                    "hello", session_id="session", run_id="blocked"
                )
        finally:
            reset_on_behalf_identity(token)
        self.assertEqual(self.agent.calls, [])

    async def test_workspace_tool_authorization_uses_uniform_runtime_catalog(self):
        context = await self.service.authorizer.context_for_identity(
            self.identity, "workspace-tools"
        )
        # Sessions is a native module capability, not an MCP pool entry. Its
        # trusted catalog registration is sufficient before product policy.
        self.assertTrue(
            self.service.runtime.capabilities.has_source("sessions", context)
        )
        self.assertTrue(
            await self.service._authorize_source(
                context,
                "tool.discover",
                ResourceRef("capability", context.tenant_id, "sessions"),
                audience=context.audience,
            )
        )
        visible_sources = {
            tool.source_id
            for tool in await self.service.runtime.capabilities.discover(context)
        }
        self.assertIn("sessions", visible_sources)
        self.assertFalse(
            await self.service._authorize_source(
                context,
                "tool.discover",
                ResourceRef("capability", context.tenant_id, "not-registered"),
                audience=context.audience,
            )
        )

    async def test_source_status_requires_exact_resource_and_audience(self):
        session = "source-readiness"
        await self.service.facade.run("hello", session_id=session)
        authorizer = self.service.authorizer
        context = await authorizer.context_for_identity(self.identity, session)
        action = "tool.discover_source_status"
        source = ResourceRef("capability", context.tenant_id, "sessions")

        self.assertTrue(await authorizer.authorize(context, action, source, audience=context.audience))
        self.assertFalse(await authorizer.authorize(context, action, source))
        peer = PrincipalRef("openagent", context.tenant_id, "bob", "user")
        stale = replace(context, audience=(*context.audience, peer))
        self.assertFalse(await authorizer.authorize(stale, action, source, audience=stale.audience))
        for resource in (
            ResourceRef("tool", context.tenant_id, "sessions/fake_tool"),
            ResourceRef("capability", context.tenant_id, "undiscoverable-source"),
            ResourceRef("capability", "other-tenant", "sessions"),
        ):
            self.assertFalse(await authorizer.authorize(context, action, resource, audience=context.audience))

    async def test_admission_persists_before_observation_and_retry_keeps_target(self):
        first = await self.service.admit_message(
            identity=self.identity, message="wait", session_id="shared", run_id="old"
        )
        await asyncio.wait_for(self.agent.running.wait(), 3)
        second = await self.service.admit_message(
            identity=self.identity,
            message="hello",
            session_id="shared",
            run_id="new",
            steer_run_id="old",
        )
        retry = await self.service.admit_message(
            identity=self.identity,
            message="hello",
            session_id="shared",
            run_id="new",
            steer_run_id="unrelated",
        )
        self.assertEqual(second.request, retry.request)
        self.assertEqual(retry.request.steer_run_id, "old")
        self.assertEqual(
            (await self.service.runtime.wait("new", second.context)).status, "success"
        )
        self.assertEqual(
            (await self.service.runtime.get_run("old", first.context)).status,
            "cancelled",
        )
        observed = [event async for event in self.service.observe_run(second)]
        self.assertIn("Unfinished request\nwait", observed[-1]["text"])
        self.assertTrue(observed[-1]["text"].endswith("Latest instruction\nhello"))
        self.assertEqual(second.request.input, "hello")
        self.assertEqual(len(self.agent.calls), 2)

    async def test_detaching_observer_does_not_cancel_preadmitted_execution(self):
        prepared = await self.service.admit_message(
            identity=self.identity,
            message="wait",
            session_id="shared",
            run_id="detached",
        )
        prepared.cancel_on_detach = False
        await asyncio.wait_for(self.agent.running.wait(), 3)

        async def observe():
            return [e async for e in self.service.observe_run(prepared)]

        observer = asyncio.create_task(observe())
        await asyncio.sleep(0.05)
        observer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await observer
        self.assertFalse(
            (await self.service.runtime.get_run("detached", prepared.context)).terminal
        )
        self.agent.release.set()
        self.assertEqual(
            (await self.service.runtime.wait("detached", prepared.context)).status,
            "success",
        )

    async def test_retry_without_observer_cache_uses_original_durable_request(self):
        original = await self.service.admit_message(
            identity=self.identity,
            message="hello",
            session_id="durable",
            run_id="durable-request",
        )
        await self.service.runtime.wait("durable-request", original.context)
        self.service.prepared_runs.clear()
        retry = await self.service.admit_message(
            identity=self.identity,
            message="hello",
            session_id="durable",
            run_id="durable-request",
            steer_run_id="never-accepted",
        )
        self.assertIsNone(retry.request.steer_run_id)
        self.assertEqual(
            [e async for e in self.service.observe_run(retry)][-1]["text"],
            "answer: hello",
        )
        self.assertEqual(len(self.agent.calls), 1)
        with self.assertRaises(IdempotencyConflict):
            await self.service.admit_message(
                identity=self.identity,
                message="changed",
                session_id="durable",
                run_id="durable-request",
            )


@unittest.skipIf(os.name == "nt", "the gateway module does not load here")
class GatewayStopTests(unittest.IsolatedAsyncioTestCase):
    """A real gateway over a real runtime service and the database owner's own connection."""

    async def asyncSetUp(self):
        from openagent_core.memory.db import MemoryDB
        from openagent_server.gateway.server import Gateway

        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "state.sqlite3"
        self.agent = FakeAgent(self.path)
        self.agent.product_environment = {}
        self.agent.memory_db = self.database = MemoryDB(str(self.path))
        await self.database.connect()
        state = SimpleNamespace(identity=SimpleNamespace(public_hex="fixture"), network_name="network",
                                role="coordinator")
        self.gateway = Gateway(self.agent, state)

        async def authorized(request, certificate):
            return True

        self.gateway._request_device_still_authorized = authorized
        self.gateway.runtime_service = self.service = NativeRuntimeService(self.gateway, self.agent)
        await self.service.start()
        self.reader = self.service.authorizer._policy_reader
        await self.reader.rows("SELECT 1")
        self.thread = self.reader._worker._thread

    async def asyncTearDown(self):
        if self.gateway.runtime_service is not None:
            await self.gateway.stop()
        if self.database is not None:
            await self.database.close()
        self.directory.cleanup()

    async def policy_connection_is_closed(self):
        await asyncio.to_thread(self.thread.join, 20)
        self.assertFalse(self.thread.is_alive())
        self.assertIsNone(self.reader._worker.connection._connection)
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await self.reader.rows("SELECT 1")

    async def test_after_the_gateway_stops_the_database_owner_is_the_last_connection_and_folds_the_log(self):
        log = Path(str(self.path) + "-wal")
        self.assertTrue(log.exists())
        await self.gateway.stop()
        self.assertIsNone(self.gateway.runtime_service)
        await self.policy_connection_is_closed()
        database, self.database = self.database, None
        await database.close()
        # A connection still open here, even a read-only one, would have kept the log on disk.
        self.assertFalse(log.exists())

    async def test_the_parts_of_the_gateway_can_still_be_authorized_while_they_stop(self):
        """The policy connection closes after them: a part that stops may still ask who is allowed."""
        answered = []

        def asking_first(part, name):
            stop = getattr(part, name)

            async def stopping(*args, **kwargs):
                answered.append((name, [row["one"] for row in await self.reader.rows("SELECT 1 AS one")]))
                return await stop(*args, **kwargs)

            return mock.patch.object(part, name, stopping)

        with asking_first(self.gateway.sessions, "shutdown"), asking_first(self.gateway.capabilities, "close_all"):
            await self.gateway.stop()
        self.assertEqual(answered, [("shutdown", [1]), ("close_all", [1])])
        await self.policy_connection_is_closed()

    async def test_a_gateway_stop_that_runs_out_of_time_still_closes_the_policy_connection(self):
        async def never():
            await asyncio.Event().wait()

        with mock.patch.object(self.gateway.sessions, "shutdown", never):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.gateway.stop(), 0.3)
        # The stop never reached the runtime service, which is still there.
        self.assertIs(self.gateway.runtime_service, self.service)
        await self.policy_connection_is_closed()

    async def test_a_gateway_stop_that_fails_still_closes_the_policy_connection(self):
        async def failing():
            raise RuntimeError("the sessions did not shut down")

        with mock.patch.object(self.gateway.sessions, "shutdown", failing):
            with self.assertRaisesRegex(RuntimeError, "the sessions did not shut down"):
                await self.gateway.stop()
        self.assertIs(self.gateway.runtime_service, self.service)
        await self.policy_connection_is_closed()


class RunPollTests(unittest.IsolatedAsyncioTestCase):
    async def test_wakeup_reads_final_page_before_publishing(self):
        page = SimpleNamespace(events=(), cursor=0, has_more=False)
        final = SimpleNamespace(terminal=True, status="success", output="done")
        runtime = SimpleNamespace(events_page=mock.AsyncMock(return_value=page),
                                  poll_run=mock.AsyncMock(side_effect=[None, final, final]))
        service = SimpleNamespace(runtime=runtime)
        prepared = SimpleNamespace(request=SimpleNamespace(run_id="r"), context=object())
        frames = [f async for f in NativeRuntimeService.observe_run(service, prepared)]
        self.assertEqual(frames, [{"kind": "done", "text": "done", "run_id": "r"}])
        self.assertEqual(runtime.events_page.await_count, 3)
        self.assertTrue(all(c.args[:2] == ("r", prepared.context) for c in runtime.poll_run.await_args_list))
