"""The device check behind every authorization is one live read of the roster."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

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

    async def test_the_lookup_asks_the_connection_once_for_the_whole_result(self):
        connection = self.db._conn
        statements, asked = [], []
        fetch_all = connection.execute_fetchall

        async def counted(sql, parameters=None):
            asked.append(sql)
            return await fetch_all(sql, parameters)

        async def cursor_first(*_arguments, **_options):
            raise AssertionError("the lookup took a cursor and went back for its row")

        await connection.set_trace_callback(statements.append)
        with mock.patch.object(connection, "execute_fetchall", counted), \
                mock.patch.object(connection, "execute", cursor_first):
            self.assertIsNotNone(await self.store.get_active_device(DEVICE))
            self.assertIsNone(await self.store.get_active_device(b"x" * 32))
        await connection.set_trace_callback(None)
        self.assertEqual(len(asked), 2)
        self.assertEqual(len(statements), 2, statements)


if __name__ == "__main__":
    unittest.main()
