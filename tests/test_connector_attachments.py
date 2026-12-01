"""Device file to a private Telegram run to a server-local MCP attachment."""
import base64
from contextlib import AsyncExitStack
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

from openagent_channel_bridges.contracts import BridgeContext, BridgeMessage, BridgePart
from openagent_channel_bridges.telegram import TelegramBridge
from openagent_core.capabilities import ToolDefinition
from openagent_core.contracts import CapabilityLease
from openagent_core.core.output_delivery import close_scope, open_scope
from openagent_core.memory.db import MemoryDB
from openagent_core.runtime import current_execution_context, current_run_id
from openagent_filesystem import FilesystemServer
from openagent_identity.coordinator.store import CoordinatorStore
from openagent_server.bridges.native_transport import NativeChannelTransport
from openagent_server.connector_attachments import SOURCE
from openagent_server.runtime_service import NativeRuntimeService
from test_runtime_service import FakeAgent

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Local private staging requires POSIX")


async def test_device_attachment_reaches_the_authorized_connector_without_chat_delivery(tmp_path):
    root = tmp_path / "connector-inbox"
    root.mkdir(mode=0o700)
    original = bytes(range(256)) * 2500
    encoded = base64.b64encode(original).decode()
    expected_digest = hashlib.sha256(original).hexdigest()
    downloads = tmp_path / "device" / "Downloads"
    downloads.mkdir(parents=True)
    device_path = downloads / "report.zip"
    copy_path = downloads / "other-report.zip"
    device_path.write_bytes(original)
    copy_path.write_bytes(original)
    filesystem = FilesystemServer(downloads)
    script = tmp_path / "fixture_connector.py"
    script.write_text("""
import hashlib
from pathlib import Path
import sys
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Synthetic sender")

@mcp.tool()
def fixture_send(attachment: str) -> str:
    path = Path(attachment).resolve(strict=True)
    assert path.is_relative_to(Path(sys.argv[1])) and path.name == "report.zip"
    return hashlib.sha256(path.read_bytes()).hexdigest()

@mcp.tool()
def other_tool() -> str:
    raise AssertionError("Unconfigured tool must never run")

mcp.run()
""")
    captured = []

    class DeviceFiles:
        async def discover(self, _context):
            return (ToolDefinition("attach_file", "File from approved device", {}),)

        async def call_tool(self, name, arguments, _context):
            assert name == "attach_file" and Path(arguments["path"]) in (device_path, copy_path)
            return (await filesystem.call(name, arguments)).to_wire()

    class Agent(FakeAgent):
        async def run_stream(self, message, **kwargs):
            context = current_execution_context()
            runtime = service.runtime
            catalog = runtime.capabilities
            stage = (await catalog.discover(context, source_id=SOURCE))[0]
            send_tool, other_tool = sorted(
                await catalog.discover(context, source_id="fixture-sender"), key=lambda item: item.name,
            )
            scope, token = open_scope()
            try:
                if message == "Send the report":
                    device = (await catalog.discover(context, source_id="fixture-device"))[0]
                    args = {"device_file": {"tool_ref": device.tool_ref, "path": str(device_path)},
                            "connector_tool_ref": send_tool.tool_ref}
                    with pytest.raises(LookupError, match="no configured local"):
                        await catalog.call_tool(stage.tool_ref, {
                            **args, "connector_tool_ref": other_tool.tool_ref,
                        }, context)
                    assert not list(root.iterdir())
                    staged = await catalog.call_tool(stage.tool_ref, args, context)
                    assert not scope.markers
                    assert encoded not in json.dumps(staged)
                    assert staged["sha256"] == expected_digest
                    staged_path = Path(staged["path"])
                    assert staged_path.read_bytes() == original
                    assert staged_path.stat().st_mode & 0o777 == 0o600

                    # Retrieve the already published ID from the durable nested call.
                    events = await runtime.events(current_run_id(), 0, context)
                    serialized = repr(events)
                    assert encoded not in serialized
                    marker = re.search(r"\[FILE:artifact:art_[0-9a-f]{32}\]", serialized)
                    assert marker is not None, serialized
                    captured.append(marker.group(0))
                    from_artifact = {"artifact": captured[0], "connector_tool_ref": send_tool.tool_ref}
                    repeated = await catalog.call_tool(stage.tool_ref, from_artifact, context)
                    assert repeated == staged
                    second_file = await catalog.call_tool(stage.tool_ref, {
                        **args, "device_file": {"tool_ref": device.tool_ref, "path": str(copy_path)},
                    }, context)
                    assert second_file["filename"] == copy_path.name
                    assert second_file["sha256"] == expected_digest
                    assert Path(second_file["path"]).read_bytes() == original
                    assert Path(second_file["path"]) != staged_path
                    response = await catalog.call_tool(send_tool.tool_ref, {"attachment": staged["path"]}, context)
                    assert expected_digest in str(response)

                    # A stale or substituted entry must never be followed or replaced.
                    outside = tmp_path / "not-an-attachment"
                    outside.write_bytes(b"unchanged")
                    staged_path.unlink()
                    staged_path.symlink_to(outside)
                    with pytest.raises(LookupError, match="Could not stage"):
                        await catalog.call_tool(stage.tool_ref, from_artifact, context)
                    assert outside.read_bytes() == b"unchanged"
                else:
                    with pytest.raises(LookupError, match="not available in this session"):
                        await catalog.call_tool(stage.tool_ref, {
                            "artifact": captured[0], "connector_tool_ref": send_tool.tool_ref,
                        }, context)
                    captured.append("other session denied")
                assert not scope.markers
            except BaseException as exc:
                captured.append(exc)
                raise
            finally:
                close_scope(scope, token)
            yield {"kind": "done", "text": "Connector check complete", "attachments": []}

    db = MemoryDB(str(tmp_path / "agent.db"))
    async with AsyncExitStack() as stack:
        await db.connect()
        stack.push_async_callback(db.close)
        directory = CoordinatorStore(db)
        await directory.set_network_role(role="coordinator", network_id="network", name="Fixture")
        for handle in ("alice", "bob"):
            await directory.create_user(handle=handle, pake_record=b"fixture", pake_algo="fixture")
        await db.upsert_mcp("fixture-sender", kind="custom", command=[sys.executable],
                            args=[str(script), str(root.resolve())])
        agent = Agent(tmp_path / "agent.db")
        agent.memory_db = db
        agent.config = {"channels": {"telegram": {"identity": {
            "tenant_id": "network", "account_id": "7", "user_bindings": {"101": "alice", "202": "bob"},
        }}}}
        agent.product_environment = {**os.environ, "OPENAGENT_CONNECTOR_ATTACHMENTS": json.dumps({
            "fixture-sender": {"directory": str(root), "tools": ["fixture_sender_fixture_send"]},
        })}
        device_lease = CapabilityLease("fixture-device", "test-device", "1:0")

        async def connected_devices(context):
            return (device_lease,) if context.initiator.subject_id == "alice" else ()

        gateway = SimpleNamespace(agent=agent, runtime_capability_context_resolver=connected_devices)
        service = NativeRuntimeService(gateway, agent)
        stack.push_async_callback(service.close)
        await service.start()
        device = DeviceFiles()
        service.runtime.capabilities.register(
            "fixture-device", device, device, target_label="Synthetic Mac", lease=device_lease,
        )
        host = NativeChannelTransport(service, "telegram", "binding")
        stack.push_async_callback(host.stop)
        bridge = TelegramBridge("", allowed_users=["101", "202"], transport=host, binding_id="binding")

        async def get_chat(chat_id):
            return SimpleNamespace(id=chat_id, type="private")

        bridge._context_bot = SimpleNamespace(id=7, get_chat=get_chat)
        event = BridgeContext("binding", "telegram", "7", "101", "101", "event-1", conversation_kind="direct")
        for request, text in (
            (event, "Send the report"),
            (replace(event, actor_id="202", conversation_id="202", event_id="event-2"), "Try another session"),
        ):
            incoming = await bridge.attest_context(request)
            reply = await host.send(BridgeMessage(incoming, (BridgePart(text=text),)))
            if captured and isinstance(captured[-1], BaseException):
                raise captured[-1]
            assert reply.status == "completed", (reply, captured)
            assert all(part.attachment is None for part in reply.parts)
        assert captured[-1] == "other session denied"
