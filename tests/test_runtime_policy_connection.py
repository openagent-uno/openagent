"""The authorizer keeps one read-only policy connection; every check still reads the latest state."""
import asyncio
from contextlib import closing, contextmanager
import gc
import json
import mmap
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from openagent_core.contracts import ExecutionContext, PrincipalRef, ResourceRef, RunRequest
from openagent_core.engine import MemoryDB
from openagent_identity.auth.middleware import NetworkAuthState
from openagent_identity.coordinator.store import CoordinatorStore
from openagent_storage_sqlite import SqliteRuntimeStore
from openagent_server import runtime_access
from openagent_server.runtime_access import NativeRuntimeAuthorizer, _PolicyReader

# Windows refuses to rename or replace a file that SQLite has open.
OPEN_FILES_CAN_BE_RENAMED = os.name != "nt"
# How long a file's times must have been seen before they prove anything (see _PolicyConnection._look).
STAMP_STEP = runtime_access._STAMP_STEP
# Whether the product keeps the connection on this host, as decided before any test changed it.
KEPT_ON_THIS_HOST = runtime_access._TRUE_CHANGE_TIME


def settled_at_once(test):
    """Keep the connection from its first statement, on every host; the tests of the wait and of the hosts undo it."""
    for name, value in (("_STAMP_STEP", 0.0), ("_TRUE_CHANGE_TIME", True)):
        patch = mock.patch.object(runtime_access, name, value)
        patch.start()
        test.addCleanup(patch.stop)


class Clock:
    """The clock the step is counted on, moved by the test alone."""

    def __init__(self, test):
        self.now = time.monotonic()
        patch = mock.patch.object(runtime_access, "_clock", lambda: self.now)
        patch.start()
        test.addCleanup(patch.stop)

    def wait(self, seconds):
        self.now += seconds


class Shown:
    """The status of a file, with the given fields in place of its own."""

    def __init__(self, status, **fields):
        self._status = status
        self.__dict__.update(fields)

    def __getattr__(self, name):
        return getattr(self._status, name)


def times_moved(moved):
    """A file's status with its time of writing and its time of change passed through ``moved``."""
    return lambda status: Shown(status, st_mtime_ns=moved(status.st_mtime_ns), st_ctime_ns=moved(status.st_ctime_ns))


@contextmanager
def status_of(name, shown):
    """While this runs ``os.stat`` answers ``shown(status)`` for the file called ``name``, the truth for any other."""
    real = os.stat

    def stat(target, *args, **kwargs):
        status = real(target, *args, **kwargs)
        if isinstance(target, (str, os.PathLike)) and os.path.basename(os.fspath(target)) == name:
            return shown(status)
        return status

    with mock.patch.object(os, "stat", stat):
        yield


def open_descriptors():
    """How many descriptors this process holds, where the system lists them."""
    for listing in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(listing):
            return len(os.listdir(listing))
    raise unittest.SkipTest("this system does not list the descriptors of a process")


class Request(dict):
    def __init__(self, gateway, handle, device=None, epoch=1):
        certificate = SimpleNamespace(network_id="network", handle=handle, device_pubkey=device,
                                      device_pubkey_hex=device.hex() if device else f"device-{handle}",
                                      capabilities=())
        super().__init__(device_cert=certificate, network_id="network", user_handle=handle,
                         client_id=certificate.device_pubkey_hex, auth_kind="device_cert",
                         device_auth_epoch=epoch)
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


class Jobs:
    """The reading thread's queue, with a pause before a read is put and a call when none is found."""

    def __init__(self, jobs, before_put=None, on_empty=None):
        self.jobs, self.before_put, self.on_empty = jobs, before_put, on_empty

    def put(self, item):
        if item is not None and self.before_put is not None:
            self.before_put()
        self.jobs.put(item)

    def get(self, timeout=None):
        try:
            return self.jobs.get(timeout=timeout)
        except queue.Empty:
            if self.on_empty is not None:
                self.on_empty()
            raise

    def get_nowait(self):
        return self.jobs.get_nowait()

    def empty(self):
        return self.jobs.empty()


class KeptPolicyConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settled_at_once(self)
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

    def fold(self, writer=None):
        """Move every commit from the write-ahead log into the database file."""
        busy, _log, _moved = (writer or self.writer).execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        self.assertEqual(busy, 0)

    def grant_on_a_connection_of_its_own(self):
        """What a connection opened for this one check reads."""
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute("SELECT permission FROM resource_acl WHERE principal_id='bob'").fetchall()

    async def an_earlier_copy_without_the_grant(self):
        backup = self.path.with_name("backup.sqlite3")
        self.writer.execute(REVOKE_BOB)
        self.fold()
        shutil.copyfile(self.path, backup)
        self.writer.execute(GRANT_BOB)
        self.fold()
        self.assertEqual(os.path.getsize(backup), os.path.getsize(self.path))
        return backup

    def write_over_the_database_file(self, backup):
        file = os.stat(self.path).st_ino
        shutil.copyfile(backup, self.path)
        self.assertEqual(os.stat(self.path).st_ino, file)
        self.assertEqual(self.grant_on_a_connection_of_its_own(), [])

    async def test_an_earlier_copy_written_over_the_database_file_is_what_the_very_next_check_reads(self):
        """The store and a writer stay connected, the log is folded: only the file's contents change."""
        backup = await self.an_earlier_copy_without_the_grant()
        opened = []
        with policy_connections(opened.append):
            await asyncio.sleep(0.05)
            for _ in range(5):
                self.assertTrue(await self.allowed())
            self.assertEqual(len(opened), 1)  # A kept connection, as in production.
            await asyncio.sleep(0.05)
            self.write_over_the_database_file(backup)
            before = len(opened)
            self.assertFalse(await self.allowed())
            self.assertEqual(len(opened), before + 1)  # Opened again once, for the whole check.

    async def test_an_earlier_copy_written_the_moment_after_a_check_is_what_the_next_check_reads(self):
        """No pause anywhere: the file's times may not have moved between the check and the copy."""
        backup = await self.an_earlier_copy_without_the_grant()
        with mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP):
            for _ in range(10):
                self.assertTrue(await self.allowed())
                self.write_over_the_database_file(backup)
                self.assertFalse(await self.allowed())
                # Granted again on a connection that has read nothing of the file it replaces.
                with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
                    writer.execute(GRANT_BOB)
                    self.fold(writer)

    async def test_a_database_file_changed_a_moment_ago_costs_one_open_for_each_check(self):
        """As in the seconds after a checkpoint. A check made several statements on its own connection too."""
        self.fold()
        clock = Clock(self)
        statements = []
        opened = []
        with policy_connections(lambda connection: (opened.append(connection),
                                                    connection.set_trace_callback(statements.append))), \
                mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP):
            for _ in range(5):
                self.assertTrue(await self.allowed())
                clock.wait(STAMP_STEP / 10)
            self.assertEqual(len(opened), 5)
            self.assertGreater(len([sql for sql in statements if "shrink_memory" not in sql]), 5 * 2)
            clock.wait(STAMP_STEP)
            for _ in range(5):
                self.assertTrue(await self.allowed())
            self.assertEqual(len(opened), 6)  # Once more, and that one is kept.

    @unittest.skipIf(os.name == "nt", "a file's times can all be set back here")
    async def test_an_earlier_copy_given_the_size_and_time_of_the_file_it_replaces_is_still_noticed(self):
        """As a restore that keeps the time of change does: only the time of the write itself moves."""
        backup = await self.an_earlier_copy_without_the_grant()
        opened = []
        with policy_connections(opened.append):
            await asyncio.sleep(0.05)
            for _ in range(3):
                self.assertTrue(await self.allowed())
            before = os.stat(self.path)
            await asyncio.sleep(0.05)
            self.write_over_the_database_file(backup)
            os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = os.stat(self.path)
            self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
            opens = len(opened)
            self.assertFalse(await self.allowed())
            self.assertEqual(len(opened), opens + 1)  # The time of change alone had the connection opened again.

    async def outcome(self, context=None):
        """What the check answers, or how it fails."""
        try:
            return await self.allowed(context)
        except sqlite3.Error as error:
            return type(error).__name__

    async def test_a_log_written_over_with_an_earlier_copy_of_the_same_length_is_what_the_very_next_check_reads(self):
        """As a restore in place of the log alone: same file, same header, same length, and the index knows nothing."""
        log = Path(str(self.path) + "-wal")
        self.writer.execute("PRAGMA wal_autocheckpoint=0")
        self.writer.execute("CREATE TABLE filler(value TEXT)")
        self.writer.execute("BEGIN")
        self.writer.executemany("INSERT INTO filler VALUES(?)", [("x" * 500,) for _ in range(2000)])
        self.writer.execute("COMMIT")
        busy, frames, moved = self.writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        self.assertEqual((busy, frames), (0, moved))
        length = os.path.getsize(log)
        self.writer.execute(REVOKE_BOB)  # The first commit after that starts the log over; its length stays.
        earlier = log.read_bytes()
        self.writer.execute(GRANT_BOB)
        opened = []
        with policy_connections(opened.append):
            for _ in range(3):
                self.assertTrue(await self.allowed())
            self.assertEqual(len(opened), 1)  # A kept connection, as in production.
            before, current = os.stat(log), log.read_bytes()
            with open(log, "r+b") as file:
                file.write(earlier)
            try:
                after = os.stat(log)
                self.assertEqual((after.st_ino, after.st_size, log.read_bytes()[:32]),
                                 (before.st_ino, length, current[:32]))
                kept = await self.outcome()
                with mock.patch.object(runtime_access, "_TRUE_CHANGE_TIME", False):
                    on_a_connection_of_its_own = await self.outcome()
            finally:
                with open(log, "r+b") as file:  # What the index counts is in the log again, for the store to close on.
                    file.write(current)
        self.assertIsNot(kept, True)
        self.assertEqual(kept, on_a_connection_of_its_own)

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


