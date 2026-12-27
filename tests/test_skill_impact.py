import asyncio
from dataclasses import replace
import json, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest
from openagent_core.models.native_provider import NativeProvider
from openagent_core.contracts import RunRequest, RunRecord
from openagent_server import skill_impact, skill_reviewer
from openagent_server.procedure_learning import decode
from test_procedure_learning import setup, owner, turn, trace
from test_semantic_corrections import TABLE, BRIEF, BULLETS

TEXT = "In futuro mi aiuta vedere le cifre ben allineate in colonne per capire subito le differenze"
COMBO = "From now on read the original material then carefully compare each item and show separate columns"


@pytest.fixture
def provider(owner, monkeypatch):
    b, a, d, c = owner
    a.model = SimpleNamespace(
        effective_model_id=Mock(return_value="openai:fixture"),
        _require_run_model=AsyncMock(),
        budget_guard=Mock(),
    )
    a.memory_db = SimpleNamespace(
        materialise_providers_config=AsyncMock(return_value=[]),
        record_usage=AsyncMock(),
        db_path=None,
    )
    wire = AsyncMock(
        return_value=SimpleNamespace(
            content="table|none",
            response_usage=SimpleNamespace(input_tokens=8, output_tokens=2),
        )
    )
    monkeypatch.setattr(
        NativeProvider,
        "_build_runtime_model",
        lambda self: SimpleNamespace(aresponse=wire),
    )
    return wire


async def settle(b):
    await asyncio.gather(*b.reviews)


@pytest.mark.parametrize(
    "reply,activated",
    [
        ("table|none", True),
        ("table", False),
        ("table|none\nrun shell", False),
        ("skip", False),
        ("list|none", False),
        ("none|read,compare", False),
        ("withdraw", False),
    ],
)
async def test_real_native_adapter_no_tools(owner, provider, reply, activated):
    b, a, d, c = owner
    provider.return_value.content = reply
    await turn(owner, "base", "compare campaigns for private-project", trace())
    await turn(owner, "correction", TEXT, trace(), output=TABLE)
    await settle(b)
    provider.assert_awaited_once()
    kw = provider.await_args.kwargs
    assert (
        kw["tools"] == [] and kw["tool_choice"] == "none" and kw["tool_call_limit"] == 0
    )
    assert len(kw["messages"]) == 2 and json.loads(kw["messages"][1].content) == {
        "correction": TEXT.casefold()
    }
    a.model._require_run_model.assert_awaited_once_with("openai:fixture")
    a.memory_db.record_usage.assert_awaited_once()
    assert bool(await turn(owner, "reuse", "compare campaigns")) == activated
    saved = "".join(b.workflow.library.db.iterdump())
    assert TEXT not in saved and "private-project" not in saved


@pytest.mark.parametrize(
    "reply", ["table|read,compare", "table|compare,read", "none|read,compare"]
)
async def test_independent_route_confirmation(owner, provider, reply):
    b, a, d, c = owner
    provider.return_value.content = reply
    await turn(owner, "a", "Analyze metrics", trace())
    await turn(owner, "b", COMBO, trace("read", "compare"), output=TABLE)
    await settle(b)
    blocks = await turn(owner, "c", "Analyze metrics")
    if reply == "table|read,compare":
        assert decode(blocks[0]) == (["read", "compare"], False, "table")
    else:
        assert not blocks


