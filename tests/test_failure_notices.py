"""A scheduled run that fails is told, once and privately, to the person it ran for."""

import asyncio
import json
from types import SimpleNamespace

from aiohttp import web
import pytest

from openagent_core.core.scheduler import Scheduler
from openagent_core.memory.schedule import build_one_shot_expression
from openagent_server.automation_execution import NativeAutomationExecution
from openagent_server.gateway.api import notices as api
from openagent_server.notices import NativeNotices
from openagent_server.runtime_service import bind_runtime_identity
from test_management_access import Request, gateway  # noqa: F401 - shared fixture


@pytest.fixture
async def service(gateway):  # noqa: F811
    service = gateway.runtime_service
    service.notices = NativeNotices(gateway.agent.memory_db.db_path)
    await service.notices.start()
    service.automation_execution = NativeAutomationExecution(service)
    gateway.announced = []

    async def broadcast_resource(*event):
        gateway.announced.append(event)

    gateway.broadcast_resource = broadcast_resource
    return service


async def failed_run(service, handle, *, name="Morning report", cron="0 9 * * *", error="", run_id="firing"):
    """One scheduled firing that `handle` authorized and that failed."""
    db = service.agent.memory_db
    identifier = await db.add_task(name=name, prompt="Private instructions", cron_expression=cron)
    definition = await service.automations.definition("task", identifier)
    context = await service.context(Request(service.gateway, handle, "/api/scheduled-tasks"), "settings")
    await service.automations.capture("task", definition, context, shared=handle != "alice")
    accepted = await service.automations.resolve("task", definition, run_id, "session")
    await service.automations.authorize_run_projection("task", run_id, accepted)
    await db.add_task_run(task_id=identifier, run_id=run_id, trigger="schedule")
    await db.update_task_run(run_id, status="failed", error=error)
    # A one-shot delegation is retired as soon as its occurrence ends.
    await service.automations.complete_occurrence(accepted)
    return await db.get_task(identifier), await db.get_task_run(run_id)


async def listed(service, handle):
    response = await bind_runtime_identity(Request(service.gateway, handle, "/api/notices"), api.handle_list)
    return json.loads(response.body)["notices"]


async def dismiss(service, handle, notice):
    request = Request(service.gateway, handle, f"/api/notices/{notice}", "DELETE", match_info={"id": notice})
    return (await bind_runtime_identity(request, api.handle_dismiss)).status


async def test_only_the_person_the_run_was_for_is_told_until_they_dismiss_it(service):
    definition, run = await failed_run(service, "bob", error="Error code: 401 - invalid api key at https://private.example")
    for _ in range(2):
        await service.automation_execution.unattended_run_failed("scheduled_task", definition, run)

    assert await listed(service, "alice") == []
    [notice] = await listed(service, "bob")
    assert notice["title"] == "“Morning report” did not complete"
    assert "authentication is invalid" in notice["body"] and "stays scheduled" in notice["body"]
    assert "private.example" not in json.dumps(notice) and "Private instructions" not in json.dumps(notice)
    assert (notice["kind"], notice["definition_id"], notice["run_id"]) == ("scheduled_task", definition["id"], "firing")
    # One announcement, and nothing in it about whom or what it concerns.
    assert service.gateway.announced == [("notice", "created")]

    assert await dismiss(service, "alice", notice["id"]) == 404
    assert await dismiss(service, "bob", notice["id"]) == 200
    assert await dismiss(service, "bob", notice["id"]) == 404
    assert await listed(service, "bob") == []
    await service.automation_execution.unattended_run_failed("scheduled_task", definition, run)
    assert await listed(service, "bob") == []
    assert service.gateway.announced == [("notice", "created"), ("notice", "deleted")]


async def test_a_one_shot_task_is_reported_although_its_delegation_has_ended(service):
    definition, run = await failed_run(service, "alice", cron=build_one_shot_expression(4102444800))
    await service.automation_execution.unattended_run_failed("scheduled_task", definition, run)
    [notice] = await listed(service, "alice")
    assert "will not run again on its own" in notice["body"]


