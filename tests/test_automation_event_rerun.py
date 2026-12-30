"""An event delivery keeps one run, unless that run declared it may rerun."""

from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from openagent_core import Runtime, RuntimeServices, RuntimeSettings
from openagent_core.contracts import ExecutionContext, PrincipalRef
from openagent_core.engine import MemoryDB
from openagent_storage_sqlite import SqliteRuntimeStore
from openagent_server.automation_authority import NativeAutomationAuthority
from openagent_server.automation_execution import NativeAutomationExecution
from openagent_server.automation_management import NativeAutomationManagement

DEFERRED = {"status": "failed", "safe_to_rerun": True}
FAILED = {"status": "failed"}
DONE = {"status": "success"}


class Policy:
    async def authorize(self, context, action, resource, *, audience=()):
        return not (context.deferred and action.startswith("automation."))


class Executor:
    async def execute(self, request, context, runtime):
        return "agent response"


class EventRerunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.sqlite3"
        self.turns = 0
        await self._start()
        owner = PrincipalRef("openagent", "network", "alice")
        context = ExecutionContext(
            owner, owner, owner, "session", "agent", (owner,), ingress_id="trusted")
        self.event_id = await self.management.mutate(
            "event",
            lambda store: store.add_event(
                name="Inbound", slug="inbound", action_kind="prompt",
                prompt_template="handle it", secret_enc="encrypted-placeholder",
            ),
            context,
        )
        self.delivery_id = await self.db.add_event_delivery(
            event_id=self.event_id, source="agent", payload={}, claimed=True)

    async def _start(self):
        self.db = MemoryDB(db_path=str(self.path))
        await self.db.connect()

        async def active(principal):
            return True

        service = SimpleNamespace(
            agent=SimpleNamespace(memory_db=self.db, name="agent", config={}),
            authorizer=Policy(),
            gateway=SimpleNamespace(runtime_principal_active=active))
        service.automations = NativeAutomationAuthority(service)
        await service.automations.start()
        self.runtime = Runtime(
            RuntimeSettings("agent", self.path.parent),
            RuntimeServices(SqliteRuntimeStore(self.path), Executor(), Policy(),
                            delegations=service.automations))
        service.runtime = self.runtime
        self.management = NativeAutomationManagement(service)
        service.automation_management = self.management
        self.execution = NativeAutomationExecution(service)
        await self.runtime.start()

    async def _stop(self):
        await self.runtime.close()
        await self.db.close()

    async def asyncTearDown(self):
        await self._stop()
        self.temp.cleanup()

    async def _dispatch(self, outcome):
        async def execute(**kwargs):
            self.turns += 1
            return dict(outcome)

        return await self.execution.run_event(
            agent=None, db=self.db, scheduler=SimpleNamespace(db=self.db),
            event=await self.db.get_event(self.event_id), payload={},
            delivery_id=self.delivery_id, source="agent", broadcast=None, execute=execute)

    async def _fails(self, outcome):
        with self.assertRaises(RuntimeError):
            await self._dispatch(outcome)

    async def test_each_deferred_attempt_gets_a_new_run(self):
        await self._fails(DEFERRED)
        await self._fails(DEFERRED)

        self.assertEqual(await self._dispatch(DONE), DONE)

        self.assertEqual(self.turns, 3)

    async def test_the_attempt_after_a_restart_still_runs(self):
        await self._fails(DEFERRED)
        await self._stop()
        await self._start()

        self.assertEqual(await self._dispatch(DONE), DONE)
        self.assertEqual(self.turns, 2)

    async def test_a_replay_after_success_runs_nothing(self):
        await self._fails(DEFERRED)
        await self._dispatch(DONE)

        await self._dispatch(DONE)

        self.assertEqual(self.turns, 2)

    async def test_a_genuine_failure_is_never_run_again(self):
        await self._fails(FAILED)

        await self._fails(DONE)

        self.assertEqual(self.turns, 1)


if __name__ == "__main__":
    unittest.main()