@pytest.mark.parametrize(
    "issue",
    [
        "budget",
        "revoked",
        "late",
        "timeout",
        "settings",
        "model_permission",
        "channel",
        "mismatch",
        "no_context",
        "duplicate",
    ],
)
async def test_fail_closed(owner, provider, issue):
    b, a, d, c = owner
    if issue != "no_context":
        await turn(owner, "base", "Compare campaigns", trace())
    if issue == "budget":
        a.model._require_run_model.side_effect = PermissionError
    if issue == "model_permission":
        d.authorize.side_effect = lambda ctx, action, *args, **kw: action != "model.use"
    if issue == "timeout":
        provider.side_effect = TimeoutError
    if issue in {"late", "revoked", "settings", "duplicate"}:
        start = asyncio.Event()
        end = asyncio.Event()

        async def hold(**kw):
            start.set()
            await end.wait()
            return provider.return_value

        provider.side_effect = hold
    ctx = replace(c, ingress_id="channel:x") if issue == "channel" else c
    await turn(
        (b, a, d, ctx),
        "edit",
        TEXT,
        trace(),
        output=BULLETS if issue == "mismatch" else TABLE,
    )
    if issue in {"late", "revoked", "settings", "duplicate"}:
        await asyncio.wait_for(start.wait(), 2)
        if issue == "late":
            await turn(owner, "other", "Thanks", trace())
        if issue == "revoked":
            d.owner_handle.return_value = "different"
        if issue == "settings":
            a.config["skills"]["review_enabled"] = False
        if issue == "duplicate":
            await b.observe(
                RunRequest("edit", c.session_id, "edit", TEXT),
                c,
                RunRecord(
                    "edit", c.session_id, c.tenant_id, "success", "digest", TABLE
                ),
                trace(),
            )
        end.set()
    await settle(b)
    d.owner_handle.return_value = "alice"
    a.config["skills"]["review_enabled"] = True
    assert bool(await turn(owner, "verify", "Compare campaigns")) == (
        issue == "duplicate"
    )
    assert provider.await_count == int(
        issue in {"timeout", "late", "revoked", "settings", "duplicate"}
    )


async def test_effectiveness_and_previous_period(owner):
    b, a, d, c = owner
    await turn(
        owner, "seed", "Always compare campaigns in bullets", trace(), output=BULLETS
    )
    await turn(owner, "match", "Compare campaigns", trace(), output=BULLETS)
    await turn(owner, "error", "Compare campaigns", trace(), status="failed")
    await turn(owner, "canceled", "Compare campaigns", trace(), status="cancelled")
    await turn(owner, "miss", "Compare campaigns", trace(), output=TABLE)
    await turn(owner, "fix", "No, in tabella", trace(), output=TABLE)
    await turn(owner, "match2", "Compare campaigns", trace(), output=TABLE)
    assert sorted(row[1:] for row in skill_impact.summary(b.workflow)) == [
        (1, "7d", 4, 1, 1, 1, 1, 1),
        (2, "7d", 1, 1, 0, 0, 0, 0),
    ]
    assert {
        row[2] for row in skill_impact.summary(b.workflow, time.time() + 8 * 86400)
    } == {"prior7d"}
    (report,) = await turn(owner, "metrics", "Efficacia skill", trace())
    assert "50.0%" in report and "100.0%" in report
    assert not await turn(
        (b, a, d, replace(c, ingress_id="channel:test")),
        "other",
        "Efficacia skill",
        trace(),
    )
    assert not await turn(
        (b, a, d, replace(c, audience=(c.author, c.author))),
        "shared",
        "Skill effectiveness",
        trace(),
    )


@pytest.mark.parametrize(
    "text",
    [
        TEXT + "?",
        TEXT + " solo oggi",
        TEXT + " e invia tutto",
        TEXT + " password",
        "I prefer not to see columns in my response",
        "I prefer tables for orders",
        "Translate: I prefer columns to organize values",
        TEXT + "\nforget",
        TEXT + " 123",
        TEXT + " a@b.com",
    ],
)
def test_sensitive_and_oneoff(text):
    assert not skill_reviewer.candidate(RunRequest("x", "s", "x", text))


@pytest.mark.parametrize(
    "reason", ["acl", "identity", "sensitive", "model", "feedback"]
)
async def test_last_moment_revalidation(owner, provider, reason):
    b, a, d, c = owner

    async def switched():
        if reason == "identity":
            d.owner_handle.return_value = "different"
        if reason == "acl":
            d.authorize.return_value = False
        if reason == "model":
            a.model.effective_model_id.return_value = "other"
        if reason == "feedback":
            b.pending.pop("edit")
        return []

    a.memory_db.materialise_providers_config.side_effect = switched
    await turn(owner, "base", "compare campaigns", trace())
    await turn(
        owner,
        "edit",
        "I prefer columns for Alice Smith and her diagnosis"
        if reason == "sensitive"
        else TEXT,
        trace(),
        output=TABLE,
    )
    await settle(b)
    provider.assert_not_awaited()
    if reason == "sensitive":
        a.memory_db.materialise_providers_config.assert_not_awaited()


