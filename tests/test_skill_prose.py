import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
import pytest
from openagent_server import skill_prose as prose
from openagent_server.procedure_learning import healthy
from test_procedure_learning import setup, owner, turn, trace
from test_skill_impact import provider, settle
from test_skill_fusion import seed, BASE, NAME, TASK

TEXT = """# Confronto
1. Parti dall'obiettivo. Se manca, chiedilo.
2. Scegli un intervallo coerente e confronta le mediane.
## Eccezioni
- Segnala i dati mancanti.
- Esempio: Nord 4, Sud 7. Spiega lo scarto."""
EDIT = f"Riscrivi skill {NAME} Inizia dall'obiettivo, aggiungi esempi e una sezione sulle eccezioni."


def state(owner):
    return prose.snapshot(owner[0].workflow, NAME)


async def prepare(owner, provider):
    seed(owner[0].workflow)
    provider.return_value.content = json.dumps({"body": TEXT})
    receipt = await turn(owner, "edit", EDIT)
    assert "activated" in str(receipt)


async def test_manual_revision_recovery_and_dedup(owner, provider):
    await prepare(owner, provider)
    f = owner[0].workflow
    assert state(owner) == (1, 1, TEXT)
    assert TEXT in (await turn(owner, "use", TASK, trace(*BASE)))[0]
    assert "r1" in str(await turn(owner, "get", "Mostra skill " + NAME))
    await turn(owner, "edit", EDIT)
    assert provider.await_count == 1
    assert not await turn(owner, "other", "Compare sales")
    assert "activated" in str(
        await turn(owner, "reset", "Ripristina skill " + NAME + " r0")
    )
    assert state(owner) == (1, 2, healthy(f, NAME)[1])
    assert TEXT not in str(await turn(owner, "old", TASK))
    assert "No change" in str(
        await turn(owner, "bad", "Restore skill " + NAME + " r99")
    )
    assert "activated" in str(
        await turn(owner, "redo", "Restore skill " + NAME + " r1")
    )
    assert state(owner) == (1, 3, TEXT)
    assert "r3 Markdown restore" in str(await turn(owner, "history", "Efficacia skill"))
    assert not f.library.db.execute("PRAGMA foreign_key_check").fetchall()


async def test_automatic_cycles(owner, provider):
    b, a, d, c = owner
    seed(b.workflow)
    for cycle in range(2):
        provider.return_value.content = json.dumps({"body": TEXT + str(cycle)})
        for i in range(3):
            assert await turn(
                owner,
                f"u{cycle}{i}",
                TASK + " private-key-123",
                trace(*BASE),
                output="private-output",
            )
            await settle(b)
            assert provider.await_count == cycle + int(i == 2)
        assert state(owner) == (1, cycle + 1, TEXT + str(cycle))
        args = provider.await_args.kwargs
        assert args["tools"] == []
        assert all(
            t not in str(args)
            for t in ("private-key-123", "private-output", "private-provider")
        )
        assert a.memory_db.record_usage.await_count == cycle + 1


@pytest.mark.parametrize(
    "data",
    [
        "",
        "skip",
        "[]",
        "null",
        '{"body":null}',
        '{"body":"a","tools":[]}',
        '{"body":false}',
        '{"body":"  "}',
        '{"body":"\\u0000"}',
        '{"body":"\\ud800"}',
        json.dumps({"body": "a" * 32001}),
    ],
)
async def test_malformed(owner, provider, data):
    seed(owner[0].workflow)
    provider.return_value.content = data
    assert "No change" in str(await turn(owner, "edit", EDIT))
    assert state(owner)[1] == 0


@pytest.mark.parametrize(
    "issue",
    ["channel", "shared", "disabled", "deferred", "wrong-owner", "denied", "retired"],
)
async def test_access(owner, provider, issue):
    b, a, d, c = owner
    seed(b.workflow)
    if issue == "channel":
        c = replace(c, ingress_id="channel:external")
    if issue == "shared":
        c = replace(c, audience=(c.author, c.author))
    if issue == "disabled":
        a.config["skills"]["review_enabled"] = False
    if issue == "deferred":
        c = replace(c, deferred=True, delegation_id="test")
    if issue == "wrong-owner":
        d.owner_handle.return_value = "other"
    if issue == "denied":
        d.authorize.return_value = False
    if issue == "retired":
        b.workflow.library.feedback(
            b.workflow.scope, b.workflow.actor, NAME, 1, "withdraw:qa", "corrected"
        )
    await turn((b, a, d, c), "attempt", EDIT)
    assert not provider.await_count
    assert not prose.edition(b.workflow, NAME, 1)


