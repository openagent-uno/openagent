"""Make incomplete trials and optimistic self-scoring fail closed."""

import json
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("suite", "length"), [("default", 10), ("documents", 16), ("reading", 8)]
)
def test_private_team_score(tmp_path, monkeypatch, suite, length):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from private_document_cases import CASES as TRANSFER
    from private_reading_cases import CASES as READING
    from score_private_teams import CASES, FINISHED, score

    cases = {"default": CASES, "documents": TRANSFER, "reading": READING}[suite]

    path = tmp_path / "pairs.jsonl"
    rows = [
        {
            "model": "local",
            "system": system,
            "case": name,
            "request": message,
            "inputs": files,
            "expected": expected,
            "reads": list(files),
            "answer": expected,
            "exact": True,
            "state": state,
            "graph": [[] for _ in files] + [list(range(len(files)))],
            "calls": [{"input_tokens": 42, "output_tokens": 2}],
        }
        for name, message, files, expected in cases
        for system, state in FINISHED.items()
    ]

    def check(items):
        path.write_text("".join(json.dumps(item) + "\n" for item in items))
        return score(path, cases)

    rows[0].update(state="blocked", answer="", exact=False)
    rows[1].update(answer="other", exact=False)
    result = check(rows)
    assert (
        result["OpenAgent"]["unfinished"]
        == result["Hermes"]["incorrect"]
        == [cases[0][0]]
    )
    assert result["pairs"] == length
    with pytest.raises(ValueError):
        score(path, CASES if suite != "default" else TRANSFER)
    assert result["paired"]["neither"] == [cases[0][0]]
    assert len(result["paired"]["both"]) == len(cases) - 1
    rows[2].update(answer="other", exact=False)
    rows[5].update(answer="other", exact=False)
    paired = check(rows)["paired"]
    assert paired["only_hermes"] == [cases[1][0]]
    assert paired["only_openagent"] == [cases[2][0]]
    for invalid in [rows[:-1], rows + [rows[0]]]:
        with pytest.raises(ValueError):
            check(invalid)
    for change in (
        {"model": "other"},
        {"expected": "wrong"},
        {"reads": []},
        {"exact": True},
        {"graph": []},
        {"calls": rows[0]["calls"] * 18},
    ):
        with pytest.raises(ValueError):
            check([dict(rows[0], **change), *rows[1:]])
