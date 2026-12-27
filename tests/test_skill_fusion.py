import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
import pytest
from openagent_server import skill_fusion as fusion, skill_care
from openagent_server.procedure_learning import healthy, render, decode
from test_procedure_learning import owner, setup, turn, trace
from test_skill_impact import provider, settle
from test_skill_care import NAME, TASK, samples
from test_semantic_corrections import TABLE

B = "procedure-compare-sales"
BASE = ["search", "compare"]
NEW = ["search", "read", "compare"]


def seed(f, name=NAME, steps=BASE, style=None, recover=False, source="auto:fixture"):
    lib = f.library
    key = lib.submit(
        f.scope,
        f.actor,
        name,
        render(steps, recover, style),
        source,
        expected=lib._head(f.scope, name),
    )
    return lib.decide(f.scope, f.actor, key, accept=True)


def evidence(f, steps=NEW):
    samples(f, "n" * 8 + "yy")
    with f.library._write(f.scope, f.actor, "feedback"):
        f.library.db.executemany(
            "INSERT INTO owner_skill_routes VALUES(?,?,?)",
            [(f.scope, "r" + str(i), ",".join(steps)) for i in range(8)],
        )


async def test_real_learning_rewrite(owner):
    f = owner[0].workflow
    await turn(owner, "first", TASK, trace("search", "!compare", "compare"))
    assert decode(healthy(f, NAME)[1]) == (BASE, True, None)
    for i in range(10):
        assert await turn(owner, str(i), TASK, trace(*(NEW if i < 8 else BASE)))
    with f.library._write(f.scope, f.actor, "feedback"):
        f.library.db.execute(
            "UPDATE review_uses SET created=created-90000 WHERE ref='0'"
        )
    out = await turn(owner, "after", TASK)
    assert decode(out[0]) == (NEW, True, None)
    assert healthy(f, NAME)[0] == 2
    assert "rewritten from v1" in str(await turn(owner, "metrics", "Efficacia skill"))
    assert f.library.read(f.scope, f.actor, NAME, 1)
    f.library.feedback(f.scope, f.actor, NAME, 2, "bad", "corrected")
    assert healthy(f, NAME) is None


@pytest.mark.parametrize(
    "route,ok",
    [
        (NEW, True),
        (["search", "compare", "verify"], True),
        (["filter", *BASE], True),
        (["search", "list", "compare"], False),
        (["read", "compare"], False),
        (["compare", "read", "search"], False),
        (["search", "read", "read", "compare"], False),
        (["search", "execute", "compare"], False),
        (["search", "read", "compare", "verify"], False),
    ],
)
def test_only_evidenced_additions(owner, route, ok):
    f = owner[0].workflow
    seed(f, style="table")
    evidence(f, route)
    for _ in range(2):
        skill_care.maintain(f, NAME)
    assert f.library.read(f.scope, f.actor, NAME)[0] == 1 + int(ok)
    if ok:
        assert decode(healthy(f, NAME)[1]) == (route, False, "table")
    else:
        assert not healthy(f, NAME)


@pytest.mark.parametrize("source", ["rewrite:1", "legacy", "owner:fixture"])
def test_no_chains_or_owner_changes(owner, source):
    f = owner[0].workflow
    seed(f, source=source)
    evidence(f)
    skill_care.maintain(f, NAME)
    assert f.library.read(f.scope, f.actor, NAME)[0] == 1


@pytest.mark.parametrize("reason", ["recovered", "wrongformat", "temporary", "channel"])
async def test_weak_evidence(owner, reason):
    b, a, d, c = owner
    f = b.workflow
    seed(f, style="table")
    if reason == "channel":
        owner = (b, a, d, replace(c, ingress_id="channel:test"))
    await turn(
        owner,
        "one",
        TASK + (" today" if reason == "temporary" else ""),
        trace(*(["!search", *NEW] if reason == "recovered" else NEW)),
        output="plain" if reason == "wrongformat" else TABLE,
    )
    assert not f.library.db.execute("SELECT * FROM owner_skill_routes").fetchall()


