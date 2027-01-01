"""The authorizer keeps one read-only policy connection; every check still reads the latest state."""
import asyncio
from contextlib import closing
import gc
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from openagent_core.contracts import ExecutionContext, PrincipalRef, ResourceRef, RunRequest
from openagent_storage_sqlite import SqliteRuntimeStore
from openagent_server import runtime_access
from openagent_server.runtime_access import NativeRuntimeAuthorizer, _PolicyReader

# Windows refuses to rename or replace a file that SQLite has open.
OPEN_FILES_CAN_BE_RENAMED = os.name != "nt"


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
NOTES = "SELECT value FROM note ORDER BY rowid"
# Far more work than any test waits for: it ends only when it is aborted.
ENDLESS = ("WITH RECURSIVE counter(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM counter WHERE x < 200000000) "
           "SELECT count(*) FROM counter")


def policy_connections(prepare=None, factory=sqlite3.Connection):
    """Open the policy connection through ``factory`` and hand it to ``prepare``."""
    connect = sqlite3.connect

    def opening(database, *args, **kwargs):
        if not str(database).endswith("?mode=ro"):
            return connect(database, *args, **kwargs)
        connection = connect(database, *args, factory=factory, **kwargs)
        if prepare is not None:
            prepare(connection)
        return connection

    return mock.patch.object(runtime_access.sqlite3, "connect", opening)


def values(rows):
    return [row["value"] for row in rows]


