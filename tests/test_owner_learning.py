import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openagent_core.contracts import PrincipalRef, ExecutionContext
from openagent_core.runtime import execution_scope
from openagent_server.owner_learning import configured_learning, REPORT


@pytest.fixture
def setup(tmp_path):
    p = PrincipalRef("openagent", "team", "alice")
    ctx = ExecutionContext(p, p, p, "private", "agent", (p,))
    agent = SimpleNamespace(name="agent", config={"skills": {"enabled": True, "review_enabled": True}})
    directory = SimpleNamespace(owner_handle=AsyncMock(return_value="alice"),
                                principal_active=AsyncMock(return_value=True),
                                authorize=AsyncMock(return_value=True))
    env = {"OPENAGENT_OWNER_REPORT_LEARNING": "1", "OPENAGENT_REPORT_TENANT": "team",
           "OPENAGENT_REPORT_OWNER": "alice", "OPENAGENT_REPORT_DIRECTORY": str(tmp_path.resolve())}
    tmp_path.chmod(0o700)
    return agent, directory, env, ctx


@pytest.mark.asyncio
async def test_private_turn_feedback_and_reopen(setup):
    agent, directory, env, ctx = setup
    runtime = object()
    for step, run in enumerate(("one", "two", "three")):
        request = SimpleNamespace(run_id=run, input="metrics report", session_id="private")
        binding = configured_learning(agent, directory, directory, env)
        try:
            with execution_scope(runtime, ctx, request.run_id):
                async with binding.request_scope(request, ctx, runtime):
                    blocks = agent.host_prompt_provider.prompt_blocks
                    assert not blocks(ctx) if step != 1 else blocks(ctx)[0].text == REPORT
                    if step == 0:
                        record = SimpleNamespace(run_id="one", session_id="private", tenant_id="team",
                                                 output="Period: June\nSource: ledger", status="success")
                        await binding.observe(request, ctx, record)
                    elif step == 1:
                        assert not blocks(replace(ctx, session_id="unrelated"))
                        result = SimpleNamespace(run_id="two", terminal=True, session_id="private", tenant_id="team")
                        adapter = SimpleNamespace(get_run=AsyncMock(return_value=result))
                        await binding.feedback(adapter, ctx, "two", "correction", "corrected")
                        assert not blocks(ctx)
        finally:
            binding.close()


@pytest.mark.asyncio
async def test_late_review_rechecks_owner(setup):
    agent, directory, env, ctx = setup
    binding = configured_learning(agent, directory, directory, env)
    try:
        async with binding.request_scope(SimpleNamespace(run_id="id", input="metrics report", session_id="private"), ctx, None):
            async def review():
                return await agent.receive_skill_proposal(parent_session_id="private",
                    review_session_id="child", proposal="cite source and period", usage={})
            task = asyncio.create_task(review())
        directory.owner_handle.return_value = "other"
        assert await task is None
        directory.owner_handle.return_value = "alice"
        assert await review() is None
        for other in (replace(ctx, parent_run_id="parent"), replace(ctx, delegation_id="delegated"),
                      replace(ctx, audience=(ctx.author, ctx.author))):
            async with binding.request_scope(SimpleNamespace(run_id="id", input="metrics report", session_id="private"), other, None):
                assert await review() is None
    finally:
        binding.close()


def test_no_ambient_grant_or_shared_directory(setup, tmp_path):
    agent, directory, env, _ = setup
    assert configured_learning(agent, directory, directory, {}) is None
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        configured_learning(agent, directory, directory, env)


@pytest.mark.asyncio
async def test_runtime_installs_learning_on_authorized_device_turn(tmp_path):
    from test_runtime_service import FakeAgent
    from test_runtime_access import Request
    from openagent_core.core.on_behalf_context import install_on_behalf_identity, reset_on_behalf_identity
    from openagent_core.runtime import current_execution_context
    from openagent_server.runtime_service import NativeRuntimeService
    from openagent_storage_sqlite import SqliteRuntimeStore

    seen = []

    class Agent(FakeAgent):
        async def run_stream(self, message, **kwargs):
            context = current_execution_context()
            seen.append(tuple(b.text for b in self.host_prompt_provider.prompt_blocks(context)))
            if message.endswith("learn"):
                message = "ok\nPeriod: June\nSource: ledger"
            async for event in super().run_stream(message, **kwargs):
                yield event

    agent = Agent(tmp_path / "state.sqlite3")
    grant = tmp_path / "private"
    grant.mkdir(mode=0o700)
    agent.config["skills"] = {"enabled": True, "review_enabled": True}
    agent.product_environment = {"OPENAGENT_OWNER_REPORT_LEARNING": "1", "OPENAGENT_REPORT_TENANT": "network",
                                 "OPENAGENT_REPORT_OWNER": "alice", "OPENAGENT_REPORT_DIRECTORY": str(grant.resolve())}
    seed = SqliteRuntimeStore(agent.memory_db.db_path)
    await seed.start()
    await seed.close()
    gateway = SimpleNamespace(agent=agent, _request_device_still_authorized=AsyncMock(return_value=True))
    service = NativeRuntimeService(gateway, agent)
    p = PrincipalRef("openagent", "network", "alice")
    service.directory.owner_handle = AsyncMock(return_value="alice")
    service.directory.principal_active = AsyncMock(return_value=True)

    try:
        await service.start()
        identity = await service.authorizer.bind_request(Request(gateway,"alice"))
        token = install_on_behalf_identity(identity)
        try:
            for turn in ("learn", "apply", "retired", "revoked"):
                if turn == "revoked":
                    service.directory.owner_handle.return_value = None
                _ = [e async for e in service.facade.run_stream("metrics report:" + turn, session_id="session", run_id=turn)]
            assert seen == [(), (REPORT,), (), ()]
            assert service.owner_learning.workflow._usage("apply") == ("report", 1)
        finally:
            reset_on_behalf_identity(token)
    finally:
        await service.close()
    assert agent.receive_skill_proposal is None


@pytest.mark.asyncio
async def test_real_acl_change_before_qualification(setup, tmp_path):
    from openagent_core.contracts import RunRequest
    from openagent_storage_sqlite import SqliteRuntimeStore
    from openagent_server.runtime_access import NativeRuntimeAuthorizer
    from test_runtime_access import Request

    agent, directory, env, _ = setup
    env["OPENAGENT_REPORT_TENANT"] = "network"
    path = tmp_path / "runs.sqlite"
    store = SqliteRuntimeStore(path)
    await store.start()
    gateway = SimpleNamespace(agent=agent, _request_device_still_authorized=AsyncMock(return_value=True))
    policy = NativeRuntimeAuthorizer(gateway, path)
    binding = configured_learning(agent, directory, policy, env)
    try:
        identity = await policy.bind_request(Request(gateway, "alice"))
        ctx = await policy.context_for_identity(identity, "private")
        request = RunRequest("one", "private", "one", "metrics report")
        await store.accept(request, ctx)
        assert await binding.allowed(ctx)
        store.connection.execute("INSERT INTO resource_acl(tenant_id, resource_type, resource_id, "
                                 "principal_type, principal_id, permission, acl_version, granted_at_ms) "
                                 "VALUES('network','session','private','user','bob','view',1,1)")
        assert not await binding.allowed(ctx)
        result = SimpleNamespace(run_id="one", session_id="private", tenant_id="network",
                                 output="Period: June\nSource: ledger", status="success")
        await binding.observe(request, ctx, result)
        assert not binding.workflow.library.db.execute("SELECT * FROM review_versions").fetchall()
    finally:
        binding.close()
        await store.close()
