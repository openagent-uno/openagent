"""One card for each call, whichever way the model names the tool."""
import json
from types import SimpleNamespace

import pytest

from openagent_server.runtime_service import NativeRuntimeService


def shown(name, call, **extra):
    return SimpleNamespace(kind="run.status", run_id="run", payload={"text": json.dumps(
        {"tool_name": name, "tool_call_id": call, "tool_args": {"command": "ls"}, "result": None, **extra})})


def ran(kind, call, provider, **extra):
    return SimpleNamespace(kind=kind, run_id="run", payload={
        "call_id": call, "arguments": {"command": "ls"}, **extra,
        "binding": {"name": "shell_exec", "source_id": "shell", "tool_ref": "r1", "provider_call_id": provider}})


async def cards(events):
    frames = []

    async def status(text):
        frames.append(json.loads(text))

    async def events_page(*_, **__):
        return SimpleNamespace(cursor=len(events), events=events, has_more=False)

    async def get_run(*_):
        return SimpleNamespace(terminal=True, status="success", output="Done")

    service = SimpleNamespace(runtime=SimpleNamespace(events_page=events_page, get_run=get_run))
    events = [*events, SimpleNamespace(kind="run.stream", run_id="run", payload={"kind": "done", "text": "Done"})]
    prepared = SimpleNamespace(request=SimpleNamespace(run_id="run"), context=None, on_child=None, cancel_on_detach=False)
    async for _ in NativeRuntimeService.observe_run(service, prepared, on_status=status):
        pass
    return {frame["tool_call_id"]: frame for frame in frames}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["shell_exec", "shell/shell_exec"])
@pytest.mark.parametrize("late", [False, True])
async def test_a_tool_called_by_its_own_name_has_one_card(name, late):
    start, *rest = [ran("tool.invoking", "c1", "p1"), ran("tool.completed", "c1", "p1", status="success", result="a.txt")]
    first = [start, shown(name, "p1")] if late else [shown(name, "p1"), start]
    found = await cards([*first, *rest, shown(name, "p1", result="text for the model")])
    assert len(found) == 1
    card, = found.values()
    assert (card["tool_name"], card["tool_server"], card["result"]) == ("shell_exec", "shell", '"a.txt"')


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway", ["tool_search_call_tool", "tool_search_call_named_tool"])
async def test_the_gateway_itself_has_no_card(gateway):
    found = await cards([shown(gateway, "p1"), ran("tool.invoking", "c1", "p1"),
                         ran("tool.completed", "c1", "p1", status="success", result="a.txt"), shown(gateway, "p1", result="x")])
    assert list(found) == ["c1"]


@pytest.mark.asyncio
async def test_a_script_keeps_its_card_next_to_the_calls_it_makes():
    found = await cards([shown("run_code", "p1"), *[event for n in "12" for event in (
        ran("tool.invoking", f"c{n}", "p1"), ran("tool.completed", f"c{n}", "p1", status="success", result=n))],
        shown("run_code", "p1", result="ok")])
    assert {call: card["result"] for call, card in found.items()} == {"p1": "ok", "c1": '"1"', "c2": '"2"'}


@pytest.mark.asyncio
async def test_a_call_that_never_reached_the_tool_shows_its_error():
    found = await cards([shown("shell_exec", "p1"), shown("shell_exec", "p1", result="Denied", tool_call_error=True)])
    assert found["p1"]["tool_call_error"] and found["p1"]["result"] == "Denied"
