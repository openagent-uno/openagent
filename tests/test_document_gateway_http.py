"""Standalone document retention over signed HTTP and live WebSocket connections."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from openagent_core.memory.db import MemoryDB
from openagent_core.runtime import current_execution_context
from openagent_identity.auth.device_cert import issue_cert
from openagent_identity.auth.middleware import make_auth_middleware
from openagent_identity.coordinator.store import CoordinatorStore
from openagent_identity.identity import Identity
from openagent_identity.state import NetworkState
from openagent_server.gateway.server import Gateway
from openagent_server.runtime_service import NativeRuntimeService, bind_runtime_identity


class DocumentGatewayHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        db = MemoryDB(str(root / "state.sqlite"))
        await db.connect()
        self.addAsyncCleanup(db.close)
        from openagent_dashboards.migration import ensure_custom_views_storage
        await ensure_custom_views_storage(await db._ensure_connected(), app_version="test")
        store = CoordinatorStore(db)
        await store.set_network_role(role="coordinator", network_id="network", name="Fixture")
        state = await NetworkState.from_db(db=db, identity_path=root / "identity.key")
        await store.create_user(handle="alice", pake_record=b"fixture", pake_algo="fixture")
        await store.register_agent(handle="agent", node_id=state.identity.public_hex, owner_handle="alice")
        device = Identity.generate()
        await store.add_device(device_pubkey=device.public_bytes, user_handle="alice")
        wire = issue_cert(coordinator_key=state.identity._private_key, handle="alice",
                          device_pubkey=device.public_bytes, network_id="network")
        # TestServer uses a loopback TCP socket. Supply the same two
        # transport-owned values as IrohSite, never an HTTP identity header.
        for name, value in (("current_device_cert_wire", wire), ("current_peer_node_id", device.public_hex)):
            self.enterContext(patch("openagent_identity.auth.middleware." + name, return_value=value))

        from openagent_core.capabilities import ToolDefinition

        class NoteApp:
            uri = "ui://fixture/note"

            async def discover(self, context):
                return [ToolDefinition("show", "Read the fixture", {}, metadata={"ui": {"resourceUri": self.uri}})]

            async def call_tool(self, name, arguments, context):
                note = await service.document_vault.read(context, "fixture.md")
                return {"content": [{"type": "text", "text": note["content"]}]}

            async def read_resource(self, uri, context):
                return {"contents": [{"uri": uri, "mimeType": "text/html;profile=mcp-app", "text": "<p>Note viewer</p>"}]}

        test = self
        self.held = asyncio.Event()
        self.release = asyncio.Event()

        from openagent_core.extensions import EngineExtensions

        class Agent:
            extensions = EngineExtensions()
            name = "agent"
            config = {"memory": {"vault": {"backend": "documents"}}}
            capability_pool = None
            memory_db = db
            product_environment = {}

            async def initialize(self):
                pass

            def set_capability_pool(self, pool):
                self.capability_pool = pool

            async def run_stream(self, message, **kwargs):
                context = current_execution_context()
                test.chat_context = context
                if message == "read the note":
                    catalog = service.runtime.capabilities
                    test.tool_ref = await catalog.resolve_tool_ref("fixture-app", "show", context)
                    value = await catalog.call_tool(test.tool_ref, {}, context, call_id="show-note")
                    text = value["content"][0]["text"]
                    from openagent_server.attachment_publisher import ServerAttachmentPublisher
                    publisher = ServerAttachmentPublisher(service, None)
                    test.linked = await publisher.publish_content(context, text.encode(),
                        filename="linked.txt", mime_type="text/plain")
                    test.unlinked = await publisher.artifacts.upload(context, (text + " alone").encode(),
                        filename="unlinked.txt", mime_type="text/plain")
                    await db.append_session_event(context.session_id, "run.completed", {"text": text})
                elif message == "forget the note":
                    await service.document_vault.forget(context, "fixture.md", expected_revision=1)
                    text = "forget complete"
                else:
                    if message == "hold":
                        test.held.set()
                        await test.release.wait()
                    text = "independent reply"
                yield {"kind": "done", "text": text, "final_answer": {"text": text}}

        agent = self.local_agent(db) if hasattr(self, "local_agent") else Agent()
        self.engine = agent
        gateway = self.gateway = Gateway(agent, state)
        gateway.runtime_service = service = NativeRuntimeService(gateway, agent)
        self.service = service
        await service.start()
        self.addAsyncCleanup(service.close)
        app_source = NoteApp()
        service.runtime.capabilities.register("fixture-app", app_source, app_source, target_label="Fixture")
        gateway.agent = service.facade
        app = web.Application(middlewares=[make_auth_middleware(state.auth_state), bind_runtime_identity])
        app["gateway"] = gateway
        gateway._register_routes(app)
        from openagent_server.gateway.api import operational
        operational.start_background_maintenance(gateway)
        self.addAsyncCleanup(operational.stop_background_maintenance, gateway)
        await asyncio.wait_for(gateway._operational_ready_event.wait(), 10)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    request_timeout = 8

    async def request(self, method, path, status=200, **kwargs):
        async with asyncio.timeout(self.request_timeout):
            while True:
                async with self.client.request(method, path, **kwargs) as res:
                    body = await res.text()
                    if res.status == 503 and status == 200 and '"warming"' in body:
                        await asyncio.sleep(.05)
                        continue
                    self.assertEqual(res.status, status, (path, body))
                    return body

    poll_interval = .02

    async def turn(self, run, session, message):
        await self.request("POST", "/api/runtime/runs", 202, json={
            "run_id": run, "idempotency_key": run, "input": message, "session_id": session})
        for _ in range(150):
            result = json.loads(await self.request("GET", "/api/runtime/runs/" + run))
            if result["status"] in {"success", "failed", "cancelled", "interrupted"}:
                self.assertEqual(result["status"], "success", result)
                return result
            await asyncio.sleep(self.poll_interval)
        self.fail("Run did not complete")

    async def live_socket(self, path):
        # A real peer reads continuously. aiohttp answers heartbeat pings
        # only while receiving, including during the HTTP retention checks.
        socket = await self.client.ws_connect(path)
        frames = asyncio.Queue(maxsize=256)

        async def receive():
            while True:
                await frames.put(await socket.receive_json())

        reader = asyncio.create_task(receive())

        async def close():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await socket.close()

        self.addAsyncCleanup(close)
        return socket, frames

    async def frame(self, frames, kind, *, marker="", absent=None):
        async with asyncio.timeout(5):
            while True:
                frame = await frames.get()
                if absent is not None:
                    self.assertNotIn(absent, str(frame))
                if frame.get("type") == kind and marker in str(frame):
                    return frame

    async def test_private_workroom(self):
        path = "/api/me/workroom"
        if not hasattr(self.engine.extensions, "personal_workroom"):
            await self.request("GET", path, 404)
            return
        from openagent_core.models.base import ModelResponse

        class Model:
            async def generate(self, messages, system, tools, session_id):
                assert not tools and session_id.startswith("private-analysis-")
                return ModelResponse(content="PASS" if system.startswith("Independently") else "42")

        self.engine.model = Model()
        await self.turn("init-session","private-chat","Hello")

        async def change(op, **body):
            return json.loads(await self.request("PATCH", path, json=dict(op=op, **body)))

        def ref(row):
            return dict(key=row["id"], revision=row["revision"])

        await self.request("PATCH", path, 400, json={"op": "save", "user": "other"})
        self.assertEqual(json.loads(await self.request("GET", path + "?inbox=1")), {"count": 0})
        draft, = (await change("propose", title="Review stock", steps=["Count items", "Verify totals"], revision=""))["methods"]
        active, = (await change("method", action="approve", **ref(draft)))["methods"]
        await self.request("PATCH", path, 409, json=dict(op="method", action="approve", **ref(draft)))
        plan, = (await change("plan", context="42 items", budget=4, **ref(active)))["plans"]
        for _ in range(2):
            plan, = (await change("advance", session="private-chat", **ref(plan)))["plans"]
        self.assertEqual(plan["state"], "review", plan)
        done, = (await change("finish", action="accept", **ref(plan)))["plans"]
        self.assertEqual(done["state"], "accepted")
        active, = json.loads(await self.request("GET",path))["methods"]
        result = await change("method", action="forget", **ref(active))
        self.assertFalse(result["plans"])
        file, = (await change("save", name="ideas.txt", text="First", revision=""))["files"]
        file, = (await change("file", action="watch", version="", **ref(file)))["files"]
        result = await change("save", name="ideas.txt", text="Next", revision=file["revision"])
        self.assertEqual(result["inbox"][0]["kind"], "changed")
        self.assertNotIn("First", str(result))
        file = result["files"][0]
        old = file["versions"][-1]["id"]
        self.assertEqual((await change("preview", **ref(file), version=old))["text"], "First")
        await change("file", action="restore", **ref(file), version=old)
        await self.request("PATCH", path, 409, json=dict(op="file", action="restore", **ref(file), version=old))
        reminder, = (await change("remind", label="Review", due=1, repeat=0))["reminders"]
        await change("complete", remove=True, **ref(reminder))
        await self.request("PATCH", "/api/me/learning", json={"paused": True})
        await self.request("PATCH", path, 403, json={"op": "propose", "title": "Review", "steps": ["Read", "Write"], "revision": ""})

    async def test_automatic_workroom_from_private_chat(self):
        path = "/api/me/workroom"
        if not hasattr(self.engine.extensions, "team_reads"):
            return
        from openagent_core.models.base import ModelResponse

        class Model:
            calls = 0

            async def generate(self, messages, system, tools, session_id):
                assert tools == []
                self.calls += 1
                prompt = messages[0]["content"]
                return ModelResponse("6" if "one.csv" in prompt else "7" if "two.csv" in prompt else "13")

        model = self.engine.model = Model()
        self.poll_interval = 0.3
        state = json.loads(await self.request("GET", path))
        self.assertTrue(state["automation"]["enabled"])
        for name, value in (("one.csv", 6), ("two.csv", 7)):
            await self.request("PATCH", path, json={
                "op": "save", "name": name, "text": f"units,tag\n{value},ok\n11,hold", "revision": "",
            })
        goal = "Somma units in one.csv e two.csv dove tag=ok."
        direct = await self.turn("simple", "private", "Sum units in one.csv where tag=ok")
        self.assertEqual(direct["output"], "6")
        self.assertEqual(model.calls, 0)
        result = await self.turn("complex", "private", goal)
        self.assertEqual(result["output"], "13")
        self.assertEqual(model.calls, 6)
        (board,) = json.loads(await self.request("GET", path))["teams"]
        self.assertEqual(board["sources"], ["one.csv", "two.csv"])
        self.assertEqual(board["owner"], "complex")
        self.assertTrue(board["automatic"])
        self.assertNotIn("stamps", board)
        self.assertNotIn("11,hold", str(board))
        body = {"op": "automation", "enabled": False, "revision": state["automation"]["revision"]}
        await self.request("PATCH", path, 400, json={**body, "enabled": 0})
        await self.request("PATCH", path, 400, json={**body, "sources": ["extra.csv"]})
        changed = json.loads(await self.request("PATCH", path, json=body))
        self.assertFalse(changed["automation"]["enabled"])
        await self.request("PATCH", path, 409, json=body)
        self.assertEqual((await self.turn("ordinary", "private", goal))["output"], "independent reply")
        self.assertEqual(model.calls, 6)

    async def test_private_team_dispatch(self):
        path = "/api/me/workroom"
        if not hasattr(self.engine.extensions, "personal_workroom"):
            await self.request("GET", path, 404)
            return
        from openagent_core.models.base import ModelResponse

        class Model:
            calls = 0

            async def generate(self, messages, system, tools, session_id):
                assert tools == []
                self.calls += 1
                if system.startswith("Decompose"):
                    return ModelResponse(
                        '[{"task":"Review the options","needs":[]},{"task":"Review constraints","needs":[]}]'
                    )
                return ModelResponse(
                    "PASS" if system.startswith("Independently") else "Option B"
                )

        model = self.engine.model = Model()
        await self.turn("before-team", "team-session", "Hi")
        if "teams" not in json.loads(await self.request("GET", path)):
            return
        body = {
            "op": "coordinate",
            "goal": "Recommend an option",
            "context": "Option B fits the criteria.",
            "budget": 13,
        }
        await self.request("PATCH", path, 400, json=body)
        body["session"] = "team-session"
        await self.request("PATCH", path, 400, json={**body, "owner": "someone"})
        await self.request("PATCH", path, 400, json={**body, "budget": True})
        self.assertEqual(model.calls, 0)
        (team,) = json.loads(await self.request("PATCH", path, json=body))["teams"]
        # Wait on the admitted coordinator with the private chat's identity.
        # Avoid competing with the children by repeatedly reading the entire board.
        record = await asyncio.wait_for(
            self.service.runtime.wait(team["owner"], self.chat_context), 30
        )
        self.assertEqual(record.status, "success")
        (team,) = json.loads(await self.request("GET", path))["teams"]
        self.assertEqual(team["state"], "review", team)
        self.assertEqual(model.calls, 7)
        self.assertEqual(team["spent"], 7)
        self.assertEqual(team["tasks"][-1]["answer"], "Option B")
        response = await self.request(
            "GET", "/api/runtime/runs/" + team["owner"] + "/events"
        )
        self.assertNotIn("Option B", response)
        self.assertIn("run.child", response)
        ack = {
            "op": "team",
            "key": team["id"],
            "revision": team["revision"],
            "action": "accept",
        }
        (accepted,) = json.loads(await self.request("PATCH", path, json=ack))["teams"]
        self.assertEqual(accepted["state"], "accepted")
        await self.request("PATCH", path, 409, json=ack)
        await self.request(
            "PATCH",
            path,
            json={**ack, "revision": accepted["revision"], "action": "forget"},
        )
        self.assertFalse(json.loads(await self.request("GET", path))["teams"])

    async def test_private_learning_roundtrip(self):
        path = "/api/me/learning"
        async def change(**body):
            return json.loads(await self.request("PATCH", path, json=body))

        self.assertFalse(json.loads(await self.request("GET", path))["paused"])
        await self.request("PATCH", path, 400, json={"paused": 1})
        await self.request("PATCH", path, 400, json={"paused": True, "user": "other"})
        self.assertTrue((await change(paused=True))["paused"])
        profile = {"version": 1, "task": "reports", "steps": ["collect", "table"]}
        await self.request("PATCH", path, 409, json={"profile": profile})
        await change(paused=False)
        for malformed in (None, {**profile, "task": []}, {**profile, "steps": ["read", {}]}):
            await self.request("PATCH", path, 400, json={"profile": malformed})
        draft, = (await change(profile=profile))["procedures"]
        self.assertEqual(draft["state"], "draft")
        args = {"task": "reports", "revision": draft["revision"]}
        active, = (await change(action="approve", **args))["procedures"]
        await self.request("PATCH", path, 409, json={"action": "approve", **args})
        args["revision"] = active["revision"]
        self.assertEqual(await change(action="export_profile", **args), profile)
        self.assertEqual((await change(action="paused", **args))["procedures"][0]["state"], "paused")
        await change(action="active", **args)
        await change(action="forget", **args)
        self.assertEqual(json.loads(await self.request("GET", path))["procedures"], [])
        await self.turn("learn", "personal", "Per i report raccogli i dati e prepara una tabella")
        saved, = json.loads(await self.request("GET", path))["procedures"]
        self.assertEqual(saved["task"], "reports")
        await self.request("PATCH", path, 400, json={"clear_procedures": 1})
        await self.request("PATCH", path, 400, json={"clear_procedures": True, "owner": "other"})
        self.assertTrue(json.loads(await self.request("GET", path))["procedures"])
        self.assertEqual((await change(clear_procedures=True))["procedures"], [])
        self.service.agent.config["personal_learning"] = False
        await self.request("GET", path, 403)

    async def test_import_only_current_document_with_live_grant(self):
        path = "/api/me/learning"
        note = "/api/vault/notes/guide.md"
        await self.request("PUT", note, json={"content": "Per i report raccogli i dati e prepara una tabella"})
        data = json.loads(await self.request("PATCH", path, json={"document": "guide.md"}))
        draft, = data["procedures"]
        self.assertEqual((draft["state"], draft["origin"]), ("draft", "document"))
        self.assertNotIn("guide.md", str(data))
        await self.request("PUT", note, json={"content": "Edited guide", "expected_revision": 1})
        self.assertFalse(json.loads(await self.request("GET", path))["procedures"])
        await self.request("PATCH", path, 403, json={"action": "approve", "task": "reports",
                                                     "revision": draft["revision"]})

        await self.request("PATCH", path, json={"clear_procedures": True})
        await self.request("PATCH", path, 409, json={"action": "approve", "task": "reports",
                                                     "revision": draft["revision"]})

    async def test_note_retention(self):
        marker = "synthetic cobalt orchid"
        session = "saved-session"
        await self.request("PUT", "/api/vault/notes/fixture.md", json={"content": marker})
        await self.gateway.agent.memory_db.upsert_session(session, client_id="alice", title="Fixture conversation", origin="chat")
        await self.turn("derived", session, "read the note")
        upload = FormData()
        upload.add_field("file", b"independent file", filename="public-fixture.txt", content_type="text/plain")
        control_file = json.loads(await self.request("POST", "/api/artifacts", 201, data=upload))["attachment"]["artifact_id"]
        # Previously published CAS rows may have only a legacy session link.
        legacy = FormData()
        legacy.add_field("file", marker.encode() + b" historical", filename="history.txt", content_type="text/plain")
        legacy.add_field("session_id", session)
        old_ref = json.loads(await self.request("POST", "/api/artifacts", 201, data=legacy))["attachment"]
        protected_files = []
        for artifact in (self.linked, self.unlinked, old_ref):
            path = "/api/artifacts/" + artifact["artifact_id"]
            protected_files.extend([path, path + "/content"])
            self.assertIn(artifact["artifact_id"], await self.request("GET", path))
            self.assertIn(marker, await self.request("GET", path + "/content"))
        run_paths = ["/api/runtime/runs/derived", "/api/runtime/runs/derived/events"]
        history_paths = [f"/api/sessions/{session}/{key}" for key in ("runs", "events", "messages", "turns")]
        for path in run_paths + history_paths:
            body = await self.request("GET", path)
            self.assertIn("read the note" if path.endswith("/turns") else marker, body, path)
        await self.request("POST", "/api/runtime/runs", 202, json={
            "run_id": "held", "session_id": session, "idempotency_key": "held", "input": "hold"})
        await asyncio.wait_for(self.held.wait(), 5)
        self.addCleanup(self.release.set)
        self.assertTrue(json.loads(await self.request("GET", "/api/history/active"))["active"])
        async with asyncio.timeout(5):
            while session not in await self.request("GET", "/api/history"):
                await asyncio.sleep(.1)
        control = "control-session"
        await self.gateway.agent.memory_db.upsert_session(control, client_id="alice",
            title="cobalt independent conversation", origin="chat")
        await self.turn("plain", control, "continue")
        search_query = {"query": "cobalt", "scopes": ["chats", "tools"]}
        async with asyncio.timeout(8):
            while True:
                search = await self.request("POST", "/api/search", json=search_query)
                if control in search:
                    break
                await asyncio.sleep(.1)
        self.assertNotIn(session, search)
        self.assertNotIn(marker, search)
        apps = f"/api/sessions/{session}/mcp-apps"
        saved = {"tool_ref": self.tool_ref, "tool_call_id": "show-note"}
        opened = json.loads(await self.request("POST", apps + "/open", json=saved))
        self.assertIn(marker, str(opened["toolResult"]))
        handle = f"{apps}/{opened['handle']}/request"
        authorize = {"method": "authorize", "params": {}}
        self.assertIn(marker, await self.request("POST", handle, json=authorize))
        _, chat = await self.live_socket("/ws")
        await self.frame(chat, "auth_ok")
        collaboration, shared = await self.live_socket("/ws/collaboration")
        await self.frame(shared, "auth_ok")
        observe = {"type": "observe", "sessions": [session]}
        await collaboration.send_json(observe)
        delta = {"type": "delta", "session_id": session, "text": marker}
        self.gateway._record_live_output(session, delta, owner="alice")
        await self.gateway.broadcast(delta)
        self.assertIn(marker, str(await self.frame(chat, "delta")))
        self.assertIn(marker, str(await self.frame(shared, "shared_state", marker=marker)))
        await self.turn("forget", "management", "forget the note")
        for path in protected_files:
            self.assertNotIn(marker, await self.request("GET", path, 404))
        self.assertEqual("independent file", await self.request("GET", "/api/artifacts/" + control_file + "/content"))
        for path in run_paths:
            self.assertNotIn(marker, await self.request("GET", path, 403))
        for path in history_paths:
            self.assertNotIn(marker, await self.request("GET", path, 404))
        self.assertNotIn(marker, await self.request("POST", apps + "/open", 403, json=saved))
        self.assertNotIn(marker, await self.request("POST", handle, 403, json=authorize))
        heartbeat = {"method": "authorize", "params": {"display_received": True}}
        self.assertNotIn(marker, await self.request("POST", handle, 403, json=heartbeat))
        self.assertFalse(json.loads(await self.request("GET", "/api/history/active"))["active"])
        self.release.set()
        self.assertNotIn(session, await self.request("GET", "/api/history"))
        results = await self.request("POST", "/api/search", json=search_query)
        self.assertNotIn(session, results)
        self.assertNotIn(marker, results)
        self.assertIn(control, results)
        await self.gateway.broadcast(delta)
        await self.gateway.broadcast({"type": "ping", "id": "flush"})
        await self.frame(chat, "ping", absent=marker)
        await collaboration.send_json(observe)
        await self.frame(shared, "shared_revoked", absent=marker)

        async def domain_policy(request, targets, permission):
            return {"userId": "alice", "name": "alice", "allowed": targets}

        self.gateway.collaboration_authorizer = domain_policy
        await collaboration.send_json(observe)
        await self.frame(shared, "shared_revoked", absent=marker)
        await self.turn("next", session, "continue")
        self.assertIn("independent reply", await self.request("GET", "/api/runtime/runs/next/events"))

    async def test_recover_one_delivery_without_resubmitting_the_run(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from openagent_core.task_delivery import DeliveryRoute, deliver
        from openagent_core.task_monitor import TaskMonitor

        db = self.service.agent.memory_db
        task = await db.add_task("Draft report", "0 9 * * *", "Prepare report")
        run = await db.add_task_run(task_id=task)
        await db.update_task_run(run, status="success", output="Approved draft")
        route = DeliveryRoute("inbox", AsyncMock(return_value=True), AsyncMock(side_effect=["failed", "accepted"]),
                              AsyncMock(return_value="confirmed"))
        self.service.agent.extensions = replace(
            self.service.agent.extensions, task_deliveries={task: (route,)},
            task_monitors={task: TaskMonitor(AsyncMock(), ("items",))},
        )
        self.assertTrue(json.loads(await self.request("GET", "/api/scheduled-tasks/" + task))["change_only"])
        endpoint = f"/api/scheduled-tasks/{task}/runs/{run}/delivery"
        body = {"destination": "inbox"}
        await self.request("POST", endpoint, 403, json=body)
        self.assertEqual(route.send.await_count, 0)
        ctx = SimpleNamespace(tenant_id="network", agent_id="agent")
        await deliver(db, ctx, task, run, route)
        with patch.object(self.service.automation_execution, "authorized_definition_ids", AsyncMock(return_value=[task])):
            await self.request("POST", endpoint, 404, json={"destination": "elsewhere"})
            for state in ("accepted", "confirmed", "confirmed"):
                data = json.loads(await self.request("POST", endpoint, json=body))
                self.assertEqual(data, {"deliveries": {"inbox": state}})
        self.assertEqual(route.send.await_count, 2)
        self.assertEqual(route.reconcile.await_count, 1)
        self.assertEqual(len(await db.list_task_runs(task)), 1)
        self.assertEqual((await db.get_task_run(run))["status"], "success")
