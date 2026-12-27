from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
import sqlite3

import pytest
from openagent_core.contracts import RunRequest, RunRecord
from openagent_core.runtime import execution_scope
from openagent_core.core.execution_profile import strict_local_only_scope
from openagent_server import scheduled_reserve as reserve
from test_procedure_learning import trace, setup, owner, turn


def member(owner, name="memberone"):
    p = replace(owner[3].author, subject_id=name)
    return replace(
        owner[3], author=p, initiator=p, authority=p, audience=(p,), ingress_id="native"
    )


async def chat(
    owner,
    ctx,
    run,
    text="Compare campaigns",
    ev=None,
    status="success",
    bad=False,
    cancel=False,
    revoked=False,
):
    host, agent, directory, _ = owner
    req = RunRequest(run, ctx.session_id, run, text)
    with execution_scope(object(), ctx, run):
        async with host.request_scope(req, ctx, None):
            result = [p.text for p in agent.host_prompt_provider.prompt_blocks(ctx)]
    rec = RunRecord(
        run,
        ctx.session_id,
        ctx.tenant_id,
        status,
        "wrong" if bad else req.fingerprint(ctx),
        "- private-output\n- more",
        cancel_requested=cancel,
    )
    if revoked:
        directory.principal_active.return_value = False
    for _ in range(2):
        await host.observe(req, ctx, rec, ev or trace("search", "read"))
    return result


async def test_member_isolation(owner):
    ctx = member(owner)
    assert not await chat(owner, ctx, "one", "Compare campaigns private-input")
    assert not await chat(owner, ctx, "two")
    assert (
        "Read the underlying"
        in (await chat(owner, replace(ctx, session_id="another"), "three"))[0]
    )
    assert not await chat(owner, member(owner, "membertwo"), "four")
    assert not await turn(owner, "five", "Compare campaigns")
    rows = (
        owner[0].workflow.library.db.execute("select * from member_patterns").fetchall()
    )
    assert len(rows) == 4 and len({r[1] for r in rows}) == 2
    assert all(
        x not in str(rows)
        for x in ("private-", "memberone", "membertwo", "another", "private-value")
    )
    assert (
        not owner[0]
        .workflow.library.db.execute("select * from review_versions")
        .fetchall()
    )


async def test_standing_preference(owner):
    ctx = member(owner)
    assert not await chat(
        owner, ctx, "one", "Always compare campaigns in bullets", trace()
    )
    assert "bullet points" in (await chat(owner, ctx, "two"))[0]
    assert not await chat(owner, ctx, "three", "Compare orders")
    assert not await chat(owner, ctx, "four", "Compare campaigns just this once")


@pytest.mark.parametrize(
    "reason",
    [
        "shared",
        "authority",
        "channel",
        "delegated",
        "parent",
        "agent",
        "revoked",
        "cancel",
        "bad",
        "error",
        "unknown",
        "failed",
        "disabled",
        "expired",
        "other",
        "bridge",
    ],
)
async def test_excluded(owner, reason):
    ctx = member(owner)
    p = owner[3].author
    if reason == "bridge":
        ctx = member(owner, "__bridge_telegram")
    edits = {
        "shared": dict(audience=(ctx.author, p)),
        "authority": dict(authority=p),
        "channel": dict(ingress_id="channel:external"),
        "delegated": dict(deferred=True, delegation_id="d"),
        "parent": dict(parent_run_id="p"),
        "agent": dict(agent_id="elsewhere"),
    }
    ctx = replace(ctx, **edits.get(reason, {}))
    if reason == "disabled":
        owner[1].config["skills"]["enabled"] = False
    if reason == "expired":
        owner[2].principal_active.return_value = False
    if reason == "other":
        owner[2].authorize.return_value = False
    assert not await chat(
        owner,
        ctx,
        "one",
        ev=trace(
            "search",
            "read",
            {"unknown": "send", "failed": "!compare"}.get(reason, "verify"),
        ),
        status="failed" if reason == "error" else "success",
        bad=reason == "bad",
        cancel=reason == "cancel",
        revoked=reason == "revoked",
    )
    assert (
        not owner[0]
        .workflow.library.db.execute("select * from member_patterns")
        .fetchall()
    )


