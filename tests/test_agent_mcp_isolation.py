"""Two standalone agent databases, real module dispatch and process teardown."""
import asyncio
import json
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

from openagent_core import (
    CapabilityCatalog, ExecutionContext, ModuleCatalog, ModuleConfig,
    PrincipalRef, RunRequest, Runtime, RuntimeProfile, RuntimeServices,
    RuntimeSettings, ServiceRegistry,
)
from openagent_core.engine import MemoryDB, MCPPool
from openagent_module_mcp import descriptor
from openagent_server.bootstrap import standalone_spec_resolver
from openagent_server.catalog_service import NativeCatalogService
from openagent_storage_sqlite import SqliteRuntimeStore


class Policy:
    def __init__(self, agent):
        self.agent = agent

    async def authorize(self, context, action, resource, *, audience=()):
        return (context.agent_id == self.agent and resource.tenant_id == context.tenant_id
                and context.initiator.subject_id in {"member-a", "member-b"})


class Executor:
    async def execute(self, request, context, runtime):
        name, source, args = json.loads(request.input)
        tools = await runtime.capabilities.discover(context, source_id=source)
        tool, = [item for item in tools if item.name == name]
        return json.dumps(await runtime.capabilities.call_tool(tool.tool_ref, args, context))


@asynccontextmanager
async def standalone(directory, name):
    directory.mkdir(exist_ok=True)
    path = directory / "runtime.sqlite"
    db = MemoryDB(str(path))
    await db.connect()
    try:
        policy = Policy(name)
        agent = SimpleNamespace(memory_db=db, name=name, config={})
        manager = NativeCatalogService(agent, policy)
        await manager.start()

        async def open_pool(_):
            pool = await MCPPool.from_db(
                db, db_path=db.db_path, host_spec_resolver=standalone_spec_resolver(
                    agent.config, environment={"PATH": os.defpath}))
            pool.bind_agent_runtime(agent)
            return pool

        runtime = Runtime(
            RuntimeSettings(name, directory),
            RuntimeServices(SqliteRuntimeStore(path), Executor(), policy,
                            CapabilityCatalog(policy, allow_dynamic=True),
                            registry=ServiceRegistry({"catalog_management": manager})),
            profile=RuntimeProfile(1, {"mcp": ModuleConfig(
                frozenset({"service", "host_api", "agent_tools"}),
                {"catalog_mode": "dynamic", "pool_factory": open_pool})}),
            module_catalog=ModuleCatalog((descriptor,)))
        await runtime.start()
        try:
            yield runtime
        finally:
            await runtime.close()
    finally:
        await db.close()


async def run(runtime, member, step, tool, source="mcp", **arguments):
    p = PrincipalRef("test", "same-tenant", member)
    ctx = ExecutionContext(p, p, p, "chat-" + member, runtime.settings.agent_id, (p,))
    req = RunRequest(step, ctx.session_id, step, json.dumps([tool, source, arguments]))
    await runtime.submit(req, ctx)
    result = await runtime.wait(step, ctx)
    if result.status != "success":
        raise AssertionError((result.status, result.error))
    return json.loads(result.output)


class AgentMCPIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_equal_source_and_run_ids_remain_per_agent_across_sessions_and_restart(self):
        with tempfile.TemporaryDirectory() as root:
            removed = asyncio.Event()

            async def exercise(key):
                path = Path(root) / key
                script = Path(root) / (key + ".py")
                script.write_text(
                    'from mcp.server.fastmcp import FastMCP\n'
                    'app = FastMCP("fixture")\n'
                    '@app.tool()\n'
                    'def identify() -> str:\n'
                    f'    return "private-{key}"\n'
                    'app.run(transport="stdio")\n'
                )
                async with standalone(path, key) as agent:
                    saved = await run(agent, "member-a", "install", "add_custom_mcp",
                                      name="docs", command=[sys.executable, str(script)])
                    self.assertIn("next_turn", str(saved))
                    proof = await run(agent, "member-b", "read", "docs_identify", "docs")
                    self.assertIn("private-" + key, str(proof))
                async with standalone(path, key) as reopened:
                    proof = await run(reopened, "member-b", "again", "docs_identify", "docs")
                    self.assertIn("private-" + key, str(proof))
                    if key == "second":
                        await asyncio.wait_for(removed.wait(), timeout=15)
                        other = await run(reopened, "member-b", "after", "docs_identify", "docs")
                        self.assertIn("private-second", str(other))
                    await run(reopened, "member-a", "remove", "remove_mcp", name="docs")
                    if key == "first":
                        removed.set()
                    self.assertFalse(await run(reopened, "member-b", "list", "list_mcps"))

            await asyncio.gather(exercise("first"), exercise("second"))