async def ended(thread):
    await asyncio.to_thread(thread.join, 20)
    return not thread.is_alive()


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
        self.policies = []
        self.policy = self.authorizer()
        alice = PrincipalRef("openagent", "network", "alice")
        owner = ExecutionContext(alice, alice, alice, "session", "test-agent", (alice,))
        await self.store.accept(RunRequest("seed", "session", "seed", "hello"), owner)
        # A second connection, as another part of the product would have.
        self.writer = sqlite3.connect(self.path, isolation_level=None)
        self.writer.execute(GRANT_BOB)
        self.alice = await self.context(self.policy, "alice")
        self.bob = await self.context(self.policy, "bob")

    async def asyncTearDown(self):
        for policy in self.policies:
            await policy.close()
        self.writer.close()
        if self.store is not None:
            await self.store.close()
        self.directory.cleanup()

    def authorizer(self):
        policy = NativeRuntimeAuthorizer(self.gateway, self.path)
        self.policies.append(policy)
        return policy

    async def context(self, policy, handle):
        return await policy.context_for_identity(
            await policy.bind_request(Request(self.gateway, handle)), "session")

    async def allowed(self, context=None, action="run.publish"):
        return await self.policy.authorize(context or self.bob, action, SESSION)

    def worker(self, policy=None):
        return (policy or self.policy)._policy_reader._worker

    async def test_twenty_checks_open_the_policy_database_once(self):
        opened = []
        policy = self.authorizer()
        with policy_connections(opened.append):
            bob = await self.context(policy, "bob")
            for _ in range(20):
                self.assertTrue(await policy.authorize(bob, "run.publish", SESSION))
        self.assertEqual(len(opened), 1)

    async def test_a_grant_removed_by_another_connection_is_denied_by_the_very_next_check(self):
        for _ in range(5):
            self.assertTrue(await self.allowed())
        self.writer.execute(REVOKE_BOB)
        self.assertFalse(await self.allowed())
        self.writer.execute(GRANT_BOB)
        self.assertTrue(await self.allowed())

    async def test_a_grant_removed_by_another_process_is_denied_by_the_very_next_check(self):
        self.assertTrue(await self.allowed())
        script = "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); c.execute(sys.argv[2]); c.commit(); c.close()"
        await asyncio.to_thread(subprocess.run, [sys.executable, "-c", script, str(self.path), REVOKE_BOB],
                                check=True, timeout=60)
        self.assertFalse(await self.allowed())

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

    async def test_a_statement_that_opens_a_transaction_is_refused_and_pins_nothing(self):
        self.assertTrue(await self.allowed())
        kept = self.worker().connection
        async with self.policy._connection() as reads:
            with self.assertRaises(sqlite3.ProgrammingError):
                await reads.execute("BEGIN")
            self.assertIsNone(kept._connection)
            # A transaction left open would answer the next reads from here on
            # with the state at its first read.
            self.assertEqual(len(await (await reads.execute("SELECT 1 FROM resource_acl")).fetchall()), 1)
            self.writer.execute(REVOKE_BOB)
            self.assertEqual(await (await reads.execute("SELECT 1 FROM resource_acl")).fetchall(), [])
        self.assertFalse(await self.allowed())

    async def test_the_policy_connection_cannot_write(self):
        self.assertTrue(await self.allowed())
        async with self.policy._connection() as reads:
            for statement in (REVOKE_BOB, GRANT_BOB.replace("'bob'", "'mallory'"), "DROP TABLE resource_acl"):
                with self.subTest(statement=statement):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                        await reads.execute(statement)
        self.assertEqual([row[0] for row in self.writer.execute("SELECT principal_id FROM resource_acl")], ["bob"])
        self.assertTrue(await self.allowed())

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

    @unittest.skipUnless(OPEN_FILES_CAN_BE_RENAMED, "an open database cannot be renamed here")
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
        kept = self.worker().connection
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

    async def test_closing_ends_the_thread_and_the_connection_and_every_later_check_is_refused(self):
        self.assertTrue(await self.allowed())
        worker = self.worker()
        thread = worker._thread
        self.assertTrue(thread.is_alive())
        self.assertIsNotNone(worker.connection._connection)
        await self.policy.close()
        self.assertIsNone(worker.connection._connection)
        self.assertTrue(await ended(thread))
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "no active connection"):
                await asyncio.wait_for(self.allowed(), 20)
        self.assertIsNone(worker._thread)
        await asyncio.wait_for(self.policy.close(), 20)  # Closing again is harmless.

    async def test_closing_an_authorizer_that_never_read_returns_and_refuses_later_checks(self):
        policy = self.authorizer()
        bob = await self.context(policy, "bob")
        await asyncio.wait_for(policy.close(), 20)
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await asyncio.wait_for(policy.authorize(bob, "run.publish", SESSION), 20)
        self.assertIsNone(self.worker(policy)._thread)

    async def test_an_idle_authorizer_gives_back_its_thread_and_file_and_reads_again_when_asked(self):
        with mock.patch.object(runtime_access, "_IDLE_RELEASE", 0.2):
            policies = [self.authorizer() for _ in range(20)]
            contexts = [await self.context(policy, "bob") for policy in policies]
            threads = []
            for policy, bob in zip(policies, contexts):
                self.assertTrue(await policy.authorize(bob, "run.publish", SESSION))
                threads.append(self.worker(policy)._thread)
            # Not closed and still referenced: nothing but idleness ends them.
            for policy, thread in zip(policies, threads):
                self.assertTrue(await ended(thread))
                self.assertIsNone(self.worker(policy)._thread)
                self.assertIsNone(self.worker(policy).connection._connection)
            self.writer.execute(REVOKE_BOB)
            for policy, bob in zip(policies, contexts):
                self.assertFalse(await asyncio.wait_for(policy.authorize(bob, "run.publish", SESSION), 20))

    async def test_a_forgotten_authorizer_closes_its_connection_and_thread(self):
        with mock.patch.object(runtime_access, "_IDLE_RELEASE", 600.0):  # Idleness is not what ends it.
            policy = NativeRuntimeAuthorizer(self.gateway, self.path)
            context = await self.context(policy, "bob")
            self.assertTrue(await policy.authorize(context, "run.publish", SESSION))
            worker = self.worker(policy)
            thread = worker._thread
            self.assertIsNotNone(worker.connection._connection)
            del policy, context
            gc.collect()
            self.assertTrue(await ended(thread))
            self.assertIsNone(worker.connection._connection)

    async def test_collecting_a_forgotten_authorizer_cannot_block_the_code_it_interrupts(self):
        # The collector may run a finalizer in the middle of any code, including
        # code that holds the locks of the standard thread pool or of the reader.
        from concurrent.futures import thread as pool

        with mock.patch.object(runtime_access, "_IDLE_RELEASE", 600.0):
            policy = self.authorizer()
            self.assertTrue(await policy.authorize(await self.context(policy, "bob"), "run.publish", SESSION))
            worker = self.worker(policy)
            thread, finalizer = worker._thread, policy._policy_reader._finalizer
            with pool._global_shutdown_lock, worker._lock:
                done = threading.Event()
                runner = threading.Thread(target=lambda: (finalizer(), done.set()), daemon=True)
                runner.start()
                self.assertTrue(done.wait(20), "the finalizer waited for a lock held by other code")
            self.assertTrue(await ended(thread))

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

    async def test_the_runtime_service_closes_the_policy_connection_whatever_else_fails(self):
        from openagent_server.runtime_service import NativeRuntimeService

        class Part:
            def __init__(self, failure=None):
                self.failure, self.closed = failure, 0

            async def close(self):
                self.closed += 1
                if self.failure:
                    raise RuntimeError(self.failure)

        for failing in ("nothing", "project_tasks", "official_connectors", "runtime", "code_executor"):
            with self.subTest(failing=failing):
                policy = self.authorizer()
                bob = await self.context(policy, "bob")
                self.assertTrue(await policy.authorize(bob, "run.publish", SESSION))
                thread = self.worker(policy)._thread
                parts = {name: Part(name if name == failing else None)
                         for name in ("project_tasks", "official_connectors", "runtime", "code_executor")}
                service = SimpleNamespace(owner_learning=None, authorizer=policy, **parts)
                if failing == "nothing":
                    await NativeRuntimeService.close(service)
                else:
                    with self.assertRaisesRegex(RuntimeError, failing):
                        await NativeRuntimeService.close(service)
                if failing == "nothing":
                    self.assertEqual([part.closed for part in parts.values()], [1, 1, 1, 1])
                self.assertTrue(await ended(thread))
                self.assertIsNone(self.worker(policy).connection._connection)
                with self.assertRaisesRegex(ValueError, "no active connection"):
                    await policy.authorize(bob, "run.publish", SESSION)


