"""The device check behind every authorization is one live read of the roster."""
from pathlib import Path
import tempfile
import unittest

from openagent_core.engine import MemoryDB
from openagent_identity.coordinator.store import CoordinatorStore

DEVICE = b"d" * 32


class LiveDeviceLookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = MemoryDB(str(Path(self.directory.name) / "state.sqlite3"))
        await self.db.connect()
        self.store = CoordinatorStore(self.db)
        await self.store.set_network_role(role="coordinator", network_id="network", name="test")
        await self.store.create_user(handle="alice", pake_record=b"never-published", pake_algo="fixture")
        await self.store.add_device(device_pubkey=DEVICE, user_handle="alice", label="laptop")

    async def asyncTearDown(self):
        await self.db.close()
        self.directory.cleanup()

    async def test_an_active_device_is_returned_with_the_fields_of_its_roster_row(self):
        self.assertEqual(await self.store.get_active_device(DEVICE), await self.store.get_device(DEVICE))
        self.assertIsNone(await self.store.get_active_device(b"x" * 32))

    async def test_a_suspended_owner_or_revoked_device_is_inactive_at_the_very_next_lookup(self):
        for _ in range(5):
            self.assertIsNotNone(await self.store.get_active_device(DEVICE))
        await self.store.set_user_status("alice", "suspended")
        self.assertIsNone(await self.store.get_active_device(DEVICE))
        await self.store.set_user_status("alice", "active")
        self.assertIsNotNone(await self.store.get_active_device(DEVICE))
        await self.store.revoke_device(DEVICE)
        self.assertIsNone(await self.store.get_active_device(DEVICE))

    async def test_the_lookup_is_one_statement_run_to_its_end_in_one_trip(self):
        connection = self.db._conn
        trips = []
        run = connection._execute

        async def counted(function, *args, **kwargs):
            trips.append(getattr(function, "__name__", str(function)))
            return await run(function, *args, **kwargs)

        connection._execute = counted
        try:
            self.assertIsNotNone(await self.store.get_active_device(DEVICE))
        finally:
            del connection._execute
        self.assertEqual(len(trips), 1, trips)
        self.assertFalse(connection.in_transaction)


if __name__ == "__main__":
    unittest.main()