class PolicyReaderTests(unittest.IsolatedAsyncioTestCase):
    """The reader on its own, over a small database in rollback-journal mode."""

    async def asyncSetUp(self):
        settled_at_once(self)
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

    async def test_a_file_whose_times_were_seen_for_less_than_a_step_is_opened_for_every_check(self):
        clock = Clock(self)
        opened = []
        with policy_connections(opened.append), mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP):
            for _ in range(3):  # Reads that belong to no check.
                self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 3)
            one, other = object(), object()
            for check, opens in ((one, 4), (other, 5), (one, 6)):
                for _ in range(3):  # The statements of one check share the connection opened for it.
                    self.assertEqual(values(await self.reader.rows(NOTES, (), check)), ["first", "second"])
                self.assertEqual(len(opened), opens)
            # Also within a check, a file that has visibly changed is opened again.
            self.writer.execute("DELETE FROM note WHERE value='first'")
            self.assertEqual(values(await self.reader.rows(NOTES, (), one)), ["second"])
            self.assertEqual(len(opened), 7)
            clock.wait(STAMP_STEP * 0.9)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["second"])
            self.assertEqual(len(opened), 10)
            clock.wait(STAMP_STEP * 0.1)
            for _ in range(5):
                self.assertEqual(await self.notes(), ["second"])
            # Opened once more, on times seen for a whole step, and kept.
            self.assertEqual(len(opened), 11)
            clock.wait(STAMP_STEP * 10)
            self.writer.execute("INSERT INTO note VALUES('first')")
            # Times that have just moved start their own step, however long the earlier ones were seen.
            for _ in range(3):
                self.assertEqual(await self.notes(), ["second", "first"])
            self.assertEqual(len(opened), 14)
            clock.wait(STAMP_STEP)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["second", "first"])
            self.assertEqual(len(opened), 15)

    async def test_the_step_is_counted_while_the_reader_is_idle_too(self):
        clock = Clock(self)
        opened = []
        with policy_connections(opened.append), mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP), \
                mock.patch.object(runtime_access, "_IDLE_RELEASE", 0.05):
            self.assertEqual(await self.notes(), ["first", "second"])
            self.assertTrue(await ended(self.worker._thread))
            self.assertIsNone(self.worker.connection._connection)
            clock.wait(STAMP_STEP)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second"])
        self.assertEqual(len(opened), 2)

    @unittest.skipIf(os.name == "nt", "a file's times can all be set back here")
    async def test_a_file_written_just_now_with_an_old_time_of_writing_is_not_relied_on_either(self):
        clock = Clock(self)
        opened = []
        with policy_connections(opened.append), mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP):
            self.assertEqual(await self.notes(), ["first", "second"])
            clock.wait(STAMP_STEP)
            long_ago = time.time() - 86400
            os.utime(self.path, (long_ago, long_ago))
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second"])
        self.assertEqual(len(opened), 4)

    async def test_a_file_system_whose_clock_is_behind_is_not_relied_on_any_sooner(self):
        """Its newest file looks ten seconds old. The step runs from when this process first saw the times."""
        step = 2 * 10 ** 9
        clock = Clock(self)
        opened = []
        with policy_connections(opened.append), mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP), \
                status_of(self.path.name, times_moved(lambda ns: (ns - 5 * step) // step * step)):
            self.writer.execute("INSERT INTO note VALUES('third')")
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second", "third"])
            self.assertEqual(len(opened), 3)
            clock.wait(STAMP_STEP)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second", "third"])
            self.assertEqual(len(opened), 4)

    async def test_a_file_system_whose_clock_is_ahead_is_relied_on_after_the_same_step(self):
        """Its files look written tomorrow. That is no reason to open for every check until tomorrow."""
        clock = Clock(self)
        opened = []
        with policy_connections(opened.append), mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP), \
                status_of(self.path.name, times_moved(lambda ns: ns + 86400 * 10 ** 9)):
            for _ in range(2):
                self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 2)
            clock.wait(STAMP_STEP)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 3)

    async def test_each_of_the_size_the_time_of_writing_and_the_time_of_change_has_the_connection_opened_again(self):
        first = os.stat(self.path)
        cases = (
            ("only the size moved", dict(st_mtime_ns=first.st_mtime_ns, st_ctime_ns=first.st_ctime_ns),
             lambda: self.writer.executemany("INSERT INTO note VALUES(?)", [("x" * 900,) for _ in range(50)])),
            ("only the time of writing moved", dict(st_size=first.st_size, st_ctime_ns=first.st_ctime_ns),
             lambda: self.writer.execute("INSERT INTO note VALUES('more')")),
            ("only the time of change moved", dict(st_size=first.st_size, st_mtime_ns=first.st_mtime_ns),
             lambda: self.writer.execute("INSERT INTO note VALUES('more')")),
            ("only the file itself is another",
             dict(st_size=first.st_size, st_mtime_ns=first.st_mtime_ns, st_ctime_ns=first.st_ctime_ns),
             lambda: os.replace(replacement, self.path)),
        )
        replacement = self.path.with_name("next.sqlite3")
        self.create(replacement, "third")
        for name, unmoved, write in cases:
            if name == "only the time of change moved" and not KEPT_ON_THIS_HOST:
                continue  # This host has no such time.
            if name == "only the file itself is another" and not OPEN_FILES_CAN_BE_RENAMED:
                continue
            opened = []
            with self.subTest(name), policy_connections(opened.append), \
                    status_of(self.path.name, lambda status: Shown(status, **unmoved)):
                await self.notes()
                await self.notes()
                opens = len(opened)
                await asyncio.sleep(0.05)
                write()
                await self.notes()
                self.assertEqual(len(opened), opens + 1)

    def test_the_connection_is_kept_only_where_a_time_moves_with_every_write(self):
        self.assertTrue(runtime_access._moves_with_every_write("posix"))
        self.assertFalse(runtime_access._moves_with_every_write("nt"))
        self.assertEqual(KEPT_ON_THIS_HOST, os.name != "nt")

    async def test_where_no_time_moves_with_every_write_every_check_opens_its_own_connection(self):
        """As before the connection was kept: nothing on such a host tells that a file was written over."""
        opened = []
        looked = mock.Mock(side_effect=AssertionError("the files were looked at"))
        with policy_connections(opened.append), mock.patch.object(runtime_access, "_TRUE_CHANGE_TIME", False), \
                mock.patch.object(runtime_access._PolicyConnection, "_look", looked):
            for _ in range(3):  # Reads that belong to no check.
                self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 3)
            one, other = object(), object()
            for check, opens in ((one, 4), (other, 5), (one, 6)):
                for _ in range(3):  # The statements of one check share the connection opened for it.
                    self.assertEqual(values(await self.reader.rows(NOTES, (), check)), ["first", "second"])
                self.assertEqual(len(opened), opens)
            with self.assertRaises(sqlite3.OperationalError):
                await self.reader.rows("SELECT missing FROM nowhere", (), one)
            # A statement that failed closed the connection of its check, here too.
            self.assertEqual(values(await self.reader.rows(NOTES, (), one)), ["first", "second"])
            self.assertEqual(len(opened), 7)
        looked.assert_not_called()

    @unittest.skipUnless(OPEN_FILES_CAN_BE_RENAMED, "an open database cannot be replaced here")
    async def test_a_file_put_in_place_while_a_statement_runs_is_the_one_the_next_statement_reads(self):
        """What the connection was opened on is what was seen before it was opened, not after it answered."""
        replacement = self.path.with_name("next.sqlite3")
        self.create(replacement, "third")
        pending = [lambda: os.replace(replacement, self.path)]

        class Overtaken(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                cursor = super().execute(sql, parameters)
                if sql == NOTES and pending:
                    pending.pop()()
                return cursor

        with policy_connections(factory=Overtaken):
            self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(await self.notes(), ["third"])

    async def test_a_lock_reported_with_an_extended_code_is_waited_for_like_any_other(self):
        tried = []

        class Recovering(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql != NOTES:
                    return super().execute(sql, parameters)
                tried.append(sql)
                if len(tried) <= 2:
                    error = sqlite3.OperationalError("database is locked")
                    error.sqlite_errorcode = getattr(sqlite3, "SQLITE_BUSY_RECOVERY", 261)
                    raise error
                return super().execute(sql, parameters)

        with policy_connections(factory=Recovering):
            self.assertEqual(await self.notes(), ["first", "second"])
        self.assertEqual(tried, [NOTES] * 3)

    async def test_a_connection_that_cannot_give_up_its_pages_fails_the_read_and_is_not_used_again(self):
        """Pages it still held would answer the next statement in place of the files."""
        opened, failures = [], [sqlite3.OperationalError("out of memory")]

        class Holding(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if failures and "shrink_memory" in sql:
                    raise failures.pop()
                return super().execute(sql, parameters)

        with policy_connections(opened.append, Holding):
            with self.assertRaisesRegex(sqlite3.OperationalError, "out of memory"):
                await self.reader.rows(NOTES)
            self.assertIsNone(self.worker.connection._connection)
            self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 2)

    async def test_a_file_that_could_not_be_looked_at_starts_its_step_over_when_it_is_back(self):
        """What it was while it could not be seen is not known, whatever its times say afterwards."""
        clock = Clock(self)
        opened, hidden = [], []

        def shown(status):
            if hidden:
                raise PermissionError(13, "Permission denied")
            return status

        with policy_connections(opened.append), mock.patch.object(runtime_access, "_STAMP_STEP", STAMP_STEP), \
                status_of(self.path.name, shown):
            await self.notes()
            clock.wait(STAMP_STEP)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 2)
            hidden.append(True)
            self.assertEqual(await self.notes(), ["first", "second"])  # Opened for this read alone.
            self.assertEqual(len(opened), 3)
            hidden.clear()
            for opens in (4, 5, 6):
                self.assertEqual(await self.notes(), ["first", "second"])
                self.assertEqual(len(opened), opens)
            clock.wait(STAMP_STEP)
            for _ in range(3):
                self.assertEqual(await self.notes(), ["first", "second"])
            self.assertEqual(len(opened), 7)

    async def test_a_close_that_runs_out_of_time_still_closes_and_the_next_close_waits_for_it(self):
        reported = []
        self.assertEqual(await self.notes(), ["first", "second"])
        thread = self.worker._thread
        with mock.patch.object(runtime_access, "_LOCK_WAIT", 60.0), \
                mock.patch.object(threading, "excepthook", reported.append):
            self.writer.execute("BEGIN EXCLUSIVE")
            waiting = asyncio.create_task(self.reader.rows(NOTES))
            while self.worker._running is None:
                await asyncio.sleep(0.01)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.reader.close(), 0.2)
            with self.assertRaisesRegex(ValueError, "no active connection"):
                await self.reader.rows(NOTES)
            again = asyncio.create_task(self.reader.close())
            await asyncio.sleep(0.2)
            self.assertFalse(again.done())  # The read asked before closing is still answered first.
            self.writer.execute("DELETE FROM note WHERE value='first'")
            self.writer.execute("COMMIT")
            self.assertEqual(values(await asyncio.wait_for(waiting, 20)), ["second"])
            await asyncio.wait_for(again, 20)  # Nobody cancelled this one.
            self.assertTrue(await ended(thread))
        self.assertEqual(reported, [])
        self.assertIsNone(self.worker.connection._connection)
        with self.assertRaisesRegex(ValueError, "no active connection"):
            await self.reader.rows(NOTES)
        await asyncio.wait_for(self.reader.close(), 20)

    async def test_a_read_asked_while_the_idle_thread_gives_up_is_not_left_behind(self):
        entered, release = threading.Event(), threading.Event()

        def pause():
            entered.set()
            release.wait(20)

        with mock.patch.object(runtime_access, "_IDLE_RELEASE", 0.2):
            self.worker.jobs = Jobs(self.worker.jobs, before_put=pause)
            asking = asyncio.create_task(asyncio.to_thread(self.worker.ask, NOTES, ()))
            self.assertTrue(await asyncio.to_thread(entered.wait, 20))
            await asyncio.sleep(0.6)  # The thread finds nothing to do and decides to end.
            release.set()
            read = await asking
            self.assertEqual(values(await asyncio.wait_for(asyncio.wrap_future(read.done), 5)), ["first", "second"])

    async def test_a_read_asked_before_closing_is_ahead_of_the_stop_signal(self):
        entered, release = threading.Event(), threading.Event()

        def pause():
            entered.set()
            release.wait(20)

        self.worker.jobs = Jobs(self.worker.jobs, before_put=pause)
        asking = asyncio.create_task(asyncio.to_thread(self.worker.ask, NOTES, ()))
        self.assertTrue(await asyncio.to_thread(entered.wait, 20))
        closing_worker = asyncio.create_task(asyncio.to_thread(self.worker.close))
        await asyncio.sleep(0.3)
        release.set()
        read = await asking
        self.assertEqual(values(await asyncio.wait_for(asyncio.wrap_future(read.done), 5)), ["first", "second"])
        await asyncio.wait_for(asyncio.wrap_future(await closing_worker), 20)

    async def test_a_read_that_arrives_as_the_idle_thread_gives_up_is_answered_by_it(self):
        asked = []

        def arrive():
            if not asked:
                asked.append(self.worker.ask(NOTES, ()))

        with mock.patch.object(runtime_access, "_IDLE_RELEASE", 0.1):
            self.worker.jobs = Jobs(self.worker.jobs, on_empty=arrive)
            self.assertEqual(await self.notes(), ["first", "second"])
            for _ in range(500):
                if asked:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(values(await asyncio.wait_for(asyncio.wrap_future(asked[0].done), 5)),
                             ["first", "second"])

    async def test_a_cancelled_check_never_aborts_the_statement_of_the_check_behind_it(self):
        events = {name: (threading.Event(), threading.Event()) for name in ("first", "second")}

        def hold(name):
            entered, release = events[name]
            entered.set()
            release.wait(60)
            return "held"

        interrupt = self.worker.connection.interrupt

        def interrupt_late():
            # The cancelled statement ends on its own just before it would be
            # aborted; the check behind it is the next thing the thread runs.
            events["first"][1].set()
            events["second"][0].wait(1)
            interrupt()
            events["second"][1].set()

        with policy_connections(lambda connection: connection.create_function("hold", 1, hold)), \
                mock.patch.object(self.worker.connection, "interrupt", interrupt_late):
            first = asyncio.create_task(self.reader.rows("SELECT hold('first') AS value"))
            self.assertTrue(await asyncio.to_thread(events["first"][0].wait, 20))
            second = asyncio.create_task(self.reader.rows("SELECT hold('second') AS value"))
            await asyncio.sleep(0.05)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(values(await asyncio.wait_for(second, 20)), ["held"])


