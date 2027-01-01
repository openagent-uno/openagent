"""The authorizer keeps one read-only policy connection; every check still reads the latest state."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import gc
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from openagent_core.contracts import ExecutionContext, PrincipalRef, ResourceRef, RunRequest
from openagent_storage_sqlite import SqliteRuntimeStore
from openagent_server import runtime_access
from openagent_server.runtime_access import NativeRuntimeAuthorizer, _PolicyReader


class Request(dict):
    def __init__(self, gateway, handle):
        certificate = SimpleNamespace(network_id="network", handle=handle,
                                      device_pubkey_hex=f"device-{handle}", capabilities=())
        super().__init__(device_cert=certificate, network_id="network", user_handle=handle,
                         client_id=f"device-{handle}", auth_kind="device_cert", device_auth_epoch=1)
        self.app = {"gateway": gateway}


GRANT_BOB = ("INSERT INTO resource_acl(tenant_id, resource_type, resource_id, principal_type, principal_id, "
             "permission, acl_version, granted_at_ms) VALUES('network','session','session','user','bob','admin',1,1)")
REVOKE_BOB = "DELETE FROM resource_acl WHERE principal_id='bob'"
SESSION = ResourceRef("session", "network", "session")


class KeptPolicyConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "state.sqlite3"
        self.store = SqliteRuntimeStore(self.path)
        await self.store.start()

        async def authorized(request, certificate):
            return True

        self.gateway = SimpleNamespace(agent=SimpleNamespace(name="test-agent"),
                                       _request_device_still_authorized=authorized)
        self.policy = NativeRuntimeAuthorizer(self.gateway, self.path)
        alice = PrincipalRef("openagent", "network", "alice")
        owner = ExecutionContext(alice, alice, alice, "session", "test-agent", (alice,))
        await self.store.accept(RunRequest("seed", "session", "seed", "hello"), owner)
        # A second connection, as another part of the product would have.
        self.writer = sqlite3.connect(self.path, isolation_level=None)
        self.writer.execute(GRANT_BOB)
        self.alice = await self.policy.context_for_identity(
            await self.policy.bind_request(Request(self.gateway, "alice")), "session")
        self.bob = await self.policy.context_for_identity(
            await self.policy.bind_request(Request(self.gateway, "bob")), "session")

    async def asyncTearDown(self):
        await self.policy.close()
        self.writer.close()
        if self.store is not None:
            await self.store.close()
        self.directory.cleanup()

    async def allowed(self, context=None, action="run.publish"):
        return await self.policy.authorize(context or self.bob, action, SESSION)

    async def test_twenty_checks_open_the_policy_database_once(self):
        opened = []
        connect = sqlite3.connect

        def counting(database, *args, **kwargs):
            if str(database).endswith("?mode=ro"):
                opened.append(database)
            return connect(database, *args, **kwargs)

        await self.policy.close()  # Start from no connection at all.
        with mock.patch.object(runtime_access.sqlite3, "connect", counting):
            for _ in range(20):
                self.assertTrue(await self.allowed())
        self.assertEqual(len(opened), 1)

    async def test_a_grant_removed_by_another_connection_is_denied_by_the_very_next_check(self):
        for _ in range(5):
            self.assertTrue(await self.allowed())
        self.writer.execute(REVOKE_BOB)
        self.assertFalse(await self.allowed())
        self.writer.execute(GRANT_BOB)
        self.assertTrue(await self.allowed())

    async def test_a_reader_that_stops_at_the_first_row_does_not_hide_a_later_commit(self):
        for name in ("carol", "dave", "erin"):
            self.writer.execute(GRANT_BOB.replace("'bob'", f"'{name}'"))
        async with self.policy._connection() as reads:
            # Four rows match and only one is taken: a cursor left like this on a
            # kept connection would hold every later read at the state seen here.
            first = await (await reads.execute(
                "SELECT principal_id FROM resource_acl ORDER BY principal_id")).fetchone()
            self.assertEqual(first["principal_id"], "bob")
            self.writer.execute(REVOKE_BOB)
            self.assertFalse(await self.allowed())
            names = await (await reads.execute(
                "SELECT principal_id FROM resource_acl ORDER BY principal_id")).fetchall()
            self.assertEqual([row["principal_id"] for row in names], ["carol", "dave", "erin"])

    async def test_a_check_started_after_a_revocation_is_denied_while_earlier_checks_still_run(self):
        running = [asyncio.create_task(self.allowed()) for _ in range(40)]
        await asyncio.sleep(0)  # Every check has started its first read.
        self.writer.execute(REVOKE_BOB)
        self.assertFalse(await self.allowed())
        await asyncio.gather(*running)
        self.assertEqual(await asyncio.gather(*(self.allowed() for _ in range(40))), [False] * 40)

    async def test_the_owner_keeps_access_when_only_the_grant_is_removed(self):
        self.writer.execute(REVOKE_BOB)
        # The audience bound into the owner's context included the grantee.
        self.assertFalse(await self.allowed(self.alice, "run.publish"))
        self.assertTrue(await self.allowed(self.alice, "run.read"))

    async def test_a_missing_database_fails_the_check_and_a_restored_one_works_again(self):
        self.assertTrue(await self.allowed())
        away = self.path.with_name("moved-away.sqlite3")
        os.rename(self.path, away)
        with self.assertRaises(sqlite3.OperationalError):
            await self.allowed()
        os.rename(away, self.path)
        self.assertTrue(await self.allowed())

    async def test_a_failed_statement_does_not_break_the_next_check(self):
        self.assertTrue(await self.allowed())
        kept = self.policy._policy_reader._thread.connection
        self.assertIsNotNone(kept._connection)
        async with self.policy._connection() as reads:
            with self.assertRaises(sqlite3.OperationalError):
                await reads.execute("SELECT missing FROM nowhere")
        # The connection that failed is not the one the next check reads on.
        self.assertIsNone(kept._connection)
        self.assertTrue(await self.allowed())

    async def test_reads_end_with_the_check_that_asked_for_them(self):
        async with self.policy._connection() as reads:
            self.assertEqual((await (await reads.execute("SELECT 1 AS one")).fetchone())["one"], 1)
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await reads.execute("SELECT 1")

    async def test_closing_stops_the_reading_thread_and_a_later_check_starts_it_again(self):
        self.assertTrue(await self.allowed())
        thread = self.policy._policy_reader._thread
        connection = thread.connection
        self.assertTrue(thread.is_alive())
        self.assertIsNotNone(connection._connection)
        await self.policy.close()
        self.assertIsNone(connection._connection)
        await asyncio.to_thread(thread.join, 10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(await self.allowed())
        self.writer.execute(REVOKE_BOB)
        self.assertFalse(await self.allowed())


    async def test_a_reading_thread_that_ended_is_replaced_and_never_waited_on(self):
        self.assertTrue(await self.allowed())
        thread = self.policy._policy_reader._thread
        thread.jobs.put(None)  # The thread ends without the reader having asked.
        await asyncio.to_thread(thread.join, 10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(await asyncio.wait_for(self.allowed(), 10))
        self.writer.execute(REVOKE_BOB)
        self.assertFalse(await asyncio.wait_for(self.allowed(), 10))

    async def test_closing_after_the_reading_thread_ended_returns(self):
        self.assertTrue(await self.allowed())
        thread = self.policy._policy_reader._thread
        thread.jobs.put(None)
        await asyncio.to_thread(thread.join, 10)
        await asyncio.wait_for(self.policy.close(), 10)
        self.assertIsNone(thread.connection._connection)
        self.assertTrue(await asyncio.wait_for(self.allowed(), 10))

    async def test_a_forgotten_authorizer_closes_its_connection_and_thread(self):
        policy = NativeRuntimeAuthorizer(self.gateway, self.path)
        context = await policy.context_for_identity(
            await policy.bind_request(Request(self.gateway, "bob")), "session")
        self.assertTrue(await policy.authorize(context, "run.publish", SESSION))
        thread = policy._policy_reader._thread
        connection = thread.connection
        self.assertIsNotNone(connection._connection)
        del policy, context
        gc.collect()
        await asyncio.to_thread(thread.join, 10)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(connection._connection)

    async def test_collecting_a_forgotten_authorizer_cannot_block_the_code_it_interrupts(self):
        # The collector may run a finalizer in the middle of any code, including
        # code that holds the locks of the standard thread pool.
        from concurrent.futures import thread as pool

        policy = NativeRuntimeAuthorizer(self.gateway, self.path)
        context = await policy.context_for_identity(
            await policy.bind_request(Request(self.gateway, "bob")), "session")
        self.assertTrue(await policy.authorize(context, "run.publish", SESSION))
        finalizer = policy._policy_reader._finalizer
        with pool._global_shutdown_lock:
            done = threading.Event()
            runner = threading.Thread(target=lambda: (finalizer(), done.set()), daemon=True)
            runner.start()
            self.assertTrue(done.wait(10), "the finalizer waited for a lock held by other code")

    async def test_a_closed_authorizer_leaves_folding_the_write_ahead_log_to_the_last_writer(self):
        self.assertTrue(await self.allowed())
        log = Path(str(self.path) + "-wal")
        self.assertTrue(log.exists())
        await self.policy.close()
        self.writer.close()
        store, self.store = self.store, None
        await store.close()
        # A read-only connection still open here would have kept the log on disk.
        self.assertFalse(log.exists())


class ReplacedPolicyFileTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_replaced_database_file_is_the_one_the_next_read_uses(self):
        with tempfile.TemporaryDirectory() as directory:
            path, replacement = Path(directory) / "policy.sqlite3", Path(directory) / "next.sqlite3"
            for target, value in ((path, "first"), (replacement, "second")):
                with closing(sqlite3.connect(target)) as database:
                    database.execute("CREATE TABLE note(value TEXT)")
                    database.execute("INSERT INTO note VALUES(?)", (value,))
                    database.commit()
            reader = _PolicyReader(path)
            try:
                self.assertEqual((await reader.rows("SELECT value FROM note"))[0]["value"], "first")
                os.replace(replacement, path)
                self.assertEqual((await reader.rows("SELECT value FROM note"))[0]["value"], "second")
            finally:
                await reader.close()


if __name__ == "__main__":
    unittest.main()