def pair(f):
    seed(f, style="table")
    seed(f, B, NEW, "brief", True)
    samples(f, "yyy")
    samples(f, "yyy", name=B, prefix="s")


def decisions(f):
    return f.library.db.execute(
        "SELECT recipe FROM owner_skill_pairs WHERE scope=?", (f.scope,)
    ).fetchall()


@pytest.mark.parametrize(
    "answer", ["merge", "skip", "merge!", "merge\nwrite", "", None]
)
async def test_model_and_roundtrip(owner, provider, answer):
    b, a, d, c = owner
    f = b.workflow
    pair(f)
    provider.return_value.content = answer
    await turn(
        owner, "current", TASK + " privateCustomerXYZ", trace(*BASE), output=TABLE
    )
    await settle(b)
    assert provider.await_count == 1
    args = provider.await_args.kwargs
    assert args["tools"] == [] and "privateCustomerXYZ" not in str(args)
    assert "procedure-compare-sales" in str(args)
    if answer == "merge":
        ((data,),) = decisions(f)
        assert json.loads(data)[0] == BASE
        assert decode((await turn(owner, "other", "Compare sales"))[0]) == (
            NEW,
            True,
            "brief",
        )
        assert decode((await turn(owner, "same", TASK))[0]) == (BASE, False, "table")
        assert "merged into" in str(await turn(owner, "m", "Efficacia skill"))
        f.library.feedback(f.scope, f.actor, B, 1, "withdraw:2", "corrected")
        assert not await turn(owner, "off", "Compare sales")
        assert decode((await turn(owner, "kept", TASK))[0]) == (BASE, False, "table")
    elif answer == "skip":
        assert decisions(f) == [(None,)]
    else:
        assert not decisions(f)


@pytest.mark.parametrize(
    "issue", ["owner", "disabled", "peer", "newturn", "cancel", "timeout"]
)
async def test_midflight(owner, provider, issue):
    b, a, d, c = owner
    f = b.workflow
    pair(f)

    async def delayed(**args):
        if issue == "owner":
            d.owner_handle.return_value = "other"
        if issue == "disabled":
            a.config["skills"]["review_enabled"] = False
        if issue == "peer":
            f.library.feedback(f.scope, f.actor, B, 1, "refused", "corrected")
        if issue == "newturn":
            await turn(owner, "later", "hello")
        if issue == "cancel":
            raise asyncio.CancelledError
        if issue == "timeout":
            raise TimeoutError
        return SimpleNamespace(
            content="merge",
            response_usage=SimpleNamespace(input_tokens=2, output_tokens=1),
        )

    provider.side_effect = delayed
    await turn(owner, "r", TASK, trace(*BASE), output=TABLE)
    await asyncio.gather(*b.reviews, return_exceptions=True)
    assert provider.await_count == 1
    assert not decisions(f)


@pytest.mark.parametrize(
    "right",
    [
        ["read", "compare"],
        ["compare", "search"],
        ["read", "search", "verify", "compare"],
    ],
)
def test_unrelated_or_conflicting(right):
    assert not fusion.recipe(render(BASE, False, None), render(right, False, None))


@pytest.mark.parametrize("shift", [-100, 100])
def test_clock_skew(owner, shift):
    f = owner[0].workflow
    pair(f)
    with f.library._write(f.scope, f.actor, "feedback"):
        f.library.db.execute(
            "UPDATE review_uses SET created=created+? WHERE name=?", (shift * 86400, B)
        )
    assert fusion.proposal(f, NAME) is None


async def test_replay_failure_keeps_pause_and_does_not_break_owner_request(
    owner, monkeypatch
):
    f = owner[0].workflow
    seed(f)
    evidence(f)

    def broken(*args, **kwargs):
        raise ValueError("unavailable")

    monkeypatch.setattr(f, "evaluate", broken)
    assert not await turn(owner, "check", TASK)
    assert not healthy(f, NAME)
    assert not f.library.pending(f.scope, f.actor)
