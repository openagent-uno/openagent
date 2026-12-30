"""One device broker may serve several principals using the same window ids."""

import asyncio
import json
import os
import sys

import pytest

from openagent_host_tools import CapabilityHost, HostError, HostPaths
from openagent_host_tools.local_broker import LocalBrokerServer, LocalCapabilityClient

# Like the native MCP, element references and previous text live in this process.
WINDOW_HELPER = r"""
import json, os, sys
previous = None
for line in sys.stdin:
    call = json.loads(line)
    if "id" not in call:
        continue
    if call["method"] == "initialize":
        result = {"protocolVersion": "2024-11-05", "serverInfo": {"name": "computer-control", "version": "1"}, "capabilities": {"tools": {}}}
    elif call["method"] == "tools/list":
        result = {"tools": [
            {"name": name, "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": name == "computer_observe"}}
            for name in ("computer_observe", "computer_act")
        ]}
    elif call["method"] == "tools/call":
        args = call["params"]["arguments"]
        result = {"content": [], "structuredContent": {"previous": previous, "pid": os.getpid(),
            "environment": os.getenv("FIXTURE_HOST"), "browser_port": os.getenv("OPENAGENT_CHROME_CDP_PORT")}}
        if call["params"]["name"] == "computer_observe":
            previous = args["query"]
        else:
            result["isError"] = previous is None
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": call["id"], "result": result}), flush=True)
"""


@pytest.mark.asyncio
async def test_window_references_follow_the_exact_principal_until_release(tmp_path, monkeypatch):
    script = tmp_path / "window.py"
    script.write_text(WINDOW_HELPER)
    monkeypatch.setenv("OPENAGENT_COMPUTER_CONTROL_COMMAND", json.dumps([sys.executable, str(script)]))
    environment = {"FIXTURE_HOST": "owner"}
    if "SYSTEMROOT" in os.environ:
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    host = CapabilityHost(
        builtin_names=("computer-control",), paths=HostPaths.discover(tmp_path / "user"),
        process_environment=environment, cwd=tmp_path,
    )
    owner = {"client_instance_id": "desktop", "account_id": "a", "network_id": "primary", "generation": 1}

    async def observe(principal, query):
        result = await host.call("computer-control", "computer_observe", {"window_id": 7, "query": query},
                                 principal=principal, call_id=query)
        return result.structured_content

    async def act(principal, call_id):
        return await host.call("computer-control", "computer_act",
                               {"window_id": 7, "steps": [{"action": "press", "element": 3}]},
                               principal=principal, call_id=call_id)

    await host.start()
    try:
        await host.set_consent(True)
        first = await observe(owner, "first")
        assert first["environment"] == "owner" and first["browser_port"] is None
        assert first["previous"] is None
        other = dict(owner, account_id="b")
        assert (await act(other, "unseen")).is_error
        second = await observe(other, "second")
        assert second["previous"] is None and second["pid"] != first["pid"]
        assert (await observe(dict(owner, network_id="other"), "network"))["previous"] is None
        assert (await observe(dict(owner, generation=2), "generation"))["previous"] is None
        action = await act(owner, "seen")
        assert not action.is_error and action.structured_content["previous"] == "first"
        await host.release_principal(owner)
        assert (await observe(owner, "reconnected"))["previous"] is None
        assert (await observe(other, "still-attached"))["previous"] == "second"
        await host.set_consent(False)
        await host.set_consent(True)
        assert (await observe(other, "reconsented"))["previous"] is None
    finally:
        await host.close()


@pytest.mark.skipif(os.name == "nt", reason="Unix broker socket teardown")
@pytest.mark.asyncio
async def test_disconnect_retires_all_scoped_helpers_on_one_socket(tmp_path, monkeypatch):
    script = tmp_path / "window.py"
    script.write_text(WINDOW_HELPER)
    monkeypatch.setenv("OPENAGENT_COMPUTER_CONTROL_COMMAND", json.dumps([sys.executable, str(script)]))
    paths = HostPaths.discover(tmp_path / "user")
    broker = LocalBrokerServer(paths)
    task = asyncio.create_task(broker.run())
    client = LocalCapabilityClient(paths)
    try:
        for _ in range(200):
            if broker.unix_socket_path.exists():
                break
            await asyncio.sleep(.01)
        assert broker.unix_socket_path.exists()
        await client.start()
        await client.set_consent(True)
        owner = {"client_instance_id": "desktop", "account_id": "a", "network_id": "primary"}
        for label in ("a", "b"):
            principal = dict(owner, browser_scope=label * 64)
            result = await client.call("computer-control", "computer_observe", {"window_id": 7, "query": label},
                                       principal=principal, call_id=label)
            assert result.structured_content["previous"] is None
        pool = broker.host._servers["computer-control"]
        processes = [adapter.process for adapter in pool._instances.values()]
        assert len(processes) == 2
        with pytest.raises(HostError, match="browser_scope"):
            await client.call("computer-control", "computer_observe", {"window_id": 7, "query": "invalid"},
                              principal=dict(owner, browser_scope="invalid"), call_id="invalid")
        await client.close()
        for _ in range(200):
            if all(process.returncode is not None for process in processes):
                break
            await asyncio.sleep(.01)
        assert not pool._instances and all(process.returncode is not None for process in processes)
    finally:
        await client.close()
        broker.request_stop()
        await task
