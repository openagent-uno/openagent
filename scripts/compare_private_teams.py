"""Paired scheduler experiment with a shared file reader, work specification and MLX worker.

Run against an installed candidate and a trusted Hermes checkout, using only
isolated synthetic data. This does not benchmark the complete products.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from openagent_core import (
    ExecutionContext,
    PrincipalRef,
    RunRequest,
    Runtime,
    RuntimeServices,
    RuntimeSettings,
)
from openagent_core.capabilities import FunctionSource, ToolDefinition
from openagent_core.engine import Agent, AgentExecutor, MemoryDB
from openagent_core.extensions import EngineExtensions
from openagent_core.learning.preferences import permits_preference_access
from openagent_core.models.base import BaseModel, ModelResponse
from openagent_core.workroom import Workroom, evidence, plans, routing
from openagent_core.workroom.methods import requires_number
from openagent_storage_sqlite import SqliteRuntimeStore
from private_team_cases import CASES


class Local(BaseModel):
    model = "private-local-mlx"

    def __init__(self, path):
        from mlx_lm import load

        self.runner, self.tokenizer = load(str(path))
        self.calls = []

    async def generate(self, messages, system, tools, session_id):
        from mlx_lm import stream_generate
        from mlx_lm.sample_utils import make_sampler

        if tools or not session_id.startswith("private-analysis-"):
            raise ValueError("Unexpected route")
        chat = [{"role": "system", "content": system}, *messages]
        ids = self.tokenizer.apply_chat_template(
            chat, tokenize=True, add_generation_prompt=True, enable_thinking=False
        )
        if hasattr(ids, "input_ids"):
            ids = ids.input_ids
        # A local Metal context is tied to one thread. Serialize only inference.
        tokens = [
            x.text
            for x in stream_generate(
                self.runner,
                self.tokenizer,
                prompt=ids,
                max_tokens=216,
                sampler=make_sampler(temp=0.0),
            )
        ]
        text = "".join(tokens).strip()
        self.calls.append(
            {
                "chat": chat,
                "text": text,
                "input_tokens": len(ids),
                "output_tokens": len(tokens),
            }
        )
        return ModelResponse(content=text)


class Policy:
    async def authorize(self, ctx, action, resource, *, audience=()):
        if resource.kind == "personal_defaults":
            return permits_preference_access(ctx, action, resource, audience=audience)
        return True


@asynccontextmanager
async def fixture(root, files, model, reads):
    user = PrincipalRef("authority", "tenant", "fixture")
    ctx = ExecutionContext(user, user, user, "private", "assistant", (user,))
    db = MemoryDB(str(root / "memory.sqlite"))
    await db.connect()
    readers = {}
    agent = Agent(
        model=model,
        memory=db,
        owns_memory=False,
        extensions=EngineExtensions(personal_workroom=True, team_reads=readers),
    )
    executor = AgentExecutor(agent)
    rt = Runtime(
        RuntimeSettings("assistant", root),
        RuntimeServices(SqliteRuntimeStore(root / "state.sqlite"), executor, Policy()),
        modules=(executor,),
    )
    for i, (name, text) in enumerate(files.items()):
        path = root / name
        path.write_text(text)

        async def read(args, context, path=path):
            if args or context.author != user:
                raise PermissionError("Invalid fixture call")
            reads.append(path.name)
            return path.read_text()

        source = FunctionSource(
            (
                ToolDefinition(
                    "read",
                    "Read a synthetic file",
                    {"type": "object", "properties": {}},
                ),
            ),
            {"read": read},
        )
        alias = f"table-{i}"
        rt.capabilities.register(
            alias, source, source, target_label="Local", network_egress="none"
        )
        readers[name] = evidence.AutomaticRead(alias, "read", source)
    await rt.start()
    try:
        yield Workroom(agent, rt, ctx)
    finally:
        await rt.close()
        await db.close()


async def automatic(room, message):
    request = RunRequest("turn", "private", "turn", message, deadline_seconds=600)
    await room.runtime.submit(request, room.ctx)
    result = await room.runtime.wait("turn", room.ctx)
    rows = await room.rows("team")
    if len(rows) != 1 or result.status != "success":
        raise RuntimeError(
            f"Unexpected automatic admission {result.status}, {len(rows)} boards"
        )
    row = rows[0]
    children = await room.runtime.services.store.children("turn")
    return {
        "answer": result.output,
        "state": row["state"],
        "graph": [t["needs"] for t in row["tasks"]],
        "runs": len(children),
        "trace": [
            {
                "state": t["state"],
                "attempts": len(t["attempts"]),
                "feedback": t["feedback"],
                "answer": t["answer"],
                "verification": t.get("verification"),
                "tools": [a["tool"] for a in t["attempts"] if a.get("tool")],
            }
            for t in row["tasks"]
        ],
    }


async def kanban(room, message, root, options):
    # Reuse the common read-only input specification. No OpenAgent runs or
    # OpenAgent delegation are admitted on this arm of the comparison.
    route = routing.select(message)
    stamps, _ = await evidence.resolve(room, route.sources)
    row = {
        "sources": route.sources,
        "title": route.goal,
        "query": route.query,
        "stamps": stamps,
    }

    def card(i, instruction, needs, role):
        return {"instruction": instruction, "needs": needs, "role": role}

    tasks, sources, _, _ = await evidence.inputs(room, row, card)
    child = await asyncio.create_subprocess_exec(
        str(options.python.absolute()),
        str(Path(__file__).with_name("hermes_board_driver.py").resolve()),
        env={
            "HOME": str(root),
            "HERMES_HOME": str(root / ".hermes"),
            "PYTHONPATH": str(options.hermes.resolve()),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": "/usr/bin:/bin",
        },
        cwd=root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )

    async def send(value):
        child.stdin.write((json.dumps(value) + "\n").encode())
        await child.stdin.drain()

    events = []
    votes = {}
    attempts = [0] * len(tasks)
    feedback = [""] * len(tasks)
    resolved = {}
    try:
        await send(tasks)
        while True:
            line = await asyncio.wait_for(child.stdout.readline(), 60)
            if not line:
                raise RuntimeError(
                    "Dispatcher stopped before recording terminal states"
                )
            if not line.startswith(b"BOARD "):
                continue
            event = json.loads(line[6:])
            if "states" in event:
                states = event["states"]
                break
            i = event["index"]
            t = tasks[i]
            numeric = requires_number(t["instruction"])
            review = event["lane"] == "review"
            data = {
                "task": t["instruction"],
                "data": sources[i],
                "previous": [] if route.query else [resolved[j] for j in t["needs"]],
                "feedback": "" if review else feedback[i],
            }
            if not all(j in resolved for j in t["needs"]):
                raise RuntimeError("Unchecked handoff")
            if review:
                role = "recalculate" if numeric else "reviewer"
                if not numeric:
                    data["candidate"] = votes[i]
            else:
                role = "specialist" if attempts[i] else t["role"]
                attempts[i] += 1
            if not route.query:
                data["source_review"] = True
            if route.query and t["needs"] and attempts[i] > 1:
                data = evidence.retry_calculation(
                    route.query, [resolved[j] for j in t["needs"]]
                )
                event["tool"] = "calculator"
            if len(events) >= 17:
                await send(["block", "Call limit"])
                continue
            value = await plans.infer(room, role, data)
            if not review:
                votes[i] = plans.numeric_delivery(value) if numeric else value
                action, payload = "review", value
            elif plans.confirms(votes[i], value) if numeric else value == "PASS":
                action, payload = "complete", votes[i]
                resolved[i] = payload
            else:
                feedback[i] = (
                    "Recalculate from checked values. Return one number."
                    if route.query
                    else value[:240]
                )
                action, payload = ("retry" if attempts[i] < 2 else "block"), feedback[i]
            events.append(dict(**event, action=action, output=value))
            await send([action, payload])
        if await asyncio.wait_for(child.wait(), 20):
            raise RuntimeError("Hermes process failure")
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    return {
        "answer": resolved.get(len(tasks) - 1, ""),
        "state": states[-1],
        "trace": events,
        "graph": [t["needs"] for t in tasks],
        "runs": len(events),
        "states": states,
    }


async def main(opts):
    cases = CASES
    if getattr(opts, "documents", False):
        from private_document_cases import CASES as cases

    elif getattr(opts, "reading", False):
        from private_reading_cases import CASES as cases

    model = Local(opts.model)
    with opts.output.open("x") as out:
        for index, (case, message, files, expected) in enumerate(cases):
            if opts.case and case not in opts.case:
                continue
            for name in (
                ["OpenAgent", "Hermes"] if index % 2 == 0 else ["Hermes", "OpenAgent"]
            ):
                reads = []
                model.calls = []
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    async with fixture(root, files, model, reads) as room:
                        async with asyncio.timeout(660):
                            result = await (
                                automatic(room, message)
                                if name == "OpenAgent"
                                else kanban(room, message, root, opts)
                            )
                if sorted(reads) != sorted(files):
                    raise RuntimeError(f"Unexpected sources {name} {case} {reads}")
                record = dict(
                    model=opts.model.name,
                    system=name,
                    case=case,
                    request=message,
                    inputs=files,
                    expected=expected,
                    exact=result["answer"].strip() == expected,
                    reads=reads,
                    calls=model.calls,
                    **result,
                )
                print(json.dumps(record, ensure_ascii=False), file=out, flush=True)
                print(
                    case,
                    name,
                    result["state"],
                    record["exact"],
                    len(model.calls),
                    flush=True,
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ["model", "hermes", "python", "output"]:
        parser.add_argument(key, type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--documents",
        action="store_true",
        help="Run the separate document transfer suite",
    )
    selection.add_argument(
        "--reading",
        action="store_true",
        help="Run the separate prose reading stress test",
    )
    parser.add_argument("--case", action="append")
    asyncio.run(main(parser.parse_args()))
