"""Recompute exact results for one or more complete paired coordinator trials."""

import argparse
import json
from pathlib import Path

from private_team_cases import CASES

FINISHED = {"OpenAgent": "review", "Hermes": "done"}


def score(path, cases=CASES):
    trials = {}
    models = set()
    for line in path.read_text().splitlines():
        row = json.loads(line)
        key = row["case"], row["system"]
        if key in trials:
            raise ValueError(f"Duplicate result for {key}")
        trials[key] = row
        models.add(row["model"])
    keys = {(name, system) for name, *_ in cases for system in FINISHED}
    if set(trials) != keys or len(models) != 1:
        raise ValueError("Incomplete or unexpected pairs, or mixed models")
    report = {"model": models.pop(), "pairs": len(cases)}
    for system, final in FINISHED.items():
        stats = {
            "exact": [],
            "incorrect": [],
            "unfinished": [],
            "reads": 0,
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        }
        for name, message, files, expected in cases:
            row = trials[name, system]
            graph = [[] for _ in files] + [list(range(len(files)))]
            if (
                row["request"] != message
                or row["inputs"] != files
                or sorted(row["reads"]) != sorted(files)
                or row["graph"] != graph
                or row["expected"] != expected
                or not 1 <= len(row["calls"]) <= 17
            ):
                raise ValueError(f"Workload mismatch for {name} on {system}")
            finished = row["state"] == final
            correct = finished and row["answer"].strip() == expected
            if row["exact"] is not correct:
                raise ValueError(f"Inconsistent verdict for {name} on {system}")
            verdict = "exact" if correct else "incorrect" if finished else "unfinished"
            stats[verdict].append(name)
            stats["reads"] += len(row["reads"])
            stats["calls"] += len(row["calls"])
            for counter in ("input_tokens", "output_tokens"):
                stats[counter] += sum(call[counter] for call in row["calls"])
        report[system] = stats
    left, right = (set(report[system]["exact"]) for system in ("OpenAgent", "Hermes"))
    names = {name for name, *_ in cases}
    report["paired"] = {
        "both": sorted(left & right),
        "only_openagent": sorted(left - right),
        "only_hermes": sorted(right - left),
        "neither": sorted(names - (left | right)),
    }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trials", type=Path, nargs="+")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--original-documents",
        action="store_true",
        help="Expect only the four original document tasks",
    )
    selection.add_argument(
        "--documents",
        action="store_true",
        help="Expect the separate document transfer suite",
    )
    selection.add_argument(
        "--reading",
        action="store_true",
        help="Expect the separate prose reading stress test",
    )
    opts = parser.parse_args()
    cases = CASES
    if opts.documents:
        from private_document_cases import CASES as cases

    elif opts.reading:
        from private_reading_cases import CASES as cases

    elif opts.original_documents:
        cases = [
            case
            for case in CASES
            if case[0] in {"constraints", "timeline", "overlap", "missing"}
        ]

    reports = [score(path, cases) for path in opts.trials]
    if len({r["model"] for r in reports}) != len(reports):
        parser.error("Provide one trial per model")
    print(json.dumps(reports, indent=2))
