"""Agent members manage shared definitions while private authority stays scoped."""

import json
from dataclasses import replace
from types import SimpleNamespace

from aiohttp import web
import pytest

from openagent_core.memory.db import MemoryDB
from openagent_identity.coordinator.store import CoordinatorStore
from openagent_server.automation_authority import NativeAutomationAuthority
from openagent_server.automation_management import NativeAutomationManagement, park_retired_observability_tasks
from openagent_server.gateway.api import agent_identity, events, mcps, providers, scheduled_tasks, workflow_tasks
from openagent_server.catalog_service import NativeCatalogService
from openagent_server.management_access import ManagementAccess
from openagent_server.official_connectors import OfficialConnectors
from openagent_server.runtime_access import NativeRuntimeAuthorizer
from openagent_server.runtime_directory import NativeRuntimeDirectory
from openagent_server.runtime_service import NativeRuntimeService, bind_runtime_identity
from openagent_storage_sqlite import SqliteRuntimeStore


class Request(dict):
    def __init__(self, gateway, handle, path, method="GET", *, kind="device_cert", query=None,
                 body=None, match_info=None):
        cert = SimpleNamespace(network_id="network", handle=handle,
                               device_pubkey_hex=f"device-{handle}", capabilities=())
        super().__init__(device_cert=cert, user_handle=handle, network_id="network",
                         auth_kind=kind, device_auth_epoch=1)
        self.app = {"gateway": gateway}
        self.method, self.path, self.query = method, path, query or {}
        self.match_info = match_info or {}
        self.body = body
        self.can_read_body = body is not None

    async def json(self):
        return self.body


@pytest.fixture
async def gateway(tmp_path):
    db = MemoryDB(str(tmp_path / "agent.sqlite"))
    await db.connect()
    storage = SqliteRuntimeStore(db.db_path)
    await storage.start()
    directory = CoordinatorStore(db)
    await directory.set_network_role(role="coordinator", network_id="network", coordinator_node_id="node")
    for handle in ("alice", "bob", "former"):
        await directory.create_user(handle=handle, pake_record=b"fixture", pake_algo="fixture")
    await directory.register_agent(handle="agent", node_id="node", owner_handle="alice")
    await directory.set_user_status("former", "suspended")

    async def still_authorized(_request, cert):
        return cert.handle != "revoked"

    async def load_model_catalog():
        pass

    async def broadcast_resource(*_args):
        pass

    agent = SimpleNamespace(name="Test agent", config={}, memory_db=db, _db=db,
                            load_model_catalog=load_model_catalog)
    config_path = tmp_path / "openagent.yaml"
    config_path.write_text('name: Test agent\nsystem_prompt: Private persona\n')
    gw = SimpleNamespace(agent=agent, config_path=config_path, _request_device_still_authorized=still_authorized,
                         _network_state=SimpleNamespace(identity=SimpleNamespace(public_hex="node")))
    runtime = object.__new__(NativeRuntimeService)
    async def discover(_context):
        return ()

    runtime.runtime = SimpleNamespace(capabilities=SimpleNamespace(discover=discover))
    gw._scheduler = SimpleNamespace(db=db)
    gw.broadcast_resource = broadcast_resource
    runtime.agent, runtime.gateway = agent, gw
    runtime.dashboards = None
    runtime.directory = NativeRuntimeDirectory(gw, agent)
    runtime.authorizer = NativeRuntimeAuthorizer(gw, db.db_path, source_authorizer=runtime._authorize_source)
    runtime.management_access = ManagementAccess(runtime)
    runtime.catalog_management = NativeCatalogService(agent, runtime.authorizer)
    runtime.official_connectors = OfficialConnectors(runtime)
    await runtime.management_access.start()
    runtime.automations = NativeAutomationAuthority(runtime)
    await runtime.automations.start()
    runtime.automation_management = NativeAutomationManagement(runtime)
    gw.runtime_service = runtime
    try:
        yield gw
    finally:
        await storage.close()
        await db._conn.close()


@pytest.mark.parametrize("path,key,reader,handler", [
    ("/api/scheduled-tasks", "tasks", "get_tasks", scheduled_tasks.handle_list),
    ("/api/workflows", "workflows", "list_workflows", workflow_tasks.handle_list),
    ("/api/events", "events", "list_events", events.handle_list),
])
async def test_members_read_shared_automation_definitions(gateway, path, key, reader, handler):
    async def rows(**_kwargs):
        return [{"id": "definition", "name": "Daily report", "enabled": 1,
                 "prompt": "Shared report", "secret_enc": "Private webhook material",
                 "graph": {"nodes": [], "edges": []}}]

    setattr(gateway.agent.memory_db, reader, rows)
    response = await bind_runtime_identity(Request(gateway, "bob", path), handler)
    member = json.loads(response.body)
    owner = json.loads((await bind_runtime_identity(Request(gateway, "alice", path), handler)).body)
    assert member == owner
    assert member[key][0]["id"] == "definition"
    if key == "events":
        assert "secret_enc" not in member[key][0]
    for request in (Request(gateway, "former", path), Request(gateway, "revoked", path),
                    Request(gateway, "bob", path, kind="agent"), Request(gateway, "bob", path, kind="token")):
        with pytest.raises(web.HTTPForbidden):
            await bind_runtime_identity(request, handler)


