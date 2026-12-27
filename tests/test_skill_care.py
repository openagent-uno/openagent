import time
from dataclasses import replace
import pytest
from openagent_server import skill_care as care
from openagent_server.procedure_learning import healthy, render
from test_procedure_learning import setup, owner, turn, trace
from test_semantic_corrections import TABLE

NAME = "procedure-compare-campaigns"
TASK = "Compare campaigns"
STYLE = "Always compare campaigns in a table"


def version(flow, style="table", name=NAME):
    lib = flow.library
    args = flow.scope, flow.actor
    key = lib.submit(
        *args,
        name,
        render([], False, style),
        "fixture",
        expected=lib._head(flow.scope, name),
    )
    return lib.decide(*args, key, accept=True)


def samples(flow, outs, span=care.DAY * 2, now=None, ver=1, name=NAME, prefix="r"):
    now = now or time.time()
    db = flow.library.db
    for i, status in enumerate(outs):
        ref = prefix + str(i)
        flow.record_use(name, ver, ref)
        with flow.library._write(flow.scope, flow.actor, "feedback"):
            db.execute(
                "UPDATE review_uses SET created=? WHERE scope=? AND ref=?",
                (now - i * span / (len(outs) - 1), flow.scope, ref),
            )
            db.execute(
                "INSERT INTO owner_skill_results VALUES(?,?,?,?)",
                (
                    flow.scope,
                    ref,
                    {
                        "y": "matched",
                        "n": "missed",
                        "e": "error",
                        "u": "unscored",
                        "c": "missed",
                    }[status],
                    int(status == "c"),
                ),
            )
            db.execute("INSERT INTO owner_skill_samples VALUES(?,?)", (flow.scope, ref))


@pytest.mark.parametrize(
    "outs,span,age,pause",
    [
        ("n" * 9, 2, 0, False),
        ("n" * 10, 0.99, 0, False),
        ("n" * 10, 1, 0, True),
        ("n" * 10, 2, 29, False),
        ("n" * 7 + "yyy", 2, 0, False),
        ("n" * 8 + "yy", 2, 0, True),
        ("y" * 3 + "n" * 15, 4, 0, False),
        ("n" * 9 + "ceu", 2, 0, False),
        ("n" * 10, 2, -3, False),
        ("n" * 10, 2, 28, True),
    ],
)
def test_window(owner, outs, span, age, pause):
    flow = owner[0].workflow
    version(flow)
    now = time.time()
    samples(flow, outs, span * care.DAY, now - age * care.DAY)
    for _ in range(2):
        care.maintain(flow, NAME, now)
    assert (healthy(flow, NAME) is None) == pause
    assert len(care.history(flow)) == int(pause)
    assert flow.library.read(flow.scope, flow.actor, NAME)[0] == 1
    assert not flow.library.db.execute("PRAGMA foreign_key_check").fetchall()


async def test_real_turns_pause_no_implicit_revival_then_explicit(owner):
    flow = owner[0].workflow
    await turn(owner, "learn", STYLE, trace(), output=TABLE)
    assert healthy(flow, NAME)
    for i in range(10):
        assert await turn(
            owner, str(i), TASK, trace(), output=TABLE if i < 2 else "plain"
        )
    with flow.library._write(flow.scope, flow.actor, "feedback"):
        flow.library.db.execute(
            "UPDATE review_uses SET created=created-90000 WHERE ref='0'"
        )
    assert not await turn(owner, "paused", TASK, trace("search", "read", "compare"))
    assert not await turn(owner, "still", TASK)
    assert "paused (8/10 missed)" in str(await turn(owner, "report", "Efficacia skill"))
    await turn(owner, "again", STYLE, trace(), output=TABLE)
    assert healthy(flow, NAME)[0] == 2
    assert await turn(owner, "back", TASK)


@pytest.mark.parametrize("suffix", [" this time", " oggi", "?", " for now"])
async def test_one_off_does_not_count(owner, suffix):
    flow = owner[0].workflow
    version(flow)
    assert await turn(owner, "one", TASK + suffix, trace())
    assert not flow.library.db.execute("SELECT * FROM owner_skill_samples").fetchall()


def test_consolidation_no_bad_fallback(owner):
    f = owner[0].workflow
    version(f)
    version(f, "brief")
    version(f)
    care.maintain(f, NAME)
    assert care.history(f) == [NAME + " v1 duplicate of v3"]
    assert healthy(f, NAME)[0] == 3
    for i in [3, 2]:
        f.library.feedback(f.scope, f.actor, NAME, i, str(i), "corrected")
    assert healthy(f, NAME) is None
    assert f.library.read(f.scope, f.actor, NAME, 1)


def test_previous_version_never_leaks_after_pause(owner):
    f = owner[0].workflow
    version(f, "brief")
    version(f)
    samples(f, "n" * 10, ver=2)
    care.maintain(f, NAME)
    assert not healthy(f, NAME)
    assert len(care.history(f)) == 1


@pytest.mark.parametrize(
    "change", ["version", "name", "owner", "withdraw", "restored", "unknown", "denied"]
)
def test_scope_and_controls(owner, change):
    f = owner[0].workflow
    lib = f.library
    name = "report" if change == "unknown" else NAME
    version(f, name=name)
    samples(f, "n" * 10, name=name)
    if change == "owner":
        from openagent_core.review_workflow import ReviewWorkflow

        other = ReviewWorkflow(lib, "other", f.actor)
        with pytest.raises(PermissionError):
            care.maintain(other, name)
    elif change == "name":
        care.maintain(f, "procedure-compare-sales")
    elif change == "denied":
        old = lib.authorize
        lib.authorize = lambda s, a, op: op != "activate"
        with pytest.raises(PermissionError):
            care.maintain(f, name)
        lib.authorize = old
    else:
        if change == "withdraw":
            lib.feedback(f.scope, f.actor, name, 1, "withdraw:1", "corrected")
        if change in ("version", "restored"):
            version(f, "brief")
        if change == "restored":
            lib.restore(f.scope, f.actor, name, 1, expected=2)
            samples(f, "n" * 10, ver=3, prefix="s")
        care.maintain(f, name)
    assert not care.history(f)


async def test_channel_does_not_trigger(owner):
    b, a, d, c = owner
    f = b.workflow
    version(f)
    samples(f, "n" * 10)
    await turn(
        (b, a, d, replace(c, ingress_id="channel:test")), "channel", TASK, trace()
    )
    assert not care.history(f)
    assert not f.library.db.execute(
        "SELECT * FROM owner_skill_samples WHERE ref='channel'"
    ).fetchall()


async def test_channel_cannot_reactivate_paused_preference(owner):
    b, a, d, c = owner
    f = b.workflow
    version(f)
    samples(f, "n" * 10)
    care.maintain(f, NAME)
    await turn(
        (b, a, d, replace(c, ingress_id="channel:test")),
        "external",
        STYLE,
        trace(),
        output=TABLE,
    )
    assert not healthy(f, NAME)
    assert f.library.read(f.scope, f.actor, NAME)[0] == 1


def test_retired_before_first_consolidation(owner):
    f = owner[0].workflow
    version(f)
    version(f, "brief")
    version(f)
    for i in [3, 2]:
        f.library.feedback(f.scope, f.actor, NAME, i, str(i), "corrected")
    assert healthy(f, NAME) is None
    care.maintain(f, NAME)
    assert healthy(f, NAME) is None
