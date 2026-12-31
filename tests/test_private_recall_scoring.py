"""Offline checks for completeness and the same exact-match rule for both systems."""

import json
from pathlib import Path

import pytest


def test_transfer_pairs_are_complete_and_symmetric(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from private_recall_transfer import transfer_cases
    from score_private_recall import score

    cases = list(transfer_cases())
    assert len({c["input"] for c in cases}) == len(cases) == 100
    assert len({c["kind"] for c in cases}) == 10
    assert sum(c["expected"].isdecimal() for c in cases) == 50
    assert {c["expected"] for c in cases if c["kind"] == "presence"} == {
        "SIGNED",
        "PENDING",
    }
    rows = [
        {
            "case": case,
            "system": system,
            "model": "example",
            "correct": True,
            "text": case["expected"] + ("." if i % 2 else ""),
            "tokens_in": 1,
            "tokens_out": 1,
            "milliseconds": 0,
        }
        for i, case in enumerate(cases)
        for system in ("OpenAgent", "Hermes")
    ]
    path = tmp_path / "synthetic.jsonl"

    def run(items):
        path.write_text("".join(json.dumps(row) + "\n" for row in items))
        return score(path)

    result = run(rows)
    assert result["OpenAgent"] == result["Hermes"]
    assert result["OpenAgent"]["exact"] == 50
    for bad in (rows[1:], rows + rows[:1], rows[:-1] + [dict(rows[-1], model="other")]):
        with pytest.raises(ValueError):
            run(bad)