READ_IN_A_PROCESS_OF_ITS_OWN = """
import json, sqlite3, sys
try:
    connection = sqlite3.connect(sys.argv[1], uri=True)
    print(json.dumps([row[0] for row in connection.execute(sys.argv[2])]))
except sqlite3.Error as error:
    print(json.dumps(type(error).__name__ + ": " + str(error)))
"""
# The write fails when the change left the database unusable; what is read afterwards is compared all the same.
WRITE_IN_A_PROCESS_OF_ITS_OWN = """
import sqlite3, sys
try:
    connection = sqlite3.connect(sys.argv[1], isolation_level=None)
    connection.execute("INSERT INTO note VALUES('later')")
    connection.close()
except sqlite3.Error:
    pass
"""


# Refused while another process is in a write transaction, in either journal mode.
TAKE_THE_WRITE_LOCK_IN_A_PROCESS_OF_ITS_OWN = """
import json, sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=0)
try:
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("INSERT INTO note VALUES('taken')")
    connection.execute("COMMIT")
    print(json.dumps("taken"))
except sqlite3.OperationalError as error:
    print(json.dumps(str(error)))
"""
# Ends without closing, so the log stays as the statements left it.
WRITE_AND_LEAVE_THE_LOG_IN_A_PROCESS_OF_ITS_OWN = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1], isolation_level=None)
connection.execute("PRAGMA wal_autocheckpoint=0")
for statement in sys.argv[2:]:
    connection.execute(statement).fetchall()
