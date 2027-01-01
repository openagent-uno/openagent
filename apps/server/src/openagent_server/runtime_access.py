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
# File systems stamp a file's changes in steps; the coarsest in common use
# are this long (seconds). See _PolicyConnection._look.
_STAMP_STEP = 2.0
# The clock those stamps are compared with.
_now = time.time


def _inode(path: str) -> tuple[int, int] | None:
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino


def _log_start(path: str) -> tuple[tuple[int, int, bytes] | None, int]:
    """Which write-ahead log this is (the file, and the header naming its generation) and its length."""
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return None, 0
    try:
        status = os.fstat(descriptor)
        return (status.st_dev, status.st_ino, os.read(descriptor, 32)), status.st_size
    except OSError:
        return None, 0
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
        self._log_length = 0
        # Held while the connection is swapped, so an interrupt from another
        # thread never reaches a connection that is being closed.
        self._guard = threading.Lock()

    def _look(self) -> tuple[tuple | None, bool, int]:
        """What the database path leads to now, whether that can be relied on, and the log's length.

        A connection keeps the pages it has read and the files it has opened.
        SQLite keeps them current for changes made through SQLite. It cannot
        for a database file written by anything else, or for a write-ahead
        log or index that was removed or put in place under its name: a new
        connection would read those, so this one is not used again. The
        database file is known by its identity, size and times of change.
        The log, which every commit appends to, is known by its identity and
        its header, which changes when a log is started over; its index by
        identity alone. A log of one header only grows, so one that is
        shorter than it was has been written over with an earlier copy.

        Times of change move in steps. A file written twice within one step
        shows the same times after the second write, so a look taken within
        a step of the last change proves nothing about the next one: the
        connection opened on it serves the check it was opened for, as a
        connection of that check's own did, and no other.
        """
        try:
            main = os.stat(self._path)
        except OSError:
            return None, False, 0
        log, length = _log_start(self._log)
        files = (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, main.st_ctime_ns,
                 log, _inode(self._index))
        changed = max(main.st_mtime_ns, main.st_ctime_ns) / 1e9
        return files, _now() - changed >= _STAMP_STEP, length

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
        current, settled, length = self._look()
        relied_on = self._settled or (read.check is not None and read.check is self._check)
        if (self._connection is None or current is None or current != self._files
                or length < self._log_length or not relied_on):
            self.discard()
            # A missing or unreadable file fails here, as a fresh open did.
            # The wait for a lock is the loop below, which a check that no
            # longer waits can leave; SQLite's own wait cannot be left.
            connection = sqlite3.connect(self._uri, uri=True, timeout=0)
            connection.row_factory = sqlite3.Row
            with self._guard:
                self._connection, self._files = connection, current
            self._settled, self._check = settled, read.check
        self._log_length = length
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
    * No row, decision or identity is remembered. Every check reads again.
    * The connection is opened again before a statement when the database
      path, its write-ahead log or the log's index lead to other files, when
      the database file was written by anything since the connection was
      opened, and after a statement that failed. A database file written
      less than ``_STAMP_STEP`` seconds ago is opened for every check: once
      for the statements of one ``_PolicyReads``, which is what a check had
      when it opened its own connection. See ``_PolicyConnection._look``.
      Not noticed: a write-ahead log overwritten in place with an earlier
      copy of itself, the database file left alone, once a commit has made
      that log as long as it was before.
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
