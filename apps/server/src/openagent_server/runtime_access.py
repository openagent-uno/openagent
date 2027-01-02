"""Standalone identity adapter for the transport-independent runtime.

Authentication remains in the product's certificate middleware. This adapter
stores only trusted in-memory request bindings, never bearer credentials in a
run snapshot, and reads current canonical ACLs before each authorization.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import queue
import sqlite3
import threading
import time
from typing import Any, Awaitable, Callable
import weakref

from openagent_core.contracts import ExecutionContext, PrincipalRef, ResourceRef
from openagent_core.core.on_behalf_context import OnBehalfIdentity
from openagent_identity.runtime_access import AccessContext
from openagent_core.memory.operational.access import resource_is_visible

SourceAuthorizer = Callable[..., Awaitable[bool]]

# Sessions discovery and publication are separate read-side checks in Core.
# Channels may recover only their own currently authorized conversation/lineage;
# these actions never grant session administration or cross-chat browsing.
_SESSION_HISTORY_ACTIONS = frozenset({
    "session.read", "session.publish", "session.list", "session.search",
})


@dataclass(frozen=True)
class _Binding:
    identity: OnBehalfIdentity
    request: Any
    certificate: Any


@dataclass(frozen=True)
class _ChannelBinding:
    context: ExecutionContext
    validate: Callable[[], Awaitable[bool]]
    validate_child: Callable[[ExecutionContext], Awaitable[bool]] | None = None
    capabilities: tuple = ()


class _TrustedRequest(dict):
    def __init__(self, request: Any):
        super().__init__(
            (name, request.get(name))
            for name in (
                "device_cert",
                "network_id",
                "user_handle",
                "client_id",
                "auth_kind",
                "device_auth_epoch",
            )
        )
        self.app = request.app


def _principal(value: str | None, tenant: str) -> PrincipalRef | None:
    if not value:
        return None
    try:
        record = json.loads(value)
        if isinstance(record, dict):
            principal = PrincipalRef(**record)
            return principal if principal.tenant_id == tenant else None
    except (ValueError, TypeError):
        pass
    kind, separator, subject = value.partition(":")
    if separator and kind in {"user", "agent"} and subject:
        return PrincipalRef("openagent", tenant, subject, kind)
    return None


# A statement that meets a writer's lock is tried again for this long, counted
# from the moment the check asked for it. It is the wait a connection opened
# for the check alone had (the sqlite3 default).
_LOCK_WAIT = 5.0
# The pauses between those tries, in seconds: the ones SQLite itself takes.
_LOCK_PAUSES = (0.001, 0.002, 0.005, 0.01, 0.015, 0.02, 0.025, 0.025, 0.025, 0.05, 0.05, 0.1)
# A reader nobody has asked for this long gives its thread and file back.
_IDLE_RELEASE = 5.0
# A file's times move in steps; the coarsest in common use are this long
# (seconds). See _PolicyConnection._look.
_STAMP_STEP = 2.0
# What those seconds are counted on: a clock of this process that only goes
# forward. No clock of a file system is compared with it.
_clock = time.monotonic


def _moves_with_every_write(host: str) -> bool:
    """Whether a file's ``st_ctime`` on this kind of host moves whenever it is written or its times are set.

    POSIX says so. Windows reports the time of creation in its place, and a
    writer can put the time of writing back, so a file written over in place
    can look untouched there.
    """
    return host != "nt"


_TRUE_CHANGE_TIME = _moves_with_every_write(os.name)


def _inode(path: str) -> tuple[int, int] | None:
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino


# A write-ahead log is a header of this many bytes and then frames: a frame
# header of this many bytes and one page. Bytes 8 to 12 of the log's header
# are the page size and bytes 16 to 24 the salts of its generation, which
# every frame written since the log was started repeats at bytes 8 to 16.
_LOG_HEADER = 32
_FRAME_HEADER = 24


class _Log:
    """A write-ahead log as it was last looked at.

    ``file`` says which file it is. ``end`` is the last frame written to it
    since it was started and ``last`` that frame's header, whose checksum
    sums the log's header and every frame before it. SQLite only ever adds
    frames after that one, until it starts the log over with other salts.
    So a log whose frame ``end`` reads differently was started over, or
    written over in place by something else.
    """

    __slots__ = ("file", "end", "last")

    def __init__(self, file: tuple[int, int] | None = None, end: int = 0, last: bytes = b""):
        self.file, self.end, self.last = file, end, last

    def now(self, path: str) -> tuple[_Log, bool]:
        """The log at ``path`` now, and whether it still holds the frame this one ended with."""
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except OSError:
            return _Log(), True
        try:
            status = os.fstat(descriptor)
            file = (status.st_dev, status.st_ino)
            seen = self.end if file == self.file else 0
            header = os.read(descriptor, _LOG_HEADER)
            page = int.from_bytes(header[8:12], "big")
            if len(header) < _LOG_HEADER or not 512 <= page <= 65536:
                return _Log(file), not seen  # No frame is left in it.
            salts = header[16:24]

            def frame(number: int) -> bytes:
                """The header of a frame of this generation, or nothing."""
                os.lseek(descriptor, _LOG_HEADER + (number - 1) * (page + _FRAME_HEADER), os.SEEK_SET)
                found = os.read(descriptor, _FRAME_HEADER)
                return found if len(found) == _FRAME_HEADER and found[8:16] == salts else b""

            held = not seen or frame(seen) == self.last
            end = seen if held else 0
            # The frames of this generation are the first ones of the file.
            # Most looks find none after the last one seen.
            frames = (status.st_size - _LOG_HEADER) // (page + _FRAME_HEADER)
            step = 1
            while end + step <= frames and frame(end + step):
                end, step = end + step, step * 2
            beyond = min(end + step, frames + 1)
            while beyond - end > 1:
                middle = (end + beyond) // 2
                if frame(middle):
                    end = middle
                else:
                    beyond = middle
            return _Log(file, end, frame(end) if end else b""), held
        except OSError:
            return _Log(), True
        finally:
            os.close(descriptor)


class _PolicyConnection:
    """The connection itself. Only the reading thread opens, uses and closes it."""

    def __init__(self, path: Path):
        self._path = str(path)
        self._log = self._path + "-wal"
        self._index = self._path + "-shm"
        self._uri = path.as_uri() + "?mode=ro"
        self._connection: sqlite3.Connection | None = None
        self._files: tuple | None = None
        self._settled = False
        self._check: object | None = None
        # The database file as last seen and when it was first seen so, on
        # ``_clock``. Kept while the connection is closed.
        self._stamp: tuple | None = None
        self._stamp_seen = 0.0
        # The log as last seen, and how often it was found written over.
        self._log_seen = _Log()
        self._log_written_over = 0
        # Held while the connection is swapped, so an interrupt from another
        # thread never reaches a connection that is being closed.
        self._guard = threading.Lock()

    def _look(self) -> tuple[tuple | None, bool]:
        """What the database path leads to now, and whether a connection opened on it can be kept.

        A connection keeps the files it has opened and the schema it has
        read from them; ``rows`` sees to it that it keeps no page. A new
        connection opens whatever the three names lead to and reads the
        schema again, so this one is not used again when a name leads to
        another file, or when the database file was written by anything.

        The database file is known by its identity, size, time of writing
        and time of change. The log is known by its identity, and is not
        the same log once the last frame seen in it reads differently
        (``_Log``). Its index is known by identity alone. The index is only looked at from
        outside, never opened: its locks are the process's, and closing any
        descriptor of the file would drop the ones SQLite holds for every
        connection of this process.

        The index says which frames of the log count, and every connection
        to the database, here or in another process, reads through the same
        one for as long as any of them stays open. A log written over in
        place leaves it saying what it said. A connection opened for the
        check reads through it all the same while another connection is
        open, as the database owner's is; with none open it would build the
        index again from the log. Opening again on a log that was written
        over is what gives this connection that second answer too.

        Looked at from this thread alone, the log is as SQLite left it at
        some moment before the look. A log seen started over, or in the
        middle of a transaction that is then undone, costs one more open.

        Times move in steps. A file written twice within one step shows the
        same times after the second write, so times seen for less than a
        step prove nothing about the next write: the connection opened on
        them serves the check it was opened for, as a connection of that
        check's own did, and no other. The step is counted by this process
        from when it first saw those times, so a file system whose clock is
        ahead of or behind this host's changes nothing.
        """
        try:
            main = os.stat(self._path)
        except OSError:
            self._stamp = None
            return None, False
        stamp = (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, main.st_ctime_ns)
        now = _clock()
        if stamp != self._stamp:
            self._stamp, self._stamp_seen = stamp, now
        self._log_seen, held = self._log_seen.now(self._log)
        if not held:
            self._log_written_over += 1
        files = (stamp, self._log_seen.file, self._log_written_over, _inode(self._index))
        return files, now - self._stamp_seen >= _STAMP_STEP

    def discard(self) -> None:
        with self._guard:
            connection, self._connection, self._files = self._connection, None, None
        self._check = None
        if connection is not None:
            connection.close()

    def interrupt(self) -> None:
        """Abort the statement that is running now, from any thread."""
        with self._guard:
            if self._connection is not None:
                self._connection.interrupt()

    def rows(self, read: _Read) -> list[sqlite3.Row]:
        same_check = read.check is not None and read.check is self._check
        if _TRUE_CHANGE_TIME:
            current, settled = self._look()
            kept = (self._connection is not None and current is not None and current == self._files
                    and (self._settled or same_check))
        else:
            # A database file written over in place can look untouched on
            # this host, and the schema read from it would then no longer be
            # its schema: the connection serves one check, as the connection
            # a check opened for itself.
            current, settled = None, False
            kept = self._connection is not None and same_check
        if not kept:
            self.discard()
            # A missing or unreadable file fails here, as a fresh open did.
            # The wait for a lock is the loop below, which a check that no
            # longer waits can leave; SQLite's own wait cannot be left.
            connection = sqlite3.connect(self._uri, uri=True, timeout=0)
            connection.row_factory = sqlite3.Row
            with self._guard:
                self._connection, self._files = connection, current
            self._settled, self._check = settled, read.check
        try:
            # Time spent queued behind other reads is part of this read's wait.
            deadline = read.asked + _LOCK_WAIT
            tries = 0
            while True:
                try:
                    cursor = self._connection.execute(read.sql, read.parameters)
                    try:
                        rows = cursor.fetchall()
                    finally:
                        cursor.close()
                    break
                except sqlite3.OperationalError as error:
                    left = deadline - time.monotonic()
                    locked = getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY
                    if not locked or read.abandoned or left <= 0:
                        raise
                    time.sleep(min(_LOCK_PAUSES[min(tries, len(_LOCK_PAUSES) - 1)], left))
                    tries += 1
            if self._connection.in_transaction:
                # A transaction left open would hold every later read at the
                # state it started from. The connection is not used again.
                raise sqlite3.ProgrammingError("a policy read may not open a transaction")
            # Every page this statement read is given up. The next statement
            # reads each page it needs from the files, as a connection opened
            # for it would: nothing written to them in between, by whatever
            # means, is answered from memory.
            self._connection.execute("PRAGMA shrink_memory").close()
            return rows
        except BaseException:
            self.discard()
            raise


class _Read:
    """One statement a check is waiting for."""

    __slots__ = ("done", "sql", "parameters", "check", "asked", "abandoned")

    def __init__(self, sql: str, parameters, check: object | None = None):
        self.done: Future = Future()
        self.sql = sql
        self.parameters = parameters
        # What stands for the check this read belongs to, if it has said so.
        self.check = check
        self.asked = time.monotonic()
        self.abandoned = False


class _PolicyWorker:
    """Runs the reads of one connection, one at a time, on a thread of its own.

    The thread starts with a read, ends after ``_IDLE_RELEASE`` seconds with
    nothing to do (closing the connection) and starts again with the next
    read. A stop signal ends it for good.
    """

    def __init__(self, path: Path):
        self.connection = _PolicyConnection(path)
        # The stop signal can come from a finalizer, which may interrupt any
        # code at all. SimpleQueue.put is the one hand-over made for that: it
        # takes no lock the interrupted code could be holding.
        self.jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running: _Read | None = None
        self._closed = False
        self._stopped: Future | None = None

    def ask(self, sql: str, parameters, check: object | None = None) -> _Read:
        read = _Read(sql, parameters, check)
        with self._lock:
            if self._closed:
                raise ValueError("no active connection")
            if self._thread is None:
                thread = threading.Thread(target=self._serve, name="runtime-policy-read", daemon=True)
                thread.start()
                self._thread = thread
            # Queued under the lock: a read is always ahead of the stop signal
            # of close() and never behind a thread that decided to end.
            self.jobs.put(read)
        return read

    def abandon(self, read: _Read) -> None:
        """The check that asked no longer waits: skip the read or abort it."""
        with self._lock:
            read.abandoned = True  # Ends a wait for a lock.
            if not read.done.cancel() and self._running is read:
                self.connection.interrupt()  # Ends a statement that is running.

    def close(self) -> Future | None:
        """Refuse new reads and stop the thread; the answer if one is running."""
        with self._lock:
            if not self._closed:
                self._closed = True
                if self._thread is not None:
                    self._stopped = Future()
                    # Not cancellable: a close() that is cancelled while it
                    # waits must leave the answer for the thread to give and
                    # for the next close() to wait for.
                    self._stopped.set_running_or_notify_cancel()
                    self.jobs.put(None)
            return self._stopped

    def _serve(self) -> None:
        try:
            if self._answer():
                return
        except BaseException:
            # Not expected. No check may be left waiting for a thread that is gone.
            self._end()
            raise
        self._end()

    def _answer(self) -> bool:
        """Answer reads until there is nothing to do (True) or a stop signal (False)."""
        while True:
            try:
                read = self.jobs.get(timeout=_IDLE_RELEASE)
            except queue.Empty:
                with self._lock:
                    if not self.jobs.empty():
                        continue
                    self._thread = None
                    self.connection.discard()
                    return True
            if read is None:
                return False
            with self._lock:
                if not read.done.set_running_or_notify_cancel():
                    continue
                self._running = read
            try:
                rows = self.connection.rows(read)
            except BaseException as error:  # noqa: BLE001 - handed to the caller
                failure, rows = error, None
            else:
                failure = None
            with self._lock:
                self._running = None
            if failure is not None:
                read.done.set_exception(failure)
            else:
                read.done.set_result(rows)

    def _end(self) -> None:
        """Stopped for good: by close(), or because the reader is no longer referenced."""
        with self._lock:
            self._closed = True
            self._thread = None
            running, self._running = self._running, None
            stopped = self._stopped
        try:
            self.connection.discard()
        finally:
            waiting = [] if running is None or running.done.done() else [running]
            while True:
                try:
                    waiting.append(self.jobs.get_nowait())
                except queue.Empty:
                    break
            # Nothing is left waiting for a thread that has ended.
            for read in waiting:
                if read is not None and (read is running or read.done.set_running_or_notify_cancel()):
                    read.done.set_exception(ValueError("no active connection"))
            if stopped is not None:
                stopped.set_result(None)


class _PolicyReader:
    """One long-lived read-only connection to the product policy database.

    Opening a connection for every authorization costs a thread, a file open
    and a parse of the whole schema: more than a millisecond for a check that
    reads one row. This keeps the connection. Each statement is meant to be
    answered as a connection opened for it would answer, and these are the
    rules that see to it, with their limits:

    * Every statement runs to its end inside one call on the single reading
      thread: execute, fetch every row, close the cursor. No statement stays
      open between calls, and a statement that leaves a transaction open
      fails and closes the connection. So each statement starts its own read
      and sees everything committed before it started. (An unfinished
      statement or an open transaction would pin the connection to an older
      snapshot for every later read.)
    * No row, decision or identity is remembered, and no page of the
      database: the connection gives up its pages after every statement.
      Every check reads again, from the files. What the connection does
      keep is the files it opened and the schema it read from them.
    * The connection is opened again before a statement when the database
      path, its write-ahead log or the log's index lead to other files, when
      the database file was written by anything since the connection was
      opened, and after a statement that failed. A database file whose times
      this process has seen for less than ``_STAMP_STEP`` seconds is opened
      for every check: once for the statements of one ``_PolicyReads``,
      which is what a check had when it opened its own connection. See
      ``_PolicyConnection._look``.
    * Where the host has no time that moves with every write (Windows), the
      connection is opened for every check, as it was before it was kept.
    * Not noticed, so answered with the schema read earlier: a database
      file written over in place with another database that has a different
      schema under the same schema number, by a write that moves neither
      the size nor a time (a second write through a memory mapping another
      process already holds; a file system without a time of change, when
      the writer puts the time of writing back; a file-system clock set
      back onto the same instant). An earlier copy of this database is not
      such a file: its rows are read from it as from any other.
    * A statement waits for a writer's lock no longer than it did on a
      connection of its own, counted from when the check asked. Checks that
      queued behind one such wait do not each wait again, and none is failed
      without trying: each reads if the lock is gone when its turn comes.
    * A check that stops waiting (cancelled) ends its statement, running or
      waiting for a lock, so the checks behind it are not held up.
    """

    def __init__(self, path: Path):
        self._worker = _PolicyWorker(path)
        self._finalizer = weakref.finalize(self, self._worker.jobs.put, None)

    async def rows(self, sql: str, parameters=(), check: object | None = None) -> list[sqlite3.Row]:
        read = self._worker.ask(sql, parameters, check)
        try:
            return await asyncio.wrap_future(read.done)
        except asyncio.CancelledError:
            self._worker.abandon(read)
            raise

    async def close(self) -> None:
        """Close the connection for good before returning.

        Reads already asked for are answered first. Any later read is
        refused. A read-only connection cannot fold the write-ahead log into
        the database file. Closed before the writers, it leaves that to them.
        """
        self._finalizer.detach()
        stopped = self._worker.close()
        if stopped is not None:
            await asyncio.wrap_future(stopped)


class _Rows:
    """The rows of one finished statement, read the way a cursor is read."""

    def __init__(self, rows: list[sqlite3.Row]):
        self._rows = iter(rows)

    async def fetchone(self):
        return next(self._rows, None)

    async def fetchall(self):
        return list(self._rows)


class _PolicyReads:
    """What one authorization may read, valid only inside its ``async with``."""

    def __init__(self, reader: _PolicyReader):
        self._reader: _PolicyReader | None = reader
        # Stands for this check where its reads are told apart from others'.
        self._check = object()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        self._reader = None

    async def execute(self, sql: str, parameters=()) -> _Rows:
        if self._reader is None:
            raise ValueError("no active connection")
        return _Rows(await self._reader.rows(sql, parameters, self._check))


class NativeRuntimeAuthorizer:
    def __init__(
        self,
        gateway: Any,
        db_path: str | Path,
        source_authorizer: SourceAuthorizer | None = None,
    ):
        self.gateway = gateway
        self.db_path = Path(db_path).resolve()
        self._policy_reader = _PolicyReader(self.db_path)
        self.source_authorizer = source_authorizer
        self.delegations = None
        self.memory_authorizer = None
        self._bindings: dict[str, _Binding] = {}
        self._identity_bindings: dict[str, str] = {}
        self._channel_bindings: dict[str, _ChannelBinding] = {}

    def bind_channel(self, context: ExecutionContext, validate: Callable[[], Awaitable[bool]], *,
                     validate_child: Callable[[ExecutionContext], Awaitable[bool]] | None = None) -> ExecutionContext:
        """Bind only the product's in-process, provider-authenticated channel host.

        This is not an HTTP identity override or a device-certificate alias.
        The callback re-resolves the entire provider/mapped audience on every
        runtime authorization, including before tools and result publication.
        """
        if (context.ingress_id is not None or context.author != context.initiator
                or context.authority != context.initiator or context.delegation_id
                or context.capabilities or context.authority.kind != "user"
                or context.authority.authority != "openagent" or not callable(validate)):
            raise PermissionError("Invalid channel host binding")
        identifier = "channel:" + hashlib.sha256(json.dumps(context.snapshot(), sort_keys=True).encode()).hexdigest()
        bound = replace(context, ingress_id=identifier)
        if identifier not in self._channel_bindings and len(self._channel_bindings) >= 4096:
            raise PermissionError("Channel host binding limit reached")
        self._channel_bindings[identifier] = _ChannelBinding(bound, validate, validate_child)
        return bound

    async def grant_channel_capabilities(self, context, capabilities):
        """Attach host-issued leases to an already verified channel binding."""
        binding = await self._channel(context)
        if binding is None or context != binding.context:
            raise PermissionError("Channel capability binding changed")
        leases = tuple(capabilities)
        self._channel_bindings[context.ingress_id] = replace(binding, capabilities=leases)
        return replace(context, capabilities=leases)

    async def _channel(self, context):
        binding = self._channel_bindings.get(context.ingress_id or "")
        if binding is None:
            return None
        if any(lease not in binding.capabilities for lease in context.capabilities):
            return None
        context = replace(context, capabilities=binding.context.capabilities)
        if context != binding.context:
            base = binding.context
            if (any(getattr(context, name) != getattr(base, name) for name in (
                    "initiator", "authority", "agent_id", "audience", "scopes", "capabilities",
                    "delegation_id", "deferred", "ingress_id"))
                    or context.author.kind != "agent" or context.author.tenant_id != base.tenant_id
                    or not context.parent_run_id or binding.validate_child is None
                    or not await binding.validate_child(context)):
                return None
        return binding if await binding.validate() is True else None

    @staticmethod
    def binding_id(identity: OnBehalfIdentity) -> str:
        material = json.dumps(
            (
                identity.tenant_id,
                identity.principal_type,
                identity.handle,
                identity.device_id,
            )
        )
        return hashlib.sha256(material.encode()).hexdigest()

    async def bind_request(self, request: Any) -> OnBehalfIdentity:
        if request.get("auth_kind") not in {"device_cert", "agent"}:
            raise PermissionError(
                "Runtime execution requires a verified principal, not a shared HTTP token"
            )
        cert = request.get("device_cert")
        identity = OnBehalfIdentity.from_certificate(
            cert,
            auth_kind=str(request.get("auth_kind") or ""),
        )
        if not await self.gateway._request_device_still_authorized(request, cert):
            raise PermissionError("Device authorization changed")
        identity_id = self.binding_id(identity)
        ingress_id = hashlib.sha256(
            f"{identity_id}:{request.get('device_auth_epoch', 0)}".encode()
        ).hexdigest()
        self._bindings[ingress_id] = _Binding(identity, _TrustedRequest(request), cert)
        self._identity_bindings[identity_id] = ingress_id
        return identity

    async def _binding(self, context: ExecutionContext) -> _Binding | None:
        binding = self._bindings.get(context.ingress_id or "")
        if binding is None:
            return None
        identity = binding.identity
        if (
            context.authority != context.initiator
            or context.initiator.authority != "openagent"
            or context.initiator.tenant_id != identity.tenant_id
            or context.initiator.subject_id != identity.handle
            or context.initiator.kind != identity.principal_type
        ):
            return None
        if not await self.gateway._request_device_still_authorized(
            binding.request, binding.certificate
        ):
            return None
        return binding

    def _connection(self):
        # Read-only product policy reads; runtime owns all run mutations. The
        # connection is kept, the reads are not: see _PolicyReader.
        return _PolicyReads(self._policy_reader)

    async def close(self) -> None:
        """Close the policy connection for good. A later check is refused."""
        await self._policy_reader.close()

    @staticmethod
    async def _session(connection: Any, session_id: str):
        return await (
            await connection.execute(
                "SELECT id AS resource_id, 'session' AS resource_type, tenant_id, "
                "owner_principal_id, visibility, acl_version, root_session_id FROM sessions_v2 "
                "WHERE id=? AND deleted_at_ms IS NULL",
                (session_id,),
            )
        ).fetchone()

    async def _audience(
        self, connection: Any, row: Any, principal: PrincipalRef
    ) -> tuple[PrincipalRef, ...]:
        if row is None:
            return (principal,)
        tenant = row["tenant_id"]
        owner = _principal(row["owner_principal_id"], tenant)
        if owner is None:
            raise PermissionError("Historical session owner needs explicit resolution")
        recipients = {owner.key: owner}
        grants = await (
            await connection.execute(
                "SELECT principal_type, principal_id FROM resource_acl WHERE tenant_id=? "
                "AND resource_type='session' AND resource_id=? AND acl_version=? "
                "AND permission IN ('view','admin')",
                (tenant, row["resource_id"], row["acl_version"]),
            )
        ).fetchall()
        for grant in grants:
            kind, identifier = grant["principal_type"], grant["principal_id"]
            if kind in {"user", "agent"}:
                recipient = _principal(identifier, tenant) or PrincipalRef(
                    "openagent", tenant, identifier, kind
                )
                recipients[recipient.key] = recipient
            else:
                # Device and installation grants need the same host directory
                # expansion as shared visibility, rather than a guessed owner.
                return await self._expanded_audience(connection, row, recipients)
        if row["visibility"] in {"installation_shared", "public"}:
            return await self._expanded_audience(connection, row, recipients)
        return tuple(recipients[key] for key in sorted(recipients))

    async def _expanded_audience(
        self, connection: Any, row: Any, recipients: dict[str, PrincipalRef]
    ) -> tuple[PrincipalRef, ...]:
        resolver = getattr(self.gateway, "runtime_audience_resolver", None)
        if resolver is None:
            raise PermissionError(
                "Shared or device-granted sessions require an explicit audience resolver"
            )
        values = await resolver(row["resource_id"], row["tenant_id"])
        for principal in values:
            if (
                not isinstance(principal, PrincipalRef)
                or principal.tenant_id != row["tenant_id"]
            ):
                raise PermissionError("Invalid result audience")
            recipients[principal.key] = principal
        return tuple(recipients[key] for key in sorted(recipients))

    async def context_for_identity(
        self, identity: OnBehalfIdentity, session_id: str, *, capabilities: tuple = ()
    ) -> ExecutionContext:
        ingress_id = self._identity_bindings.get(self.binding_id(identity))
        binding = self._bindings.get(ingress_id or "")
        if binding is None or binding.identity != identity:
            raise PermissionError("No verified ingress binding for this principal")
        principal = PrincipalRef(
            "openagent", identity.tenant_id, identity.handle, identity.principal_type
        )
        async with self._connection() as connection:
            row = await self._session(connection, session_id)
            if row is not None and row["tenant_id"] != principal.tenant_id:
                raise PermissionError("Session belongs to a different tenant")
            audience = await self._audience(connection, row, principal)
        return ExecutionContext(
            author=principal,
            initiator=principal,
            authority=principal,
            session_id=session_id,
            agent_id=self.gateway.agent.name,
            audience=audience,
            capabilities=capabilities,
            ingress_id=ingress_id,
        )

    async def context_for_bridge_delivery(self, provider: str, session_id: str):
        """Resolve a live bot certificate after the host attests its recipient.

        This is an in-process host port, never a client-selected principal or
        a substitute for provider account/audience verification.
        """
        if provider not in {"telegram", "whatsapp", "discord", "slack"}:
            raise PermissionError("Unknown messaging provider")
        for binding in reversed(tuple(self._bindings.values())):
            if binding.identity.handle != "__bridge_" + provider:
                continue
            context = await self.context_for_identity(binding.identity, session_id)
            if await self._binding(context) is not None:
                return context
        raise PermissionError("No live authenticated bot binding for this conversation")

    async def authorize(
        self,
        context: ExecutionContext,
        action: str,
        resource: ResourceRef,
        *,
        audience: tuple[PrincipalRef, ...] = (),
    ) -> bool:
        from openagent_server.project_task_routes import is_project_session

        if resource.kind == "session" and is_project_session(resource.resource_id):
            access = getattr(self, "project_task_access", None)
            if access is None or not await access(context, action, resource.resource_id):
                return False
        if (context.ingress_id or "").startswith("channel:"):
            binding = await self._channel(context)
            if binding is None or resource.tenant_id != context.tenant_id:
                return False
            if resource.kind == "session":
                if action not in {
                    "run.submit", "run.execute", "run.publish", "run.read", "run.replay", "run.cancel", "run.delegate",
                } | _SESSION_HISTORY_ACTIONS:
                    return False
                if tuple(audience) != context.audience:
                    return False
                async with self._connection() as connection:
                    row = await self._session(connection, resource.resource_id)
                    if resource.resource_id != context.session_id and not (
                            action in {"run.read", "run.replay"} | _SESSION_HISTORY_ACTIONS and row is not None
                            and row["root_session_id"] == binding.context.session_id):
                        return False
                    if row is None:
                        return action == "run.submit" and await self._channel(context) is not None
                    if row["tenant_id"] != context.tenant_id:
                        return False
                    # The normal public store writes the session/recipient ACLs.
                    # A later ACL edit cannot enlarge or shrink this epoch.
                    current = await self._audience(connection, row, context.initiator)
                    return set(current) == set(context.audience) and await self._channel(context) is not None
            if action.startswith("memory."):
                allowed = bool(self.memory_authorizer is not None and await self.memory_authorizer(
                    context, action, resource, audience=audience))
            else:
                if tuple(audience) != context.audience:
                    return False
                allowed = bool(self.source_authorizer is not None and await self.source_authorizer(
                    context, action, resource, audience=audience))
            return allowed and await self._channel(context) is not None
        binding = None
        if context.delegation_id:
            if self.delegations is None or not await self.delegations.validate(context):
                return False
            identity = self.delegations.identity(context)
        else:
            binding = await self._binding(context)
            if binding is None:
                return False
            identity = binding.identity
        if resource.tenant_id != context.tenant_id:
            return False
        if action.startswith("memory."):
            return bool(
                self.memory_authorizer is not None
                and await self.memory_authorizer(
                    context, action, resource, audience=audience
                )
            )
        if resource.kind != "session":
            if self.source_authorizer is None:
                return False
            return bool(
                await self.source_authorizer(
                    context, action, resource, audience=audience
                )
            )
        access = AccessContext.from_on_behalf_identity(identity)
        async with self._connection() as connection:
            row = await self._session(connection, resource.resource_id)
            if row is None:
                return action == "run.submit" and context.audience == (
                    context.initiator,
                )
            if row["tenant_id"] != context.tenant_id:
                return False
            # New runtime rows use fully-qualified abstract principal keys;
            # legacy rows retain their historical typed handle unchanged.
            owner = _principal(row["owner_principal_id"], context.tenant_id)
            permission = "view" if action in {"run.read", "run.replay", "session.read"} else "admin"
            if owner != context.initiator and not await resource_is_visible(
                connection, row, access, permission=permission
            ):
                return False
            if action in {"run.execute", "run.publish"}:
                current = await self._audience(connection, row, context.initiator)
                if set(current) != set(context.audience):
                    return False
        return (
            await self.delegations.validate(context)
            if context.delegation_id
            else await self._binding(context) is not None
        )
