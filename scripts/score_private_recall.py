"""Score complete paired runs. Reject missing pairs, case drift and mixed models."""

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path

from openagent_core.workroom.plans import numeric_delivery


def score(path):
    groups = defaultdict(dict)
    expected_systems = {"OpenAgent", "Hermes"}
    models = set()
    for line in path.read_text().splitlines():
        row = json.loads(line)
        case = row["case"]
        key = json.dumps(case, sort_keys=True)
        models.add(row["model"])
        if row["system"] in groups[key] or row["system"] not in expected_systems:
            raise ValueError(f"{path.name} duplicate or unknown system")
        groups[key][row["system"]] = row
    if (
        len(groups) != 100
        or len(models) != 1
        or any(set(p) != expected_systems for p in groups.values())
    ):
        raise ValueError(f"{path.name} incomplete benchmark or mixed models")
    result = {"model": models.pop(), "pairs": len(groups)}
    for system in sorted(expected_systems):
        rows = [p[system] for p in groups.values()]
        exact, normalized = 0, 0
        categories = defaultdict(int)
        for row in rows:
            text = row["text"].strip()
            case = row["case"]
            correct = text == case["expected"]
            exact += correct
            categories[case["kind"]] += correct
            # Identical secondary scoring for both. Accept a checked equation
            # with a unique result and inconsequential case or punctuation.
            relaxed = numeric_delivery(text).removesuffix(".").casefold()
            normalized += relaxed == case["expected"].casefold()
        result[system] = {
            "exact": exact,
            "normalized": normalized,
            "exact_by_kind": dict(categories),
            "input_tokens": sum(r["tokens_in"] for r in rows),
            "output_tokens": sum(r["tokens_out"] for r in rows),
            "median_ms": round(statistics.median(r["milliseconds"] for r in rows), 2),
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args()
    print(
        json.dumps(
            {file.name: score(file) for file in args.files}, indent=2, sort_keys=True
        )
    )