async def test_member_can_edit_an_existing_schedule(gateway):
    db = gateway.agent.memory_db
    identifier = await db.add_task(name="Original", prompt="Shared task", cron_expression="0 9 * * *")
    await db.update_task(identifier, enabled=False)
    path = f"/api/scheduled-tasks/{identifier}"
    request = Request(gateway, "bob", path, "PATCH", body={"name": "Edited by a peer"},
                      match_info={"id": identifier})
    result = await bind_runtime_identity(request, scheduled_tasks.handle_update)
    assert result.status == 200
    assert (await db.get_task(identifier))["name"] == "Edited by a peer"
    assert not (await db.get_task(identifier))["enabled"]


async def test_manual_request_stays_bound_to_the_requesting_members_approval(gateway):
    service = gateway.runtime_service
    db = gateway.agent.memory_db
    identifier = await db.add_task(name="Shared", prompt="Fixture task", cron_expression="0 9 * * *")
    definition = await service.automations.definition("task", identifier)
    owner = await service.context(Request(gateway, "alice", "/api/scheduled-tasks"), "settings")
    member = await service.context(Request(gateway, "bob", "/api/scheduled-tasks"), "settings")
    await service.automations.capture("task", definition, owner)
    with pytest.raises(PermissionError):
        await service.automations.bind_manual_run("task", definition, "run-one", member, shared=True)
    await service.automations.capture("task", definition, member, shared=True)
    with pytest.raises(PermissionError):
        await service.automations.bind_manual_run("task", definition, "owner-run", owner)
    await service.automations.bind_manual_run("task", definition, "run-one", member, shared=True)
    accepted = await service.automations.resolve("task", definition, "request-one", "session")
    assert accepted.initiator.subject_id == "bob"
    await service.automations.authorize_run_projection("task", "run-one", accepted)
    await service.automations.capture("task", definition, owner)
    changed = await service.automations.resolve("task", definition, "request-one", "session")
    with pytest.raises(PermissionError):
        await service.automations.authorize_run_projection("task", "run-one", changed)


async def test_member_can_stop_only_their_own_scheduled_run(gateway):
    db = gateway.agent.memory_db
    service = gateway.runtime_service
    service.automation_runtime = SimpleNamespace(cancel_runs=db.flag_automation_runs_cancelling)
    identifier = await db.add_task(name="Shared", prompt="Fixture task", cron_expression="0 9 * * *")
    definition = await service.automations.definition("task", identifier)
    for handle in ("alice", "bob"):
        context = await service.context(Request(gateway, handle, "/api/scheduled-tasks"), "settings")
        shared = handle == "bob"
        await service.automations.capture("task", definition, context, shared=shared)
        run_id = f"{handle}-firing"
        await service.automations.bind_manual_run("task", definition, run_id, context, shared=shared)
        await db.add_task_run(task_id=identifier, run_id=run_id)
    request = Request(gateway, "bob", f"/api/scheduled-tasks/{identifier}/stop", "POST",
                      body={"wait": False}, match_info={"id": identifier})
    result = await bind_runtime_identity(request, scheduled_tasks.handle_stop)
    assert json.loads(result.body)["stopped"] == ["bob-firing"]
    assert (await db.get_task_run("alice-firing"))["status"] == "running"
    assert (await db.get_task_run("bob-firing"))["status"] == "cancelling"


async def test_members_manage_models_and_basic_provider_settings_without_connection_secrets(gateway):
    db = gateway.agent.memory_db
    identifier = await db.upsert_provider(name="connection", framework="api-based",
        api_key="private-credential", base_url="https://private-endpoint.invalid",
        metadata={"accounts": [{"name": "Private account", "api_key": "pool-secret"}]})
    provider_path = f"/api/providers/{identifier}"
    response = await bind_runtime_identity(Request(gateway, "bob", "/api/providers"), providers.handle_list)
    result = json.loads(response.body)
    provider = result["providers"][0]
    assert not result["can_manage_connections"]
    assert provider["id"] == identifier
    assert provider["base_url"] is None and provider["metadata"] == {}
    assert provider["api_key_display"] == "—"
    rename = Request(gateway, "bob", provider_path, "PUT", body={"label": "Team connection"},
                     match_info={"id": str(identifier)})
    renamed = await bind_runtime_identity(rename, providers.handle_update)
    assert json.loads(renamed.body)["provider"]["label"] == "Team connection"
    for request in (Request(gateway, "bob", "/api/providers", "POST"),
                    Request(gateway, "bob", provider_path, "PUT", body={"base_url": "https://other.invalid"}),
                    Request(gateway, "former", "/api/providers"),
                    Request(gateway, "revoked", "/api/providers"),
                    Request(gateway, "bob", "/api/providers", kind="agent")):
        with pytest.raises(web.HTTPForbidden):
            await bind_runtime_identity(request, providers.handle_list)

    async def model_operation(_request):
        return web.Response()

    assert (await bind_runtime_identity(Request(gateway, "bob", "/api/models/1", "PUT"), model_operation)).status == 200
    assert (await db.get_provider(identifier))["api_key"] == "private-credential"
    access = gateway.runtime_service.management_access
    context = await gateway.runtime_service.context(Request(gateway, "alice", "/api/agent/access"), "settings")
    await access.update(context, "owner")
    with pytest.raises(web.HTTPForbidden):
        await bind_runtime_identity(Request(gateway, "bob", "/api/providers"), providers.handle_list)


