"""Make incomplete trials and optimistic self-scoring fail closed."""

import json
from pathlib import Path

import pytest


def test_private_team_score(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from score_private_teams import CASES, FINISHED, score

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
        for name, message, files, expected in CASES
        for system, state in FINISHED.items()
    ]

    def check(items):
        path.write_text("".join(json.dumps(item) + "\n" for item in items))
        return score(path)

    rows[0].update(state="blocked", answer="", exact=False)
    rows[1].update(answer="other", exact=False)
    result = check(rows)
    assert (
        result["OpenAgent"]["unfinished"]
        == result["Hermes"]["incorrect"]
        == [CASES[0][0]]
    )
    assert result["pairs"] == 10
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