def source(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE scheduled_tasks(id,enabled,model);
        CREATE TABLE task_runs(id,task_id,session_id,started_at,finished_at,trigger,status,error,output);
        CREATE TABLE standalone_automation_grants(id,kind,definition_id,revoked);
        CREATE TABLE session_runs(id,session_id,tenant_id,created_at_ms,runner_kind,status,metadata_json,model);
        CREATE TABLE domain_events(run_id,event_type);
        INSERT INTO scheduled_tasks VALUES('task',1,'primary:one');
        INSERT INTO standalone_automation_grants VALUES('grant','task','task',0);
        INSERT INTO task_runs VALUES(1,'task',1,unixepoch()-5,unixepoch(),'schedule','failed','No available ChatGPT accounts.',NULL);
        INSERT INTO session_runs VALUES('child',1,'team',unixepoch()*1000,'agent','failed',
        '{"model_ref":"primary:one","execution_context":{"parent_run_id":"p","delegation_id":"grant","deferred":true}}','one');
        INSERT INTO task_runs VALUES(2,'task',2,unixepoch()-3,unixepoch(),'schedule','success',NULL,'{"budget":{"skipped":true}}');
        """)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE scheduled_tasks SET enabled=0",
        "UPDATE standalone_automation_grants SET revoked=1",
        "UPDATE task_runs SET trigger='retry'",
        "UPDATE task_runs SET finished_at=0",
        "UPDATE task_runs SET error='other'",
        "UPDATE session_runs SET model='two'",
        "UPDATE session_runs SET metadata_json='{}'",
        "INSERT INTO domain_events VALUES('child','run.reserve_selected')",
        "UPDATE task_runs SET status='success'; UPDATE session_runs SET status='success'",
    ],
)
def test_clear(tmp_path, sql):
    path = tmp_path / "source"
    source(path)
    assert reserve.unavailable(path, "team", "primary:one", "grant")
    assert not reserve.unavailable(path, "team", "primary:one", "other")
    with sqlite3.connect(path) as db:
        db.executescript(sql)
    assert not reserve.unavailable(path, "team", "primary:one", "grant")


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "other",
        "manual",
        "local",
        "budget",
        "access",
        "pin",
        "audience",
        "disabled",
    ],
)
async def test_routing(owner, tmp_path, case):
    host, agent, _, ctx = owner
    path = tmp_path / "source"
    source(path)
    agent.memory_db = SimpleNamespace(db_path=path)
    agent.model = SimpleNamespace(_require_run_model=AsyncMock())
    host.skip_marker = "budget"
    host.reserves = (
        reserve.policy({"OPENAGENT_SCHEDULED_RESERVES": "primary:one=reserve:two"})
        if case != "disabled"
        else {}
    )
    parent = replace(ctx, deferred=True, delegation_id="grant")
    child = replace(parent, parent_run_id="p", session_id="child")
    if case == "other":
        child = replace(child, delegation_id="another")
    if case == "audience":
        child = replace(child, audience=(member(owner).author,))
    if case != "manual":
        host.scheduled_parents["p"] = (parent, "primary:one")
    runtime = SimpleNamespace(
        authorize=AsyncMock(), services=SimpleNamespace(store=AsyncMock())
    )
    if case == "budget":
        agent.model._require_run_model.side_effect = [None, ValueError()]
    if case == "access":
        runtime.authorize.side_effect = PermissionError()
    req = RunRequest(
        "x", "child", "x", "private", model_ref="primary:one" if case != "pin" else None
    )
    with strict_local_only_scope(case == "local"):
        async with host.request_scope(req, child, runtime) as resolved:
            assert resolved == (
                replace(req, model_ref="reserve:two") if case == "normal" else req
            )
    assert runtime.services.store.append_event.await_count == int(case == "normal")
    if case == "normal":
        assert agent.model._require_run_model.await_count == 2
        assert runtime.authorize.await_count == 2
        activity = str(await turn(owner, "count", "Efficacia skill"))
        assert (
            "Budget skips (no work): 1" in activity
            and "Account unavailable: 1" in activity
        )