class PolicyReaderTests(unittest.IsolatedAsyncioTestCase):
    """The reader on its own, over a small database in rollback-journal mode."""

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "policy.sqlite3"
        self.create(self.path, "first", "second")
        self.writer = sqlite3.connect(self.path, isolation_level=None)
        self.reader = _PolicyReader(self.path)
        self.worker = self.reader._worker

    async def asyncTearDown(self):
        await asyncio.wait_for(self.reader.close(), 120)
        self.writer.close()
        self.directory.cleanup()

    @staticmethod
    def create(path, *notes):
        with closing(sqlite3.connect(path)) as database:
            database.execute("CREATE TABLE note(value TEXT)")
            database.executemany("INSERT INTO note VALUES(?)", [(note,) for note in notes])
            database.commit()

    async def notes(self):
        return values(await asyncio.wait_for(self.reader.rows(NOTES), 30))

    def held(self, also=None):
        """A statement that runs until released, and the events around it."""
        entered, release = threading.Event(), threading.Event()

        def hold():
            entered.set()
            release.wait(60)
            return "held"

        def prepare(connection):
            connection.create_function("hold", 0, hold)
            if also is not None:
                also(connection)

        return entered, release, policy_connections(prepare)

    @unittest.skipUnless(OPEN_FILES_CAN_BE_RENAMED, "an open database cannot be replaced here")
    async def test_a_database_file_renamed_into_place_is_the_one_the_next_read_uses(self):
        replacement = self.path.with_name("next.sqlite3")
        self.create(replacement, "third")
        self.assertEqual(await self.notes(), ["first", "second"])
        os.replace(replacement, self.path)
        self.assertEqual(await self.notes(), ["third"])

    async def test_a_database_that_is_not_there_fails_the_read_until_it_exists(self):
        path = self.path.with_name("later.sqlite3")
        reader = _PolicyReader(path)
        try:
            for _ in range(2):
                with self.assertRaises(sqlite3.OperationalError):
                    await reader.rows(NOTES)
            self.assertFalse(path.exists())  # A read never creates the file.
            self.create(path, "now")
            self.assertEqual(values(await reader.rows(NOTES)), ["now"])
        finally:
            await reader.close()

    async def test_a_table_created_changed_or_dropped_by_a_writer_is_what_the_next_read_sees(self):
        self.assertEqual(await self.notes(), ["first", "second"])
        self.writer.execute("ALTER TABLE note ADD COLUMN extra TEXT DEFAULT 'more'")
        self.assertEqual([row["extra"] for row in await self.reader.rows("SELECT * FROM note")], ["more", "more"])
        self.writer.execute("CREATE TABLE other(value TEXT)")
        self.writer.execute("INSERT INTO other VALUES('new')")
        self.assertEqual(values(await self.reader.rows("SELECT value FROM other")), ["new"])
        self.writer.execute("DROP TABLE note")
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
            await self.reader.rows(NOTES)
        self.writer.execute("CREATE TABLE note(value TEXT)")
        self.assertEqual(await self.notes(), [])

    async def test_a_read_that_fails_while_fetching_closes_the_connection_and_the_next_read_starts_over(self):
        opened, closed, failures = [], [], [sqlite3.OperationalError("disk I/O error")]

        class Interrupted:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchall(self):
                self.cursor.fetchone()  # One row is out; the statement is still open.
                raise failures.pop()

            def close(self):
                self.cursor.close()

        class Unreliable(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = super().execute(sql, parameters)
                return Interrupted(cursor) if failures and sql == NOTES else cursor

            def close(self):
                closed.append(self)
                super().close()

        with policy_connections(opened.append, Unreliable):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O error"):
                await self.reader.rows(NOTES)
            self.assertEqual((len(opened), closed), (1, opened))
            self.assertIsNone(self.worker.connection._connection)
            self.writer.execute("DELETE FROM note WHERE value='first'")
            self.assertEqual(await self.notes(), ["second"])
            self.assertEqual(len(opened), 2)

    async def test_checks_waiting_on_a_locked_database_share_one_wait_and_a_later_check_gets_its_own(self):
        self.assertEqual(runtime_access._LOCK_WAIT, 5.0)  # What sqlite3 gives a connection by default.
        self.assertEqual(await self.notes(), ["first", "second"])
        wait = 1.0
        with mock.patch.object(runtime_access, "_LOCK_WAIT", wait):
            self.writer.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            answers = await asyncio.gather(*(self.reader.rows(NOTES) for _ in range(5)), return_exceptions=True)
            together = time.monotonic() - started
            for answer in answers:
                self.assertIsInstance(answer, sqlite3.OperationalError)
                self.assertIn("database is locked", str(answer))
            # Not five waits one after the other.
            self.assertGreaterEqual(together, wait * 0.9)
            self.assertLess(together, wait * 3)
            # The failure is not remembered: a check asking now waits its own time.
            started = time.monotonic()
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                await self.reader.rows(NOTES)
            self.assertGreaterEqual(time.monotonic() - started, wait * 0.9)
            self.writer.execute("DELETE FROM note WHERE value='first'")
            self.writer.execute("COMMIT")
            self.assertEqual(await self.notes(), ["second"])

    async def test_a_check_waiting_on_a_lock_is_answered_when_the_writer_finishes_in_time(self):
        with mock.patch.object(runtime_access, "_LOCK_WAIT", 20.0):
            self.writer.execute("BEGIN EXCLUSIVE")
            waiting = [asyncio.create_task(self.reader.rows(NOTES)) for _ in range(3)]
            await asyncio.sleep(0.3)
            self.assertFalse(any(task.done() for task in waiting))
            self.writer.execute("DELETE FROM note WHERE value='first'")
            self.writer.execute("COMMIT")
            for rows in await asyncio.wait_for(asyncio.gather(*waiting), 15):
                self.assertEqual(values(rows), ["second"])

    async def test_cancelling_a_check_that_waits_for_a_lock_frees_the_reader_for_the_next_check(self):
        self.assertEqual(await self.notes(), ["first", "second"])
        with mock.patch.object(runtime_access, "_LOCK_WAIT", 60.0):
            self.writer.execute("BEGIN EXCLUSIVE")
            waiting = asyncio.create_task(self.reader.rows(NOTES))
            while self.worker._running is None:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)
            self.assertFalse(waiting.done())
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            # Still locked, and the reader is no longer busy with that check.
            started = time.monotonic()
            while self.worker._running is not None:
                self.assertLess(time.monotonic() - started, 5)
                await asyncio.sleep(0.01)
            following = asyncio.create_task(self.reader.rows(NOTES))
            await asyncio.sleep(0.2)
            self.assertFalse(following.done())
            self.writer.execute("DELETE FROM note WHERE value='first'")
            self.writer.execute("COMMIT")
            self.assertEqual(values(await asyncio.wait_for(following, 5)), ["second"])

    async def test_cancelling_a_check_aborts_its_running_statement_and_the_next_check_is_answered(self):
        self.assertEqual(await self.notes(), ["first", "second"])
        kept = self.worker.connection._connection
        running = asyncio.create_task(self.reader.rows(ENDLESS))
        while self.worker._running is None:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # The statement itself is under way.
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        started = time.monotonic()
        self.writer.execute("DELETE FROM note WHERE value='first'")
        self.assertEqual(values(await asyncio.wait_for(self.reader.rows(NOTES), 10)), ["second"])
        self.assertLess(time.monotonic() - started, 5)
        # The aborted statement's connection was not kept.
        self.assertIsNot(self.worker.connection._connection, kept)

    async def test_a_check_cancelled_while_it_queues_is_never_run_and_disturbs_no_other_check(self):
        statements = []
        entered, release, connections = self.held(
            lambda connection: connection.set_trace_callback(statements.append))
        with connections:
            first = asyncio.create_task(self.reader.rows("SELECT hold() AS value"))
            self.assertTrue(await asyncio.to_thread(entered.wait, 20))
            thread = self.worker._thread
            queued = asyncio.create_task(self.reader.rows(NOTES))
            await asyncio.sleep(0.05)
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
            release.set()
            # The statement of the other check was not aborted.
            self.assertEqual(values(await asyncio.wait_for(first, 20)), ["held"])
            self.assertEqual(statements.count(NOTES), 0)
            self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(statements.count(NOTES), 1)
            self.assertIs(self.worker._thread, thread)
            self.assertTrue(thread.is_alive())

    async def test_closing_answers_the_reads_already_asked_and_refuses_the_ones_after(self):
        entered, release, connections = self.held()
        with connections:
            first = asyncio.create_task(self.reader.rows("SELECT hold() AS value"))
            self.assertTrue(await asyncio.to_thread(entered.wait, 20))
            thread = self.worker._thread
            queued = [asyncio.create_task(self.reader.rows(NOTES)) for _ in range(3)]
            await asyncio.sleep(0.05)
            closing_reader = asyncio.create_task(self.reader.close())
            await asyncio.sleep(0.05)
            self.assertFalse(closing_reader.done())
            with self.assertRaisesRegex(ValueError, "no active connection"):
                await asyncio.wait_for(self.reader.rows(NOTES), 20)
            release.set()
            self.assertEqual(values(await asyncio.wait_for(first, 20)), ["held"])
            for rows in await asyncio.wait_for(asyncio.gather(*queued), 20):
                self.assertEqual(values(rows), ["first", "second"])
            await asyncio.wait_for(closing_reader, 20)
            self.assertTrue(await ended(thread))
            self.assertIsNone(self.worker.connection._connection)

    async def test_a_read_queued_behind_a_stop_signal_fails_and_does_not_wait_forever(self):
        entered, release, connections = self.held()
        with connections:
            first = asyncio.create_task(self.reader.rows("SELECT hold() AS value"))
            self.assertTrue(await asyncio.to_thread(entered.wait, 20))
            thread = self.worker._thread
            self.worker.jobs.put(None)  # As when the reader is no longer referenced.
            behind = asyncio.create_task(self.reader.rows(NOTES))
            await asyncio.sleep(0.05)
            release.set()
            self.assertEqual(values(await asyncio.wait_for(first, 20)), ["held"])
            with self.assertRaisesRegex(ValueError, "no active connection"):
                await asyncio.wait_for(behind, 20)
            self.assertTrue(await ended(thread))
            with self.assertRaisesRegex(ValueError, "no active connection"):
                await asyncio.wait_for(self.reader.rows(NOTES), 20)
            await asyncio.wait_for(self.reader.close(), 20)

    async def test_a_reading_thread_that_fails_refuses_its_checks_and_leaves_none_waiting(self):
        reported = []
        with mock.patch.object(runtime_access, "_IDLE_RELEASE", "not a number"), \
                mock.patch.object(threading, "excepthook", reported.append):
            with self.assertRaisesRegex(ValueError, "no active connection"):
                await asyncio.wait_for(self.reader.rows(NOTES), 20)
            for _ in range(500):  # The failure itself is reported, not swallowed.
                if reported:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual([report.exc_type for report in reported], [TypeError])
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await asyncio.wait_for(self.reader.rows(NOTES), 20)
        self.assertIsNone(self.worker._thread)

    async def test_closing_from_another_thread_leaves_no_read_unanswered(self):
        self.assertEqual(await self.notes(), ["first", "second"])
        thread = self.worker._thread

        async def asking():
            answered = 0
            while answered < 1000000:
                try:
                    rows = await asyncio.wait_for(self.reader.rows(NOTES), 20)
                except ValueError as refused:
                    return answered, str(refused)
                self.assertEqual(values(rows), ["first", "second"])
                answered += 1
                await asyncio.sleep(0)

        checks = [asyncio.create_task(asking()) for _ in range(4)]
        await asyncio.sleep(0.01)
        await asyncio.to_thread(lambda: asyncio.run(self.reader.close()))
        for answered, refusal in await asyncio.wait_for(asyncio.gather(*checks), 60):
            self.assertEqual(refusal, "no active connection")
        self.assertTrue(await ended(thread))


if __name__ == "__main__":
    unittest.main()