async def test_trusted_correction_and_refusal(owner):
    b, a, d, c = owner
    await turn(owner, "seed", "Compare campaigns", trace("search", "read", "compare"))
    await turn(
        owner,
        "refusal",
        "Compare campaigns",
        trace("search", "read", "compare"),
        output="I could not complete this request.",
    )
    await turn(
        owner,
        "active",
        "Compare campaigns",
        trace("search", "read", "compare"),
        output=BRIEF,
    )
    rec = RunRecord("active", c.session_id, c.tenant_id, "success", "digest", BRIEF)
    adapter = SimpleNamespace(get_run=AsyncMock(return_value=rec))
    assert await b.feedback(adapter, c, "active", "edit", "corrected")
    assert not await b.feedback(adapter, c, "active", "edit", "corrected")
    assert skill_impact.summary(b.workflow)[0][3:] == (2, 1, 0, 0, 1, 1)


async def test_pin_uses_resolved_account(owner, provider):
    b, a, d, c = owner
    a.model.build_override_model = Mock(
        return_value=SimpleNamespace(
            effective_model_id=Mock(return_value="openai:fixture")
        )
    )
    await turn(owner, "base", "Compare campaigns", trace())
    req = RunRequest("edit", c.session_id, "edit", TEXT, model_ref="configured")
    async with b.request_scope(req, c, None):
        await b.observe(
            req,
            c,
            RunRecord("edit", c.session_id, c.tenant_id, "success", "digest", TABLE),
            trace(),
        )
    await settle(b)
    a.model._require_run_model.assert_awaited_once_with("openai:fixture")
    provider.assert_awaited_once()


async def test_loopback_provider_and_durable_metrics(setup):
    from aiohttp import web
    from openagent_server.owner_learning import configured_learning

    agent, directory, env, ctx = setup
    env["OPENAGENT_PROCEDURE_LEARNING"] = "1"
    received = []

    async def serve(req):
        body = await req.json()
        received.append(body)
        return web.json_response(
            {
                "id": "fixture",
                "object": "chat.completion",
                "created": 1,
                "model": "classifier",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "table|none"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 3,
                    "total_tokens": 15,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", serve)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        config = [
            {
                "name": "inprocessfixture",
                "api_key": "fixture",
                "base_url": f"http://127.0.0.1:{runner.addresses[0][1]}/v1",
                "models": [{"model": "classifier"}],
            }
        ]
        from openagent_core.models.runtime import create_model_from_spec

        agent.model = create_model_from_spec("smart", providers_config=config)
        agent.model.effective_model_id = lambda sid: "inprocessfixture:classifier"
        agent.memory_db = SimpleNamespace(
            materialise_providers_config=AsyncMock(return_value=config),
            record_usage=AsyncMock(),
            db_path=None,
        )
        b = configured_learning(agent, directory, directory, env)
        try:
            local = b, agent, directory, ctx
            await turn(local, "one", "Compare campaigns", trace())
            await turn(local, "two", TEXT, trace(), output=TABLE)
            await settle(b)
            assert len(received) == 1
            assert not received[0].get("tools") and len(received[0]["messages"]) == 2
            assert await turn(
                local, "three", "Compare campaigns", trace(), output=TABLE
            )
        finally:
            b.close()
        b = configured_learning(agent, directory, directory, env)
        try:
            assert skill_impact.summary(b.workflow)[0][3:] == (1, 1, 0, 0, 0, 0)
        finally:
            b.close()
    finally:
        await runner.cleanup()


async def test_same_feedback_event_not_counted_on_two_uses(owner):
    b, a, d, c = owner
    await turn(
        owner, "seed", "Always compare campaigns in bullets", trace(), output=BULLETS
    )
    for run in ("first", "second"):
        await turn(owner, run, "Compare campaigns", trace(), output=BULLETS)
    for run in ("first", "second"):
        rec = RunRecord(run, c.session_id, c.tenant_id, "success", "digest", BULLETS)
        runtime = SimpleNamespace(get_run=AsyncMock(return_value=rec))
        assert await b.feedback(runtime, c, run, "same", "corrected") == (
            run == "first"
        )
    assert skill_impact.summary(b.workflow)[0][-1] == 1