sys.stdout.flush()
os._exit(0)
"""


def beside(path, suffix):
    return Path(str(path) + suffix)


def copy_over(source, target):
    shutil.copyfile(source, target)


def rename_over(source, target):
    incoming = target.with_name(target.name + ".incoming")
    shutil.copyfile(source, incoming)
    os.replace(incoming, target)


class ChangedFilesTests(unittest.IsolatedAsyncioTestCase):
    """The database, its write-ahead log or the log's index changed by something other than SQLite.

    The kept connection must answer as a connection opened for the check
    alone. While another connection of this process stays on the database,
    that is a new connection here (the connections of one process share the
    log's index). When the kept connection is the only one here, it is a new
    connection in a process of its own, which nothing kept can influence.
    """

    # (what happens, the change, whether another process then commits a row)
    CHANGES = (
        ("the database file is overwritten", lambda path, other: copy_over(other, path), False),
        ("the database file is renamed into place", lambda path, other: rename_over(other, path), False),
        ("the log is removed", lambda path, other: os.remove(beside(path, "-wal")), False),
        ("the log is emptied", lambda path, other: os.truncate(beside(path, "-wal"), 0), False),
        ("the log is overwritten",
         lambda path, other: copy_over(beside(other, "-wal"), beside(path, "-wal")), False),
        ("the log is renamed into place",
         lambda path, other: rename_over(beside(other, "-wal"), beside(path, "-wal")), False),
        ("the index is removed", lambda path, other: os.remove(beside(path, "-shm")), False),
        ("the index is renamed into place",
         lambda path, other: rename_over(beside(other, "-shm"), beside(path, "-shm")), False),
        ("the log and the index are removed",
         lambda path, other: [os.remove(beside(path, suffix)) for suffix in ("-wal", "-shm")], False),
        ("all three are overwritten",
         lambda path, other: [copy_over(beside(other, suffix), beside(path, suffix))
                              for suffix in ("", "-wal", "-shm")], False),
        ("all three are renamed into place",
         lambda path, other: [rename_over(beside(other, suffix), beside(path, suffix))
                              for suffix in ("", "-wal", "-shm")], False),
        ("the database file is overwritten and the log and the index are removed",
         lambda path, other: [copy_over(other, path), os.remove(beside(path, "-wal")),
                              os.remove(beside(path, "-shm"))], False),
        ("nothing is changed and another process writes", lambda path, other: None, True),
        ("the log is replaced by a copy of itself and another process writes",
         lambda path, other: rename_over(beside(path, "-wal"), beside(path, "-wal")), True),
        ("the log is removed and another process writes",
         lambda path, other: os.remove(beside(path, "-wal")), True),
        ("the index is removed and another process writes",
         lambda path, other: os.remove(beside(path, "-shm")), True),
        ("the log and the index are removed and another process writes",
         lambda path, other: [os.remove(beside(path, suffix)) for suffix in ("-wal", "-shm")], True),
    )

    def setUp(self):
        settled_at_once(self)

    @staticmethod
    def database(path, *notes, folded):
        writer = sqlite3.connect(path, isolation_level=None)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE note(value TEXT)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for note in notes:
            writer.execute("INSERT INTO note VALUES(?)", (note,))
        if folded:
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return writer

    @staticmethod
    def on_a_connection_of_its_own(path):
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                return [row[0] for row in connection.execute(NOTES)]
        except sqlite3.Error as error:
            return f"{type(error).__name__}: {error}"

    @staticmethod
    def in_a_process_of_its_own(script, *arguments):
        done = subprocess.run([sys.executable, "-c", script, *arguments],
                              capture_output=True, text=True, timeout=120)
        if done.returncode:
            raise AssertionError(done.stderr)
        return json.loads(done.stdout) if done.stdout.strip() else None

    @staticmethod
    async def on_the_kept_connection(reader):
        try:
            return values(await asyncio.wait_for(reader.rows(NOTES), 60))
        except sqlite3.Error as error:
            return f"{type(error).__name__}: {error}"

    async def answers(self, change, *, folded, writer_stays, another_process_writes, other_notes=("old",)):
        """What the kept connection and the connections opened for one check read after ``change``."""
        with tempfile.TemporaryDirectory() as directory:
            path, other = Path(directory) / "policy.sqlite3", Path(directory) / "other.sqlite3"
            source = self.database(other, *other_notes, folded=folded)  # Stays open, so its log and index exist.
            writer = self.database(path, "old", "new", folded=folded)
            reader = _PolicyReader(path)
            try:
                self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new"])
                if not writer_stays:
                    writer.close()
                    writer = None
                await asyncio.sleep(0.02)
                change(path, other)
                if another_process_writes:
                    await asyncio.to_thread(self.in_a_process_of_its_own, WRITE_IN_A_PROCESS_OF_ITS_OWN, str(path))
                here_before = self.on_a_connection_of_its_own(path)
                opened = []
                with policy_connections(opened.append):
                    kept = await self.on_the_kept_connection(reader)
                # How often the kept connection was opened again for that read.
                self.opens = len(opened)
                here = self.on_a_connection_of_its_own(path)
                elsewhere = await asyncio.to_thread(
                    self.in_a_process_of_its_own, READ_IN_A_PROCESS_OF_ITS_OWN,
                    path.as_uri() + "?mode=ro", NOTES)
                # With the kept connection closed as well: when the writer has
                # gone too, nothing is on the database and that process is alone.
                await reader.close()
                self.alone = await asyncio.to_thread(
                    self.in_a_process_of_its_own, READ_IN_A_PROCESS_OF_ITS_OWN,
                    path.as_uri() + "?mode=ro", NOTES)
                return here_before, kept, here, elsewhere
            finally:
                await reader.close()
                for connection in (writer, source):
                    if connection is not None:
                        try:
                            connection.close()
                        except sqlite3.Error:
                            pass  # Its files were changed under it; the directory goes away next.

    @unittest.skipUnless(OPEN_FILES_CAN_BE_RENAMED, "open database files cannot be replaced or removed here")
    async def test_the_kept_connection_answers_as_a_connection_opened_for_the_check(self):
        for name, change, another_process_writes in self.CHANGES:
            for folded in (True, False):
                for writer_stays in (True, False):
                    with self.subTest(name, log_folded=folded, writer_stays=writer_stays):
                        here_before, kept, here, elsewhere = await self.answers(
                            change, folded=folded, writer_stays=writer_stays,
                            another_process_writes=another_process_writes)
                        self.assertEqual(kept, here)
                        if writer_stays:
                            self.assertEqual(kept, here_before)
                        else:
                            self.assertEqual(kept, elsewhere)
                            self.assertEqual(kept, self.alone)

    @unittest.skipUnless(OPEN_FILES_CAN_BE_RENAMED, "an open log cannot be removed here")
    async def test_a_log_that_is_gone_is_not_taken_for_the_one_seen_before(self):
        """The very next read finds no log under the name; a connection opened after it would create one."""
        for folded in (True, False):
            with self.subTest(log_folded=folded), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "policy.sqlite3"
                writer = self.database(path, "old", "new", folded=folded)
                reader = _PolicyReader(path)
                try:
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new"])
                    os.remove(beside(path, "-wal"))
                    opened = []
                    with policy_connections(opened.append):
                        kept = await self.on_the_kept_connection(reader)
                    self.assertEqual(len(opened), 1)
                    self.assertEqual(kept, self.on_a_connection_of_its_own(path))
                finally:
                    await reader.close()
                    try:
                        writer.close()
                    except sqlite3.Error:
                        pass  # Its log was removed under it.

    @unittest.skipUnless(os.name == "posix", "a lock belongs to the open file here, not to the process")
    async def test_looking_at_the_files_leaves_the_locks_of_the_process_alone(self):
        """A POSIX process that closes any descriptor of a file loses every lock it holds on that file.

        SQLite holds its locks on the database file and on the log's index
        for all the connections of the process. Were the look to open one of
        the two, the owner's write transaction would no longer keep another
        process out.
        """
        for mode in ("wal", "delete"):
            with self.subTest(journal_mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "policy.sqlite3"
                owner = sqlite3.connect(path, isolation_level=None)
                owner.execute(f"PRAGMA journal_mode={mode}")
                owner.execute("CREATE TABLE note(value TEXT)")
                owner.execute("INSERT INTO note VALUES('old')")
                reader = _PolicyReader(path)
                take = (self.in_a_process_of_its_own, TAKE_THE_WRITE_LOCK_IN_A_PROCESS_OF_ITS_OWN, str(path))
                try:
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old"])
                    owner.execute("BEGIN IMMEDIATE")
                    owner.execute("INSERT INTO note VALUES('new')")
                    descriptors, opened = open_descriptors(), []
                    with policy_connections(opened.append):
                        for _ in range(20):
                            self.assertEqual(await self.on_the_kept_connection(reader), ["old"])
                    self.assertEqual(opened, [])  # Twenty looks, and the connection they found unchanged.
                    self.assertEqual(open_descriptors(), descriptors)
                    self.assertEqual(await asyncio.to_thread(*take), "database is locked")
                    owner.execute("COMMIT")
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new"])
                    self.assertEqual(await asyncio.to_thread(*take), "taken")
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new", "taken"])
                finally:
                    await reader.close()
                    owner.close()

    async def test_a_file_with_the_same_number_on_another_device_is_another_file(self):
        """A file's number names it on its device only."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.sqlite3"
            writer = self.database(path, "old", folded=False)
            reader = _PolicyReader(path)
            moved, status_of_descriptor = [], os.fstat

            def elsewhere(status):
                return Shown(status, st_dev=status.st_dev + 1) if moved else status

            looks = (("the database file", lambda: status_of(path.name, elsewhere)),
                     ("the log", lambda: mock.patch.object(
                         os, "fstat", lambda descriptor: elsewhere(status_of_descriptor(descriptor)))),
                     ("the index", lambda: status_of(path.name + "-shm", elsewhere)))
            try:
                for name, look in looks:
                    opened = []
                    del moved[:]
                    with self.subTest(name), policy_connections(opened.append), look():
                        for _ in range(2):
                            self.assertEqual(await self.on_the_kept_connection(reader), ["old"])
                        opens = len(opened)
                        moved.append(True)
                        for _ in range(2):
                            self.assertEqual(await self.on_the_kept_connection(reader), ["old"])
                        self.assertEqual(len(opened), opens + 1)
            finally:
                await reader.close()
                writer.close()

    async def test_every_statement_gives_up_the_pages_it_read(self):
        """Also one that found no row, and also every later one of the same check.

        The database file is written over in place while its size and times
        are held still, so the same connection answers, from the file.
        """
        nothing = "SELECT value FROM note WHERE value='absent'"
        check = object()
        cases = (("after a statement that found no row", [(nothing, None)], None),
                 ("after a statement that found rows and one that found none", [(NOTES, None), (nothing, None)], None),
                 ("after the second statement of a check", [(NOTES, check), (NOTES, check)], check),
                 ("after the third statement of a check", [(NOTES, check), (nothing, check), (NOTES, check)], check))
        for name, before, then in cases:
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                path, other = Path(directory) / "policy.sqlite3", Path(directory) / "other.sqlite3"
                self.database(other, "old", folded=True).close()
                writer = self.database(path, "old", "new", folded=True)
                earlier = other.read_bytes()
                self.assertEqual(len(earlier), os.path.getsize(path))
                reader = _PolicyReader(path)
                first, opened = [], []
                try:
                    with status_of(path.name, lambda status: (first or first.append(status) or first)[0]), \
                            policy_connections(opened.append):
                        for sql, belongs_to in before:
                            await asyncio.wait_for(reader.rows(sql, (), belongs_to), 60)
                        with open(path, "r+b") as file:
                            file.write(earlier)
                        self.assertEqual(values(await asyncio.wait_for(reader.rows(NOTES, (), then), 60)), ["old"])
                    self.assertEqual(len(opened), 1)  # The connection of the statements before.
                finally:
                    await reader.close()
                    writer.close()

    async def test_a_log_whose_last_frame_alone_reads_differently_is_another_log_each_time(self):
        """Two logs that differ in the checksum of their last frame and in nothing else the look reads."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.sqlite3"
            log = beside(path, "-wal")

            def leave(*statements):
                self.in_a_process_of_its_own(WRITE_AND_LEAVE_THE_LOG_IN_A_PROCESS_OF_ITS_OWN, str(path), *statements)
                return log.read_bytes()

            def write_over(content):
                with open(log, "r+b") as file:
                    file.write(content)
                    file.truncate()

            start = await asyncio.to_thread(leave, "PRAGMA journal_mode=WAL", "CREATE TABLE note(value TEXT)",
                                            "INSERT INTO note VALUES('old')")
            one = await asyncio.to_thread(leave, "INSERT INTO note VALUES('one')")
            write_over(start)
            two = await asyncio.to_thread(leave, "INSERT INTO note VALUES('two')")
            page = int.from_bytes(one[8:12], "big")
            last = len(one) - page - 24
            self.assertEqual((len(one), one[:last + 16]), (len(two), two[:last + 16]))
            self.assertNotEqual(one[last + 16:last + 24], two[last + 16:last + 24])
            write_over(one)
            reader = _PolicyReader(path)
            try:
                self.assertEqual(await self.on_the_kept_connection(reader), ["old", "one"])
                for content, notes in ((two, ["old", "two"]), (one, ["old", "one"]), (two, ["old", "two"])):
                    write_over(content)
                    opened = []
                    with policy_connections(opened.append):
                        for _ in range(2):
                            self.assertEqual(await self.on_the_kept_connection(reader), notes)
                    self.assertEqual(len(opened), 1)
            finally:
                await reader.close()

    async def test_a_longer_log_of_another_database_written_over_the_log_is_read_as_a_new_connection_reads_it(self):
        """Same file and no shorter: only what is in it tells that it is another log."""
        def change(path, other):
            self.assertGreater(os.path.getsize(beside(other, "-wal")), os.path.getsize(beside(path, "-wal")))
            copy_over(beside(other, "-wal"), beside(path, "-wal"))

        for writer_stays in (True, False):
            with self.subTest(writer_stays=writer_stays):
                here_before, kept, here, elsewhere = await self.answers(
                    change, folded=False, writer_stays=writer_stays, another_process_writes=False,
                    other_notes=[f"other {number}" for number in range(300)])
                self.assertNotEqual(here_before, ["old", "new"])
                self.assertEqual(kept, here)
                if writer_stays:
                    self.assertEqual(kept, here_before)
                else:
                    self.assertEqual(kept, elsewhere)
                self.assertEqual(self.opens, 1)  # Another log under the same name: opened again.

    async def test_a_log_written_over_with_an_earlier_copy_of_itself_is_read_as_a_new_connection_reads_it(self):
        """Same file, same header, fewer commits: the pages the kept connection has read are no longer there."""
        for writer_stays in (True, False):
            with self.subTest(writer_stays=writer_stays), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "policy.sqlite3"
                log, earlier = beside(path, "-wal"), Path(directory) / "earlier-wal"
                writer = self.database(path, "old", folded=False)
                shutil.copyfile(log, earlier)
                writer.execute("INSERT INTO note VALUES('new')")
                reader = _PolicyReader(path)
                try:
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new"])
                    if not writer_stays:
                        writer.close()
                        writer = None
                    with open(log, "rb") as now, open(earlier, "rb") as then:
                        self.assertEqual(now.read(32), then.read(32))
                    self.assertLess(os.path.getsize(earlier), os.path.getsize(log))
                    shutil.copyfile(earlier, log)
                    here_before = self.on_a_connection_of_its_own(path)
                    kept = await self.on_the_kept_connection(reader)
                    self.assertNotEqual(kept, ["old", "new"])
                    self.assertEqual(kept, self.on_a_connection_of_its_own(path))
                    if writer_stays:
                        self.assertEqual(kept, here_before)
                    else:
                        self.assertEqual(kept, await asyncio.to_thread(
                            self.in_a_process_of_its_own, READ_IN_A_PROCESS_OF_ITS_OWN,
                            path.as_uri() + "?mode=ro", NOTES))
                finally:
                    await reader.close()
                    if writer is not None:
                        try:
                            writer.close()
                        except sqlite3.Error:
                            pass  # Its log was cut short under it.

    async def test_a_database_file_overwritten_in_place_is_read_as_a_new_connection_reads_it(self):
        """The one change an open database allows on every system."""
        for folded in (True, False):
            for writer_stays in (True, False):
                with self.subTest(log_folded=folded, writer_stays=writer_stays):
                    here_before, kept, here, _elsewhere = await self.answers(
                        lambda path, other: copy_over(other, path), folded=folded,
                        writer_stays=writer_stays, another_process_writes=False)
                    self.assertEqual(kept, here)
                    if writer_stays:
                        self.assertEqual(kept, here_before)
                    if folded:
                        self.assertEqual(kept, ["old"])
                    self.assertEqual(self.opens, 1)  # A file that was written: opened again.

    async def test_a_database_file_written_over_without_a_time_moving_is_read_as_a_new_connection_reads_it(self):
        """Nothing that can be looked at has changed, so the same connection answers: it kept no page of the file."""
        for writer_stays in (True, False):
            with self.subTest(writer_stays=writer_stays):
                first = []
                with status_of("policy.sqlite3", lambda status: (first or first.append(status) or first)[0]):
                    here_before, kept, here, elsewhere = await self.answers(
                        lambda path, other: copy_over(other, path), folded=True,
                        writer_stays=writer_stays, another_process_writes=False)
                self.assertEqual((here_before, kept, here, elsewhere), (["old"],) * 4)
                self.assertEqual(self.opens, 0)

    async def test_a_second_write_through_a_memory_mapping_is_read_as_a_new_connection_reads_it(self):
        """A mapping that is already written to takes further writes without the file's times moving."""
        for writer_stays in (True, False):
            with self.subTest(writer_stays=writer_stays), tempfile.TemporaryDirectory() as directory:
                path, other = Path(directory) / "policy.sqlite3", Path(directory) / "other.sqlite3"
                self.database(other, "old", folded=True).close()
                writer = self.database(path, "old", "new", folded=True)
                earlier, now = other.read_bytes(), path.read_bytes()
                self.assertEqual(len(earlier), len(now))
                reader = _PolicyReader(path)
                with open(path, "r+b") as file, closing(mmap.mmap(file.fileno(), 0)) as mapping:
                    try:
                        mapping[:] = now  # The first write through the mapping.
                        await asyncio.sleep(0.05)
                        self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new"])
                        self.assertEqual(await self.on_the_kept_connection(reader), ["old", "new"])
                        if not writer_stays:
                            writer.close()
                            writer = None
                        mapping[:] = earlier
                        here_before = self.on_a_connection_of_its_own(path)
                        kept = await self.on_the_kept_connection(reader)
                        self.assertEqual((here_before, kept, self.on_a_connection_of_its_own(path)), (["old"],) * 3)
                    finally:
                        await reader.close()
                        if writer is not None:
                            writer.close()

    async def test_a_log_written_over_with_an_earlier_copy_of_the_same_length_is_read_as_a_new_connection_reads_it(self):
        """Same file, same header, same length. What the index counts in the log is no longer in it."""
        # Also far into a log: the frame compared is the last one seen, wherever it is.
        for writer_stays, commits in ((True, 0), (False, 0), (True, 150), (False, 150)):
            more = [f"more {number}" for number in range(commits)]
            with self.subTest(writer_stays=writer_stays, commits=commits), \
                    tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "policy.sqlite3"
                log = beside(path, "-wal")
                writer = self.database(path, "old", folded=False)
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE filler(value TEXT)")
                writer.execute("BEGIN")
                writer.executemany("INSERT INTO filler VALUES(?)", [("x" * 500,) for _ in range(2000)])
                writer.execute("COMMIT")
                busy, frames, moved = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                self.assertEqual((busy, frames), (0, moved))
                writer.execute("INSERT INTO note VALUES('between')")  # Starts the log over; its length stays.
                for note in more:
                    writer.execute("INSERT INTO note VALUES(?)", (note,))
                reader = _PolicyReader(path)
                try:
                    # The copy is taken after a check and before a commit that a check follows.
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "between", *more])
                    earlier = log.read_bytes()
                    writer.execute("INSERT INTO note VALUES('new')")
                    self.assertEqual(os.path.getsize(log), len(earlier))
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "between", *more, "new"])
                    self.assertEqual(await self.on_the_kept_connection(reader), ["old", "between", *more, "new"])
                    if not writer_stays:
                        writer.close()
                        writer = None
                    file = os.stat(log).st_ino
                    with open(log, "r+b") as target:
                        target.write(earlier)
                    self.assertEqual((os.stat(log).st_ino, os.path.getsize(log)), (file, len(earlier)))
                    here_before = self.on_a_connection_of_its_own(path)
                    opened = []
                    with policy_connections(opened.append):
                        kept = await self.on_the_kept_connection(reader)
                    self.assertEqual(len(opened), 1)  # A log written over: opened again.
                    self.assertNotEqual(kept, ["old", "between", *more, "new"])
                    self.assertEqual(kept, self.on_a_connection_of_its_own(path))
                    if writer_stays:
                        self.assertEqual(kept, here_before)
                    else:
                        self.assertEqual(kept, await asyncio.to_thread(
                            self.in_a_process_of_its_own, READ_IN_A_PROCESS_OF_ITS_OWN,
                            path.as_uri() + "?mode=ro", NOTES))
                finally:
                    await reader.close()
                    if writer is not None:
                        try:
                            writer.close()
                        except sqlite3.Error:
                            pass  # Its log was written over under it.


