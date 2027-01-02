"""Only exact, current host approvals enter the standalone operation route."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from openagent_core import ExecutionContext, PrincipalRef, RunRequest
from openagent_core.operations import StagedOperation
from openagent_server.approved_operations import ApprovedOperations, ApprovedProjection


@pytest.mark.asyncio
async def test_exact_host_approval_and_plain_chat():
    actor = PrincipalRef("issuer", "tenant", "user")
    context = ExecutionContext(actor, actor, actor, "session", "agent", (actor,))
    request = RunRequest("run", "session", "once", "approved task")
    lookup = AsyncMock(return_value=None)
    operation = StagedOperation("select", 1, lambda state: None)
    catalog = ApprovedOperations([operation], lookup=lookup, inference=AsyncMock())
    resolve = catalog.executor_options()["resolve_operation"]
    assert await resolve(request, context) is None
    approved = ApprovedProjection(request.fingerprint(context), "select", 1, "binding", "Select IDs")
    lookup.return_value = approved
    invocation = await resolve(request, context)
    assert invocation.name == "select"
    assert invocation.inputs == {"task": "Select IDs", "binding": "binding"}
    for change in ({"input": "other"}, {"run_id": "other"}, {"idempotency_key": "new"}):
        with pytest.raises(PermissionError):
            await resolve(replace(request, **change), context)
    lookup.return_value = replace(approved, resume_run_id="previous")
    resumed = await resolve(request, context)
    assert resumed.resume_run_id == "previous"
    assert resumed.inputs == invocation.inputs  # Core checks against the original digest
    for change in ({"version": True}, {"binding": ""}, {"task": None}, {"resume_run_id": "run"},
                   {"resume_run_id": ""}, {"version": 2}, {"operation": "other"}):
        lookup.return_value = replace(approved, **change)
        with pytest.raises(PermissionError):
            await resolve(request, context)
    other = PrincipalRef("issuer", "tenant", "other")
    for changed in (replace(context, audience=(actor, other)), replace(context, author=other),
                    replace(context, deferred=True, delegation_id="delegated"), replace(context, parent_run_id="other")):
        lookup.return_value = replace(approved, fingerprint=request.fingerprint(changed))
        with pytest.raises(PermissionError):
            await resolve(request, changed)
    override = replace(request, model_ref="alternate")
    lookup.return_value = replace(approved, fingerprint=override.fingerprint(context))
    with pytest.raises(PermissionError):
        await resolve(override, context)
    lookup.side_effect = PermissionError("revoked")
    with pytest.raises(PermissionError, match="revoked"):
        await resolve(request, context)


def test_per_operation_routes_require_core_support(monkeypatch):
    from openagent_core.engine import AgentExecutor

    operation = StagedOperation("select", 1, lambda state: None)
    routes = {"select": AsyncMock()}
    monkeypatch.setattr(AgentExecutor, "supports_operation_routes", False, raising=False)
    with pytest.raises(ValueError, match="Core support"):
        ApprovedOperations([operation], lookup=AsyncMock(), inference=routes)
    monkeypatch.setattr(AgentExecutor, "supports_operation_routes", True)
    approved = ApprovedOperations([operation], lookup=AsyncMock(), inference=routes)
    routes.clear()
    assert set(approved.executor_options()["operation_inference"]) == {"select"}
    with pytest.raises(ValueError):
        ApprovedOperations([operation], lookup=AsyncMock(), inference=routes)


@pytest.mark.asyncio
async def test_standalone_gateway_dispatches_approved_message(tmp_path):
    from types import SimpleNamespace
    from openagent_core.memory.db import MemoryDB
    from openagent_core.operations import CompleteOperation
    from openagent_server.gateway.server import Gateway
    from openagent_server.runtime_service import NativeRuntimeService
    from test_runtime_access import Request
    from test_runtime_service import FakeAgent

    agent = FakeAgent(tmp_path / "state.sqlite3")
    agent.product_environment = {}
    agent.memory_db = database = MemoryDB(str(tmp_path / "state.sqlite3"))
    await database.connect()
    try:
        def finish(state):
            assert state.inputs["binding"] == "approved-record"
            return CompleteOperation("verified")

        async def lookup(run_id, context):
            if run_id == "approved":
                expected = RunRequest("approved", "session", "approved", "project")
                return ApprovedProjection(expected.fingerprint(context), "select", 1, "approved-record", "Select IDs")

        catalog = ApprovedOperations([StagedOperation("select", 1, finish)], lookup=lookup, inference=AsyncMock())
        state = SimpleNamespace(identity=SimpleNamespace(public_hex="fixture"), network_name="network",
                                role="coordinator")
        gateway = Gateway(agent, state, approved_operations=catalog)
        gateway._request_device_still_authorized = AsyncMock(return_value=True)
        gateway.runtime_service = service = NativeRuntimeService(gateway, agent)
        await service.start()
        try:
            identity = await service.authorizer.bind_request(Request(gateway, "alice"))
            for key, answer in [("approved", "verified"), ("ordinary", "answer: project")]:
                prepared = await service.admit_message(identity=identity, message="project",
                                                       session_id="session", run_id=key)
                events = [event async for event in service.observe_run(prepared)]
                assert events[-1]["text"] == answer
            assert len(agent.calls) == 1
        finally:
            await gateway.stop()
    finally:
        await database.close()
