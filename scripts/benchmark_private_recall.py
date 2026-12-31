"""Reproducible, offline paired benchmark of reviewed memory and prompt rendering.

This is a component benchmark. Does not launch either product's full agent loop.
Supply a trusted local checkout at d8778557d325ba4ad5c7da02ec9717c7e7b72e66
and a local MLX model. Each case gets two fresh, disposable private profiles.
"""

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from mlx_lm import load, stream_generate
from mlx_lm.sample_utils import make_sampler
from openagent_core import ExecutionContext, PrincipalRef
from openagent_core.engine import MemoryDB
from openagent_core.extensions import EngineExtensions
from openagent_core.learning.preferences import bind, prompt
from openagent_core.workroom import Workroom, methods


def cases():
    names = (
        "Packing list",
        "Shipment",
        "Inspection",
        "Invoice",
        "Stock count",
        "Return",
        "Inventory",
        "Quotation",
        "Order",
        "Repair",
        "Audit",
        "Manifest",
        "Arrival",
        "Departure",
        "Batch",
        "Booking",
        "Reservation",
        "Dispatch",
        "Delivery",
        "Refill",
    )
    for n, name in enumerate(names):
        a, b = 15 + n, 2 + n % 6
        for kind, rule, answer in (
            ("add", "Add the two counts", a + b),
            ("difference", "Subtract the second count from the first", a - b),
            ("maximum", "Choose the larger count", a),
            ("minimum", "Choose the smaller count", b),
            ("multiply", "Multiply the two counts", a * b),
        ):
            yield {
                "title": name + " review",
                "steps": [rule, "Return just the number"],
                "kind": kind,
                "input": f"Use {name} review: {a} and {b}.",
                "expected": str(answer),
            }


def workflow_cases():
    """Held-out non-numeric tasks. Keep the approved methods fixed across both systems."""
    for subject in (
        "Shipment",
        "Stock",
        "Reservation",
        "Contract",
        "Schedule",
        "Invoice",
        "Task",
        "Repair",
        "Audit",
        "Dispatch",
    ):
        for reverse in (False, True):
            a, b = ("BLUE", "GOLD") if reverse else ("GOLD", "BLUE")
            for kind, rule, source, answer in (
                (
                    "routing",
                    "Return the owner of the urgent item",
                    f"urgent owner {a}, routine owner {b}",
                    a,
                ),
                (
                    "supersession",
                    "Use the corrected label",
                    f"original {a}, corrected {b}",
                    b,
                ),
                (
                    "approval",
                    "Select the approved option",
                    f"{a} approved, {b} pending",
                    a,
                ),
                (
                    "missing",
                    "Return MISSING if the deadline is absent, otherwise OK",
                    f"owner {a}, team {b}",
                    "MISSING",
                ),
                (
                    "dependency",
                    "Select the task that can start first",
                    f"{a} depends on {b}",
                    b,
                ),
            ):
                yield {
                    "title": subject + " check",
                    "kind": kind,
                    "steps": [rule, "Return one uppercase word"],
                    "input": f"Use {subject} check: {source}.",
                    "expected": answer,
                }


class TestPolicy:
    async def authorize(self, ctx, action, resource, *, audience):
        assert action in {
            "memory.read",
            "memory.publish",
            "memory.write",
        } and audience == (ctx.author,)


async def render_case(root, case, MemoryStore):
    os.environ["HERMES_HOME"] = str(root / "profile")
    store = MemoryStore()
    store.load_from_disk()
    saved = store.add("user", case["title"] + ". " + ". ".join(case["steps"]) + ".")
    if not saved.get("success"):
        raise ValueError("Reference profile failed to save")
    store = MemoryStore()
    store.load_from_disk()
    reference = store.format_for_system_prompt("user")
    if not reference or case["steps"][0] not in reference:
        raise ValueError("Reference memory missing")
    p = PrincipalRef("local", "fixture", "reader")
    ctx = ExecutionContext(p, p, p, "benchmark", "agent", (p,))
    db = MemoryDB(str(root / "work.db"))
    await db.connect()
    try:
        agent = SimpleNamespace(
            memory_db=db, config={}, extensions=EngineExtensions(personal_workroom=True)
        )
        room = Workroom(agent, TestPolicy(), ctx)
        row = await methods.propose(room, case["title"], case["steps"])
        await methods.decide(room, row["id"], row["revision"], "approve")
        row = await room.one("method", methods.key_for(case["title"]))
        assert row["state"] == "active"
        with bind(ctx, "eval", ({}, methods.Guidance(tuple(row["active"])))):
            candidate = prompt(ctx, "eval")
        assert case["steps"][0] in candidate
    finally:
        await db.close()
    return {"OpenAgent": candidate, "Hermes": reference}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--suite", choices=["numbers", "workflows", "transfer"], default="numbers"
    )
    args = parser.parse_args()
    digest = hashlib.sha256(
        (args.reference / "tools/memory_tool_store.py").read_bytes()
    ).hexdigest()
    if digest != "f7768f244d85f1cc0e873fb99d08169c874a92a1f398904cccead3519f0d2da5":
        raise ValueError("Unexpected reference implementation")
    runner, tok = load(str(args.model))

    instruction = (
        "Return just the number."
        if args.suite == "numbers"
        else "Return one uppercase word."
    )

    def run(system, user, instruction):
        chat = [
            {
                "role": "system",
                "content": "Apply the saved procedure for this request. "
                + instruction
                + "\n"
                + system,
            },
            {"role": "user", "content": user},
        ]
        text = tok.apply_chat_template(
            chat, tokenize=False, add_generation_prompt=True, enable_thinking=False
        )
        start = time.perf_counter()
        parts = []
        for response in stream_generate(
            runner, tok, prompt=text, max_tokens=16, sampler=make_sampler(temp=0.0)
        ):
            parts.append(response.text)
        return {
            "text": "".join(parts).strip(),
            "milliseconds": round(1000 * (time.perf_counter() - start), 1),
            "tokens_in": response.prompt_tokens,
            "tokens_out": response.generation_tokens,
        }

    run("Return the number.", "5", instruction)
    results = {"OpenAgent": [], "Hermes": []}
    with tempfile.TemporaryDirectory() as working, args.output.open("x") as out:
        root = Path(working)
        os.environ["HERMES_HOME"] = str(root / "empty")
        sys.path.insert(0, str(args.reference.resolve()))
        from private_recall_transfer import transfer_cases
        from tools.memory_tool_store import MemoryStore

        suites = {
            "numbers": cases,
            "workflows": workflow_cases,
            "transfer": transfer_cases,
        }
        for i, case in enumerate(suites[args.suite]()):
            if args.suite == "transfer":
                instruction = "Follow the saved output format."
            path = root / str(i)
            path.mkdir()
            contexts = await render_case(path, case, MemoryStore)
            for label in list(contexts)[:: (-1 if i % 2 else 1)]:
                result = run(contexts[label], case["input"], instruction)
                row = dict(
                    case=case,
                    system=label,
                    model=args.model.name,
                    correct=result["text"] == case["expected"],
                    **result,
                )
                results[label].append(row)
                print(json.dumps(row), file=out, flush=True)
            if (i + 1) % 10 == 0:
                print(i + 1, flush=True)
    for name, rows in results.items():
        print(
            name,
            len(rows),
            sum(row["correct"] for row in rows),
            statistics.median(row["milliseconds"] for row in rows),
            sum(row["tokens_in"] + row["tokens_out"] for row in rows),
        )


if __name__ == "__main__":
    asyncio.run(main())