async def test_visibility_and_owner_transfer_are_owner_only(gateway):
    runtime = gateway.runtime_service
    access = runtime.management_access
    alice = await runtime.context(Request(gateway, "alice", "/api/agent/access"), "settings")
    bob = await runtime.context(Request(gateway, "bob", "/api/agent/access"), "settings")
    assert (await access.settings(bob))["visibility"] == "members"
    assert not await access.can_browse(replace(bob, deferred=True, delegation_id="task-grant"))
    with pytest.raises(PermissionError):
        await access.update(bob, "owner")
    with pytest.raises(PermissionError):
        await access.transfer(bob, "bob")
    with pytest.raises(ValueError):
        await access.transfer(alice, "former")
    await access.update(alice, "owner")
    with pytest.raises(web.HTTPForbidden):
        await bind_runtime_identity(Request(gateway, "bob", "/api/scheduled-tasks"), scheduled_tasks.handle_list)
    result = await access.transfer(alice, "@bob")
    assert result["owner_handle"] == "bob"
    assert not result["can_manage"]
    assert (await access.settings(bob))["can_manage"]
    with pytest.raises(PermissionError):
        await access.update(alice, "members")
    await access.update(bob, "members")
    assert await access.can_browse(alice)


async def test_operator_recovery_and_reenrollment_preserve_primary_owner(gateway):
    store = CoordinatorStore(gateway.agent.memory_db)
    await store.register_agent(handle="peer", node_id="peer-node", owner_handle="system")
    assert not await store.transfer_agent_owner("peer-node", "bob", current_owner="bob")
    assert await store.transfer_agent_owner("peer-node", "alice")
    assert not await store.enroll_agent(handle="peer", node_id="foreign-node", owner_handle="bob", label=None)
    assert not await store.enroll_agent(handle="alias", node_id="peer-node", owner_handle="bob", label=None)
    assert await store.enroll_agent(handle="peer", node_id="peer-node", owner_handle="bob", label=None)
    row = next(row for row in await store.list_agents() if row.handle == "peer")
    assert row.owner_handle == "alice"
    assert not await store.remove_agent("peer", expected_owner="bob")


async def test_members_never_receive_connector_config_or_persona(gateway):
    async def rows():
        return [{"name": "test-source", "enabled": True, "headers": {"Authorization": "Secret"}}]

    gateway.agent.memory_db.list_mcps = rows
    payload = json.loads((await mcps.handle_list(Request(gateway, "bob", "/api/mcps"))).body)
    assert payload == {"mcps": [], "summaries": [{"id": "test-source", "name": "test-source", "enabled": True}]}
    context = await gateway.runtime_service.context(Request(gateway, "bob", "/api/connectors"), "catalog")
    connectors = gateway.runtime_service.official_connectors
    assert (await connectors.list(context, browse=True))["read_only"]
    catalog = await connectors.catalog(context, browse=True)
    assert catalog["connectors"] and not any(item["available"] for item in catalog["connectors"])
    with pytest.raises(PermissionError):
        await connectors.list(context)
    identity = json.loads((await agent_identity.handle_get(Request(gateway, "bob", "/api/agent/identity"))).body)
    assert identity == {"name": "Test agent", "thumbnail": None, "framework_prompt_mutable": False, "can_manage": False}


async def test_retirement_preserves_custom_tasks_and_legacy_definitions(gateway):
    db = gateway.agent.memory_db
    retired_id = await db.add_task(name="quality-scorer", prompt="Legacy", cron_expression="0 * * * *")
    custom_id = await db.add_task(name="Review quality reports", prompt="Custom", cron_expression="0 * * * *")
    await park_retired_observability_tasks(db)
    retired = await db.get_task(retired_id)
    assert not retired["enabled"] and retired["next_run"] is None and retired["prompt"] == "Legacy"
    assert (await db.get_task(custom_id))["enabled"]