DEVICE = b"\x44" * 32


@unittest.skipIf(os.name == "nt", "the gateway module does not load here")
class RemovedDeviceTests(unittest.IsolatedAsyncioTestCase):
    """The authorizer on its kept policy connection, behind the gateway's own device check."""

    async def asyncSetUp(self):
        from openagent_server.gateway.server import Gateway

        settled_at_once(self)
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "state.sqlite3"
        self.store = SqliteRuntimeStore(self.path)
        await self.store.start()
        self.db = MemoryDB(str(Path(self.directory.name) / "roster.sqlite3"))
        await self.db.connect()
        self.roster = CoordinatorStore(self.db)
        await self.roster.set_network_role(role="coordinator", network_id="network", name="test")
        await self.roster.create_user(handle="bob", pake_record=b"never-published", pake_algo="fixture")
        await self.roster.add_device(device_pubkey=DEVICE, user_handle="bob", label="laptop")
        self.state = NetworkAuthState(coordinator_pubkey=Ed25519PrivateKey.generate().public_key(),
                                      network_id="network", device_lookup=self.roster.get_active_device)
        self.gateway = SimpleNamespace(agent=SimpleNamespace(name="test-agent"),
                                       _network_state=SimpleNamespace(auth_state=self.state))
        self.gateway._request_device_still_authorized = Gateway._request_device_still_authorized.__get__(self.gateway)
        self.policy = NativeRuntimeAuthorizer(self.gateway, self.path)
        alice = PrincipalRef("openagent", "network", "alice")
        owner = ExecutionContext(alice, alice, alice, "session", "test-agent", (alice,))
        await self.store.accept(RunRequest("seed", "session", "seed", "hello"), owner)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute(GRANT_BOB)

    async def asyncTearDown(self):
        await self.policy.close()
        await self.db.close()
        await self.store.close()
        self.directory.cleanup()

    async def bob(self):
        request = Request(self.gateway, "bob", DEVICE, self.state.device_epoch(DEVICE))
        return await self.policy.context_for_identity(await self.policy.bind_request(request), "session")

    async def allowed(self, context):
        return await self.policy.authorize(context, "run.publish", SESSION)

    async def test_a_device_removed_from_the_roster_is_denied_by_the_very_next_check(self):
        opened = []
        with policy_connections(opened.append):
            bob = await self.bob()
            for _ in range(5):
                self.assertTrue(await self.allowed(bob))
            self.assertEqual(len(opened), 1)  # The grant is still there, on the kept connection.
            await self.roster.revoke_device(DEVICE)
            self.assertFalse(await self.allowed(bob))
            with self.assertRaises(PermissionError):
                await self.bob()

    async def test_a_suspended_owner_is_denied_by_the_very_next_check_and_signs_in_again_when_active(self):
        bob = await self.bob()
        self.assertTrue(await self.allowed(bob))
        await self.roster.set_user_status("bob", "suspended")
        self.assertFalse(await self.allowed(bob))
        await self.roster.set_user_status("bob", "active")
        # The request that was refused stays refused; a new one is checked afresh.
        self.assertFalse(await self.allowed(bob))
        self.assertTrue(await self.allowed(await self.bob()))


if __name__ == "__main__":
    unittest.main()