@pytest.mark.parametrize(
    "issue",
    [
        "owner",
        "config",
        "head",
        "new-request",
        "model",
        "exception",
        "concurrent",
        "withdraw",
    ],
)
async def test_revalidate(owner, provider, issue):
    b, a, d, c = owner
    f = b.workflow
    seed(f)

    async def delayed(**args):
        if issue == "owner":
            d.owner_handle.return_value = "other"
        if issue == "config":
            a.config["skills"]["review_enabled"] = False
        if issue == "head":
            seed(f, steps=["read", "compare"])
        if issue == "new-request":
            await turn(owner, "new", "hello")
        if issue == "model":
            a.model.effective_model_id.return_value = "openai:changed"
        if issue == "exception":
            raise TimeoutError
        if issue == "concurrent":
            prose.save(f, NAME, state(owner), "newer", "manual", "different")
        if issue == "withdraw":
            f.library.feedback(f.scope, f.actor, NAME, 1, "withdraw:qa", "corrected")
        return SimpleNamespace(
            content=json.dumps({"body": TEXT}),
            response_usage=SimpleNamespace(input_tokens=2, output_tokens=3),
        )

    provider.side_effect = delayed
    await turn(owner, "edit", EDIT)
    assert provider.await_count == 1
    assert not f.library.db.execute(
        "SELECT 1 FROM owner_skill_editions WHERE body=?", (TEXT,)
    ).fetchone()


async def test_channel_never_reads_prose(owner, provider):
    await prepare(owner, provider)
    b, a, d, c = owner
    channel = (b, a, d, replace(c, ingress_id="channel:external"))
    assert TEXT not in str(await turn(channel, "forward", TASK))
    assert not await turn(channel, "show", "Show skill " + NAME)
    await turn(channel, "revert", "Restore skill " + NAME + " r0")
    assert state(owner) == (1, 1, TEXT)


async def test_withdrawal(owner, provider):
    await prepare(owner, provider)
    await turn(owner, "prior", TASK, trace(*BASE))
    await turn(owner, "stop", "Stop using this procedure", trace())
    assert state(owner) is None
    assert not await turn(owner, "future", TASK)
    assert "No active" in str(
        await turn(owner, "restore", "Restore skill " + NAME + " r1")
    )


@pytest.fixture(autouse=True)
def runtime_registry(monkeypatch):
    # Inline billing uses the execution runtime's per-instance pricing registry.
    import test_procedure_learning

    monkeypatch.setattr(
        test_procedure_learning,
        "object",
        lambda: SimpleNamespace(settings=SimpleNamespace(environment={})),
        raising=False,
    )


async def test_old_session_cannot_retire_revision(owner, provider):
    await prepare(owner, provider)
    b, a, d, c = owner
    await turn(owner, "first", TASK, trace(*BASE))
    other = (b, a, d, replace(c, session_id="other"))
    provider.return_value.content = json.dumps({"body": "New procedure"})
    await turn(other, "replace", EDIT)
    await turn(owner, "stop", "Stop using this procedure", trace())
    assert state(owner) == (1, 2, "New procedure")
    from openagent_core.contracts import RunRecord
    from unittest.mock import AsyncMock

    rec = RunRecord("first", c.session_id, c.tenant_id, "success", "digest", "done")
    assert not await b.feedback(
        SimpleNamespace(get_run=AsyncMock(return_value=rec)),
        c,
        "first",
        "stale",
        "corrected",
    )
    assert state(owner) == (1, 2, "New procedure")


async def test_channel_failure_cannot_retire_revision(owner, provider):
    await prepare(owner, provider)
    b, a, d, c = owner
    channel = (b, a, d, replace(c, ingress_id="channel:external"))
    await turn(channel, "failure", TASK, trace("!read"), "failed")
    await turn(
        channel,
        "style",
        "Always compare campaigns in bullets",
        trace(),
        output="- a\n- b",
    )
    assert state(owner) == (1, 1, TEXT)


async def test_reset_restores_scoring(owner, provider):
    await prepare(owner, provider)
    f = owner[0].workflow
    await turn(owner, "undo", "Restore skill " + NAME + " r0")
    assert (await turn(owner, "again", TASK, trace(*BASE))) == [healthy(f, NAME)[1]]
    assert f.library.db.execute(
        "SELECT outcome FROM owner_skill_results WHERE ref='again'"
    ).fetchone() == ("matched",)
    from openagent_server.skill_fusion import member

    assert member(f, NAME) == healthy(f, NAME)


async def test_fallback_inspect_and_restore(owner, provider):
    await prepare(owner, provider)
    f = owner[0].workflow
    seed(f, steps=["read", "compare"])
    f.library.feedback(f.scope, f.actor, NAME, 2, "bad", "failed")
    assert TEXT in str((await turn(owner, "prior", TASK))[0])
    assert "r1" in str(await turn(owner, "inspect", "Show skill " + NAME))
    await turn(owner, "undo", "Restore skill " + NAME + " r0")
    assert state(owner) == (1, 2, healthy(f, NAME)[1])
