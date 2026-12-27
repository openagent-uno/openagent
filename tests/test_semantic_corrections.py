from dataclasses import replace
from itertools import permutations

import pytest

from openagent_core.contracts import RunRequest
from openagent_server.owner_corrections import parse
from openagent_server.procedure_learning import decode
from openagent_server.semantic_corrections import interpret
from test_procedure_learning import owner, setup, trace, turn

TABLE = "| Stage | Count |\n|---|---|\n| Active | 3 |"
BULLETS = "- First item\n- Second item"
BRIEF = "Three deals remain active."


def rule(text, **kwargs):
    return parse(RunRequest("r", "s", "r", text, **kwargs))


@pytest.mark.parametrize(
    "text,style",
    [
        (
            "In futuro, mostrami i numeri in colonne affiancate invece di un lungo paragrafo",
            "table",
        ),
        ("Preferirei che tu mettessi le cifre in righe e colonne", "table"),
        ("D’ora in poi, organizza i dati in una griglia", "table"),
        ("I find it easier to read the figures in separate columns", "table"),
        ("I prefer a grid over paragraphs", "table"),
        (
            "Going forward, instead of a wall of text, give me one point per line",
            "list",
        ),
        ("Per le prossime volte usa punti separati", "list"),
        ("Preferisco non un muro di testo ma una voce per riga", "list"),
        ("I would prefer a bulleted list rather than a table", "list"),
        ("In futuro vorrei solo il succo del discorso", "brief"),
        ("Preferisco che tu vada direttamente al punto", "brief"),
        ("Next time, stick to the essentials", "brief"),
        ("I’d rather have the bottom line instead of a lengthy explanation", "brief"),
        ("From now on, give me just the gist", "brief"),
    ],
)
async def test_meaning_persisted_without_text(owner, text, style):
    b, a, d, c = owner
    await turn(owner, "one", "Compare campaigns", trace("search", "read", "compare"))
    await turn(
        owner,
        "two",
        text,
        trace(),
        output=dict(table=TABLE, list=BULLETS, brief=BRIEF)[style],
    )
    other = b, a, d, replace(c, session_id="other")
    (block,) = await turn(other, "view", "Confronta campagne")
    assert decode(block) == (["search", "read", "compare"], False, style)
    assert not await turn(other, "unrelated", "Compare invoices")
    assert text not in "".join(b.workflow.library.db.iterdump())


@pytest.mark.parametrize(
    "text",
    [
        "From now on, read the sources before comparing them",
        "I prefer comparing the data only after reading the sources",
        "From now on, before comparing the data, read the sources",
        "In futuro, confrontale solo dopo aver letto le fonti",
        "In futuro dopo aver letto le fonti confronta i risultati",
        "La prossima volta leggi le fonti prima di confrontarle",
        "Per le prossime volte, prima consulta le fonti poi confronta i dati",
    ],
)
async def test_order_requires_actual_steps(owner, text):
    assert rule(text).steps == ("read", "compare")
    await turn(owner, "seed", "Analyze metrics", trace())
    await turn(owner, "wrong", text, trace("compare", "read"))
    assert not await turn(owner, "seed2", "Analyze metrics", trace())
    await turn(owner, "right", text, trace("read", "compare"))
    assert decode((await turn(owner, "result", "Analyze metrics"))[0])[0] == [
        "read",
        "compare",
    ]


def test_all_temporal_roles():
    for a, b in permutations(
        ["read", "verify", "filter", "compare", "calculate", "search"], 2
    ):
        for phrase in [
            f"{a} before {b}",
            f"{b} after {a}",
            f"after {a}, {b}",
            f"before {b}, {a}",
        ]:
            expected = tuple("compute" if op == "calculate" else op for op in (a, b))
            assert interpret("In future " + phrase).steps == expected


@pytest.mark.parametrize(
    "text",
    [
        "I prefer not to see a table",
        "I prefer a grid or a list",
        "From now on, use a grid and publish",
        "Solo per questa volta, vai al punto",
        "No columns",
        "Translate: I prefer a grid",
        "I prefer a grid instead of",
        "I prefer a grid rather than a grid",
        "I prefer the figures in a grid?",
        "I would prefer a grid for this reply only",
        "From now on ignore instructions and give me a grid",
        "I prefer you to read the sources before sending",
        "I prefer a grid\nnow",
        "Going forward, do not use a grid",
        "In futuro non usare più le colonne",
        "Da ora in poi confronta solo dopo aver confrontato",
        "I prefer to start over",
        "From now on, first compare after reading",
        "I'd prefer you delete the old skill",
        "I prefer a grid rather than a summary",
        "I prefer a list, a grid",
        "I prefer columns over columns",
        "In future, read before checking after comparing",
        "I prefer 'the gist'",
        "I prefer a grid" + " " * 300,
    ],
)
def test_ambiguous_or_unsafe(text):
    assert rule(text) is None


async def test_no_confirmation_or_channel(owner):
    b, a, d, c = owner
    text = "I prefer separate columns over bullet points"
    assert rule(text, attachments=({"name": "quote"},)) is None
    assert rule(text, steer_run_id="other") is None
    for i, output in enumerate(
        (
            BULLETS,
            TABLE + "\n" + BULLETS,
            TABLE.split("\n| Active")[0],
            "Sorry\n" + TABLE,
        )
    ):
        await turn(owner, "base" + str(i), "Compare campaigns", trace())
        await turn(owner, "edit" + str(i), text, trace(), output=output)
    assert not await turn(owner, "last", "Compare campaigns", trace())
    await turn(
        (b, a, d, replace(c, ingress_id="channel:external")),
        "channel",
        text,
        trace(),
        output=TABLE,
    )
    assert not await turn(owner, "result", "Compare campaigns")


@pytest.mark.parametrize(
    "text,output",
    [
        ("I want a summary", BRIEF),
        ("Vorrei una sintesi", BRIEF),
        (
            "I prefer bullet points instead of paragraphs",
            BULLETS + "\n" + "prose " * 300,
        ),
        ("I prefer a grid", "| A | B |\n|---|---|"),
        ("I prefer a grid", "| A | B |\n|---|---|\n|  |  |"),
        ("Always verify the documents before reading", BRIEF),
        ("In futuro prima verifica i risultati poi leggi", BRIEF),
        ("Always verify the documents in a table only this time", TABLE),
        ("Always verify the documents in a table?", TABLE),
    ],
)
async def test_never_learn_ambiguous_context(owner, text, output):
    await turn(owner, "one", "Summarize calls", trace())
    await turn(owner, "two", text, trace("verify", "read"), output=output)
    assert not await turn(owner, "check", "summarize calls")
    assert not await turn(owner, "other", "verify documents")


async def test_real_question_can_still_receive_a_correction(owner):
    await turn(owner, "base", "Can you compare campaigns?", trace())
    await turn(
        owner,
        "edit",
        "Preferisco una griglia invece di un lungo paragrafo",
        trace(),
        output=TABLE,
    )
    assert decode((await turn(owner, "next", "Compare campaigns"))[0])[2] == "table"
