"""Stage authorized session artifacts for local connectors that require paths."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat

from openagent_core.artifacts import ArtifactRepository, canonical_artifact_id, session_output_reference
from openagent_core.capabilities import ToolDefinition
from openagent_core.contracts import ResourceRef
from openagent_core.core.output_delivery import close_scope, open_scope
from openagent_core.memory.artifacts import safe_attachment_filename
from openagent_core.memory.document_exposure import require_unexposed_turn
from openagent_core.memory.vault.privacy import require_unprotected_execution
from openagent_core.runtime import provider_tool_call_scope


SOURCE = "connector-attachments"
STAGE = ToolDefinition(
    "stage_attachment_for_connector",
    "Prepare an existing session attachment for a server-local connector that takes file paths "
    "(for example, to attach a file to an email). For a file on a connected device, pass the "
    "file path and the tool_ref of that device's filesystem attach_file tool as device_file. "
    "For a file already in the session, pass its artifact ID or file marker as artifact. "
    "Pass the exact destination tool_ref from tool search, then use the returned path in "
    "the connector's attachment argument. File bytes stay out of the model context.",
    {
        "type": "object",
        "properties": {
            "artifact": {"type": "string", "description": "Session artifact ID or file marker"},
            "connector_tool_ref": {"type": "string", "description": "Current destination tool_ref"},
            "device_file": {
                "type": "object",
                "properties": {"tool_ref": {"type": "string"}, "path": {"type": "string"}},
                "required": ["tool_ref", "path"],
                "additionalProperties": False,
            },
        },
        "required": ["connector_tool_ref"],
        "oneOf": [{"required": ["artifact"]}, {"required": ["device_file"]}],
        "additionalProperties": False,
    },
)


def _private_directory(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Connector attachment directories must be private to the server user")


def _stage_bytes(root, scope, filename, artifact):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        _private_directory(root_fd)
        try:
            os.mkdir(scope, mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        directory = os.open(scope, flags, dir_fd=root_fd)
        try:
            _private_directory(directory)
            temporary = ".upload-" + secrets.token_hex(16)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(artifact.content)
                try:
                    os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory,
                            follow_symlinks=False)
                except FileExistsError:
                    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(fd, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                                or info.st_mode & 0o077
                                or info.st_size != len(artifact.content)
                                or hashlib.file_digest(stream, "sha256").hexdigest() != artifact.sha256):
                            raise PermissionError("Existing connector attachment does not match the session artifact")
            finally:
                os.unlink(temporary, dir_fd=directory)
        finally:
            os.close(directory)
    finally:
        os.close(root_fd)
    return root / scope / filename


class ConnectorAttachments:
    def __init__(self, runtime, db, publisher, destinations):
        self.runtime = runtime
        self.publisher = publisher
        self.destinations = destinations
        self.artifacts = ArtifactRepository(db, self, runtime=runtime)

    async def authorize(self, context, action, resource, *, audience=()):
        if action != "artifact.read" or resource.tenant_id != context.tenant_id or audience != context.audience:
            return False
        if (resource.kind, resource.resource_id) not in {
            ("agent", context.agent_id), ("session", context.session_id),
        }:
            return False
        await self.publisher.authorize(context)
        await self.runtime.authorize(context, "session.read",
            ResourceRef("session", context.tenant_id, context.session_id), audience=audience)
        return True

    async def discover(self, context):
        if context.deferred or context.delegation_id or context.audience != (context.initiator,):
            return ()
        return (STAGE,)

    async def _destination(self, context, tool_ref):
        tool = await self.runtime.capabilities.describe_tool(tool_ref, context)
        root = self.destinations.get((tool.source_id, tool.name))
        mcp = self.runtime.service("mcp.service")
        pool = mcp.pool if mcp else None
        if (root is None or pool is None or not any(
                spec.name == tool.source_id and spec.is_stdio and not spec.url for spec in pool.specs)):
            raise LookupError("That tool has no configured local connector attachment directory")
        await self.runtime.authorize(context, "tool.call",
            ResourceRef("tool", context.tenant_id, f"{tool.source_id}/{tool.name}"), audience=context.audience)
        return tool, root

    async def _device_artifact(self, context, arguments):
        if (not isinstance(arguments, dict) or set(arguments) != {"tool_ref", "path"}
                or not all(isinstance(value, str) and value for value in arguments.values())):
            raise ValueError("Select the device attach_file tool and give its file path")
        catalog = self.runtime.capabilities
        tool = await catalog.describe_tool(arguments["tool_ref"], context)
        if tool.name != "attach_file":
            raise ValueError("Use the filesystem attach_file tool on the device that holds the file")
        # This is a connector import. A device's usual file-delivery marker
        # must not be copied into the originating chat's final response.
        scope, token = open_scope()
        try:
            with provider_tool_call_scope(None):
                await catalog.call_tool(tool.tool_ref, {"path": arguments["path"]}, context)
        finally:
            close_scope(scope, token)
        if len(scope.markers) != 1:
            raise LookupError("The device did not provide the file. Check that it is connected and approve access if prompted.")
        return scope.markers[0], safe_attachment_filename(arguments["path"])

    async def call_tool(self, name, arguments, context):
        if name != STAGE.name or not await self.discover(context):
            raise PermissionError("Connector attachments require a private interactive session")
        await self.publisher.authorize(context)
        require_unexposed_turn("Connector attachment staging")
        await require_unprotected_execution("Connector attachment staging")
        tool_ref = arguments.get("connector_tool_ref")
        if (set(arguments) not in ({"artifact", "connector_tool_ref"}, {"device_file", "connector_tool_ref"})
                or not isinstance(tool_ref, str) or not tool_ref):
            raise ValueError("A session attachment and destination tool reference are required")
        tool, root = await self._destination(context, tool_ref)
        filename = None
        if "device_file" in arguments:
            artifact_id, filename = await self._device_artifact(context, arguments["device_file"])
        else:
            artifact_id = arguments["artifact"]
        if (isinstance(artifact_id, str) and artifact_id.startswith("[FILE:artifact:")
                and artifact_id.endswith("]")):
            artifact_id = artifact_id[len("[FILE:artifact:"):-1]
        if not canonical_artifact_id(artifact_id):
            raise ValueError("Use a session artifact ID or file marker")
        reference = await session_output_reference(self.artifacts.db, tenant_id=context.tenant_id,
            session_id=context.session_id, value={"artifact_id": artifact_id})
        if reference is None:
            raise LookupError("The attachment is not available in this session")
        artifact = await self.artifacts.read(context, artifact_id=artifact_id)
        await self._destination(context, tool_ref)
        require_unexposed_turn("Connector attachment staging")
        await require_unprotected_execution("Connector attachment staging")
        scope = "openagent-" + hashlib.sha256(json.dumps(
            [context.tenant_id, context.session_id, tool.source_id, artifact_id],
        ).encode()).hexdigest()
        try:
            path = await asyncio.to_thread(_stage_bytes, root, scope, filename or reference["filename"], artifact)
        except OSError:
            raise LookupError("Could not stage the file in the connector's managed directory") from None
        await self._destination(context, tool_ref)
        await self.publisher.authorize(context)
        return {"path": str(path), "filename": path.name, "sha256": artifact.sha256}


def register_connector_attachments(runtime, db, publisher, environment):
    raw = environment.get("OPENAGENT_CONNECTOR_ATTACHMENTS")
    if not raw or os.name != "posix":
        return
    try:
        settings = json.loads(raw)
    except ValueError:
        raise ValueError("OPENAGENT_CONNECTOR_ATTACHMENTS must be a JSON object") from None
    if not isinstance(settings, dict):
        raise ValueError("OPENAGENT_CONNECTOR_ATTACHMENTS must map local MCP source IDs to settings")
    destinations = {}
    for source, spec in settings.items():
        if (not isinstance(source, str) or not source or source == SOURCE or not isinstance(spec, dict)
                or set(spec) != {"directory", "tools"} or not isinstance(spec["directory"], str)
                or not isinstance(spec["tools"], list) or not spec["tools"]
                or not all(isinstance(name, str) and name for name in spec["tools"])):
            raise ValueError("Each connector attachment destination needs a directory and a list of tool names")
        root = Path(spec["directory"])
        if not root.is_absolute():
            raise ValueError("Connector attachment directories must be absolute")
        root = root.resolve()
        destinations.update({(source, name): root for name in spec["tools"]})
    adapter = ConnectorAttachments(runtime, db, publisher, destinations)
    if destinations:
        runtime.capabilities.register(SOURCE, adapter, adapter, target_label="Local connector attachments")