@pytest.mark.parametrize("cron,outcome", [
    ("0 9 * * *", "stays scheduled"), (build_one_shot_expression(4102444800), "will not run again on its own"),
])
async def test_a_workflow_is_reported_by_the_schedule_that_started_it(service, cron, outcome):
    db = service.agent.memory_db
    identifier = await db.add_workflow(name="Weekly digest", graph={"version": 1, "variables": {}, "edges": [], "nodes": [
        {"id": "other", "type": "trigger-schedule", "config": {"cron_expression": "0 1 * * *"}},
        {"id": "entry", "type": "trigger-schedule", "config": {"cron_expression": cron}}]})
    definition = await service.automations.definition("workflow", identifier)
    context = await service.context(Request(service.gateway, "bob", "/api/workflows"), "settings")
    await service.automations.capture("workflow", definition, context, shared=True)
    accepted = await service.automations.resolve("workflow", definition, "firing", "session")
    await service.automations.authorize_run_projection("workflow", "firing", accepted)
    await service.automation_execution.unattended_run_failed("workflow", await db.get_workflow(identifier), {
        "id": "firing", "status": "failed", "error": "block two failed", "entry_node_id": "entry"})
    [notice] = await listed(service, "bob")
    assert (notice["kind"], notice["definition_id"]) == ("workflow", identifier)
    assert outcome in notice["body"] and "block two" not in notice["body"]


async def test_a_run_approved_over_the_owners_channel_is_told_to_the_agent_owner(service):
    definition, run = await failed_run(service, "alice")
    async with service.automations._connection() as conn:
        await conn.execute("UPDATE operational_resource_owners SET owner_principal_id='user:__bridge_telegram' "
                           "WHERE resource_id='firing'")
        await conn.commit()
    await service.automation_execution.unattended_run_failed("scheduled_task", definition, run)
    assert len(await listed(service, "alice")) == 1
    assert await listed(service, "bob") == []


async def test_an_unattributed_run_is_told_to_nobody(service):
    db = service.agent.memory_db
    identifier = await db.add_task(name="Imported", prompt="work", cron_expression="0 9 * * *")
    await db.add_task_run(task_id=identifier, run_id="unowned", trigger="schedule")
    await service.automation_execution.unattended_run_failed(
        "scheduled_task", await db.get_task(identifier), await db.get_task_run("unowned"))
    assert await listed(service, "alice") == [] and service.gateway.announced == []


async def test_notices_need_a_current_sign_in_and_stay_bounded(service):
    for request in (Request(service.gateway, "revoked", "/api/notices"),
                    Request(service.gateway, "bob", "/api/notices", kind="token")):
        with pytest.raises(web.HTTPForbidden):
            await bind_runtime_identity(request, api.handle_list)
    for index in range(60):
        await service.notices.add("network", "alice", id=str(index), title="t", body="b",
                                  kind="workflow", definition_id="d", run_id=str(index))
    kept = await listed(service, "alice")
    assert [notice["id"] for notice in kept] == [str(index) for index in range(59, 9, -1)]


@pytest.mark.skipif(not hasattr(Scheduler, "_report_unattended_failure"),
                    reason="the installed Core does not report unattended failures")
async def test_the_scheduler_reports_the_first_failure_of_a_streak(service):
    db = service.agent.memory_db
    identifier = await db.add_task(name="Nightly", prompt="work", cron_expression="* * * * *")
    definition = await service.automations.definition("task", identifier)
    context = await service.context(Request(service.gateway, "alice", "/api/scheduled-tasks"), "settings")
    await service.automations.capture("task", definition, context)

    async def execute_operation(request, context, operation):
        await operation.execute(request, context, None)

    async def wait(run_id, context):
        return SimpleNamespace(status="success", output=None)

    service.runtime.execute_operation, service.runtime.wait = execute_operation, wait
    scheduler = Scheduler(db, service.agent, execution_service=service.automation_execution)

    async def broken(task):
        raise RuntimeError("The selected model is not available")

    service.automation_execution.register_task_hook("broken", lambda task, _next: broken(task))
    for _ in range(2):
        await db.update_task(identifier, next_run=1)
        await scheduler._check_and_run()
        await asyncio.gather(*tuple(scheduler._workflow_tasks))
    assert [run["status"] for run in await db.list_task_runs(identifier)] == ["failed", "failed"]
    assert len(await listed(service, "alice")) == 1
