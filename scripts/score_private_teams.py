"""Recompute exact results for one or more complete paired coordinator trials."""

import argparse
import json
from pathlib import Path

from private_team_cases import CASES

FINISHED = {"OpenAgent": "review", "Hermes": "done"}


def score(path):
    trials = {}
    models = set()
    for line in path.read_text().splitlines():
        row = json.loads(line)
        key = row["case"], row["system"]
        if key in trials:
            raise ValueError(f"Duplicate result for {key}")
        trials[key] = row
        models.add(row["model"])
    keys = {(name, system) for name, *_ in CASES for system in FINISHED}
    if set(trials) != keys or len(models) != 1:
        raise ValueError("Incomplete or unexpected pairs, or mixed models")
    report = {"model": models.pop(), "pairs": len(CASES)}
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
        for name, message, files, expected in CASES:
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
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trials", type=Path, nargs="+")
    reports = [score(path) for path in parser.parse_args().trials]
    if len({r["model"] for r in reports}) != len(reports):
        parser.error("Provide one trial per model")
    print(json.dumps(reports, indent=2))
