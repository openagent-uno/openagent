"""Source mutations of the kept policy connection that a test must notice.

Each mutation below breaks one property of the read-only connection that
session authorization keeps (``openagent_server.runtime_access``), of the
order in which the runtime service and the gateway close it, or of the live
device lookup. The script applies them one at a time to a temporary copy of
the two source packages and runs the tests that own those properties against
the copy. A mutation the tests still pass with is reported as MISSED
and the script exits with 1.

    python scripts/qualify_policy_connection_mutations.py            # all
    python scripts/qualify_policy_connection_mutations.py cancelled  # by name

Run it with the interpreter that can run the test suite. Nothing outside the
temporary directory is written.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("apps/server/src", "packages/identity/src")
ACCESS = "apps/server/src/openagent_server/runtime_access.py"
SERVICE = "apps/server/src/openagent_server/runtime_service.py"
GATEWAY = "apps/server/src/openagent_server/gateway/server.py"
ROSTER = "packages/identity/src/openagent_identity/coordinator/store.py"
# The tests that own the properties of each source file.
TESTS = {
    ACCESS: ("tests/test_runtime_policy_connection.py", "tests/test_runtime_access.py"),
    SERVICE: ("tests/test_runtime_service.py",),
    GATEWAY: ("tests/test_runtime_service.py",),
    ROSTER: ("tests/test_runtime_policy_connection.py", "tests/test_live_device_lookup.py"),
}
IDENTITY = ("        files = (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, main.st_ctime_ns,\n"
            "                 log, _inode(self._index))\n")
CLOSE_FIRST = ("        try:\n"
               "            if self.project_tasks is not None:\n"
               "                await self.project_tasks.close()\n")
FINALIZER = "self._finalizer = weakref.finalize(self, self._worker.jobs.put, None)"
LOOKUP = ('        rows = await self._conn.execute_fetchall(\n'
          '            "SELECT d.device_pubkey, d.user_handle, d.label, d.status, "')

# (what goes wrong, file, text to find exactly once, replacement[, second find, second replacement])
MUTATIONS = (
    ("a statement is left open after its first row", ACCESS,
     "                    cursor = self._connection.execute(read.sql, read.parameters)\n"
     "                    try:\n"
     "                        rows = cursor.fetchall()\n"
     "                    finally:\n"
     "                        cursor.close()\n",
     "                    cursor = self._connection.execute(read.sql, read.parameters)\n"
     "                    self._open = getattr(self, '_open', []) + [cursor]\n"
     "                    rows = cursor.fetchmany(1)\n"),
    ("a statement may leave a transaction open", ACCESS,
     "            if self._connection.in_transaction:\n", "            if False:\n"),
    ("the connection can write although its address still ends in mode=ro", ACCESS,
     'self._uri = path.as_uri() + "?mode=ro"', 'self._uri = path.as_uri() + "?mode=rw&unused=?mode=ro"'),
    ("a replaced or missing file is not noticed", ACCESS,
     "        if (self._connection is None or current is None or current != self._files\n"
     "                or length < self._log_length or not relied_on):\n",
     "        if self._connection is None:\n"),
    ("a database file written over in place is not noticed", ACCESS,
     IDENTITY, IDENTITY.replace(" main.st_size, main.st_mtime_ns, main.st_ctime_ns,", "")),
    ("a database file written over with its size and time of change kept is not noticed", ACCESS,
     IDENTITY, IDENTITY.replace(" main.st_ctime_ns,", "")),
    ("a write-ahead log removed or put in place is not noticed", ACCESS,
     IDENTITY, IDENTITY.replace(" log, _inode", " None, _inode")),
    ("a write-ahead log started over in the same file is not noticed", ACCESS,
     "        return (status.st_dev, status.st_ino, os.read(descriptor, 32)), status.st_size\n",
     "        return (status.st_dev, status.st_ino, b''), status.st_size\n"),
    ("a write-ahead log cut back to an earlier copy of itself is not noticed", ACCESS,
     "                or length < self._log_length or not relied_on):", "                or not relied_on):"),
    ("a log index removed or put in place is not noticed", ACCESS,
     IDENTITY, IDENTITY.replace("_inode(self._index)", "None")),
    ("a file changed a moment ago is relied on", ACCESS,
     "        relied_on = self._settled or (read.check is not None and read.check is self._check)\n",
     "        relied_on = True\n"),
    ("a connection opened a moment after a change serves other checks too", ACCESS,
     "(read.check is not None and read.check is self._check)", "(read.check is not None)"),
    ("reads that name no check share a connection opened a moment after a change", ACCESS,
     "(read.check is not None and read.check is self._check)", "(read.check is self._check)"),
    ("a connection opened a moment after a change is opened again for each statement of its check", ACCESS,
     "        return _Rows(await self._reader.rows(sql, parameters, self._check))",
     "        return _Rows(await self._reader.rows(sql, parameters))"),
    ("a file written just now with an old time of change is relied on", ACCESS,
     "        changed = max(main.st_mtime_ns, main.st_ctime_ns) / 1e9\n",
     "        changed = main.st_mtime_ns / 1e9\n"),
    ("a failed statement keeps its connection", ACCESS,
     "            return rows\n        except BaseException:\n            self.discard()\n            raise\n",
     "            return rows\n        except BaseException:\n            raise\n"),
    ("every check opens a new connection", ACCESS,
     "        current, settled, length = self._look()\n",
     "        current, settled, length = self._look(); self.discard()\n"),
    ("reads stay usable after their check", ACCESS,
     "    async def __aexit__(self, *_exc) -> None:\n        self._reader = None\n",
     "    async def __aexit__(self, *_exc) -> None:\n        pass\n"),
    ("rows are remembered between reads", ACCESS,
     "        read = self._worker.ask(sql, parameters, check)\n"
     "        try:\n"
     "            return await asyncio.wrap_future(read.done)\n",
     "        kept = self.__dict__.setdefault('_kept', {})\n"
     "        if (sql, parameters) in kept:\n"
     "            return kept[(sql, parameters)]\n"
     "        read = self._worker.ask(sql, parameters, check)\n"
     "        try:\n"
     "            kept[(sql, parameters)] = await asyncio.wrap_future(read.done)\n"
     "            return kept[(sql, parameters)]\n"),
    ("every queued check waits for the lock again", ACCESS,
     "            deadline = read.asked + _LOCK_WAIT\n", "            deadline = time.monotonic() + _LOCK_WAIT\n"),
    ("a locked database is not waited for", ACCESS,
     "                    if not locked or read.abandoned or left <= 0:\n", "                    if True:\n"),
    ("a lock reported with an extended code is not waited for", ACCESS,
     'getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY',
     'getattr(error, "sqlite_errorcode", 0) == sqlite3.SQLITE_BUSY'),
    ("a cancelled check keeps waiting for the lock", ACCESS,
     "                    if not locked or read.abandoned or left <= 0:\n",
     "                    if not locked or left <= 0:\n"),
    ("a cancelled check keeps its statement running", ACCESS,
     "                self.connection.interrupt()  # Ends a statement that is running.\n",
     "                pass\n"),
    ("cancelling a queued check aborts the statement of another", ACCESS,
     "            if not read.done.cancel() and self._running is read:\n",
     "            read.done.cancel()\n            if True:\n"),
    ("cancelling a check takes no lock and can abort the statement behind it", ACCESS,
     "        with self._lock:\n            read.abandoned = True",
     "        if True:\n            read.abandoned = True"),
    ("a read is queued outside the lock", ACCESS,
     "            # Queued under the lock: a read is always ahead of the stop signal\n"
     "            # of close() and never behind a thread that decided to end.\n"
     "            self.jobs.put(read)\n"
     "        return read\n",
     "        self.jobs.put(read)\n"
     "        return read\n"),
    ("the idle thread ends without looking at the queue again", ACCESS,
     "                    if not self.jobs.empty():\n                        continue\n", ""),
    ("a check cancelled while it queued is run anyway", ACCESS,
     "                if not read.done.set_running_or_notify_cancel():\n                    continue\n",
     "                read.done.set_running_or_notify_cancel()\n"),
    ("closing leaves the thread and the file", ACCESS,
     "        self._finalizer.detach()\n"
     "        stopped = self._worker.close()\n"
     "        if stopped is not None:\n"
     "            await asyncio.wrap_future(stopped)\n",
     "        return None\n"),
    ("closing returns before the connection is closed", ACCESS,
     "            stopped = self._stopped\n        try:\n            self.connection.discard()\n",
     "            stopped = self._stopped\n"
     "        if stopped is not None:\n"
     "            stopped.set_result(None)\n"
     "            stopped = None\n"
     "        try:\n"
     "            time.sleep(0.3)\n"
     "            self.connection.discard()\n"),
    ("a close() that is cancelled takes the answer of the thread with it", ACCESS,
     "                    self._stopped.set_running_or_notify_cancel()\n", ""),
    ("a check after closing opens the connection again", ACCESS,
     '            if self._closed:\n                raise ValueError("no active connection")\n', ""),
    ("a read queued behind the stop signal is left waiting", ACCESS,
     '                    read.done.set_exception(ValueError("no active connection"))\n',
     "                    pass\n"),
    ("a reading thread that fails leaves its checks waiting", ACCESS,
     "        except BaseException:\n"
     "            # Not expected. No check may be left waiting for a thread that is gone.\n"
     "            self._end()\n"
     "            raise\n",
     "        except BaseException:\n"
     "            raise\n"),
    ("a forgotten authorizer keeps its thread", ACCESS, FINALIZER,
     "self._finalizer = weakref.finalize(self, int)"),
    ("the finalizer takes a lock", ACCESS, FINALIZER,
     "self._finalizer = weakref.finalize(self, self._worker.close)"),
    ("an idle reader keeps its thread and file", ACCESS,
     "                read = self.jobs.get(timeout=_IDLE_RELEASE)\n", "                read = self.jobs.get()\n"),
    ("an idle reader ends its thread and keeps the file open", ACCESS,
     "                    self._thread = None\n                    self.connection.discard()\n                    return True\n",
     "                    self._thread = None\n                    return True\n"),
    ("the runtime service does not close the policy connection", SERVICE,
     "            await authorizer.close()\n", "            pass\n"),
    ("the runtime service skips the policy connection when an earlier step fails", SERVICE,
     "        finally:\n"
     "            # Last, so that every other part can still be authorized while it\n",
     "        except BaseException:\n"
     "            raise\n"
     "        else:\n"
     "            # Last, so that every other part can still be authorized while it\n"),
    ("the runtime service closes the policy connection first", SERVICE,
     CLOSE_FIRST, "        await self.close_policy_connection()\n" + CLOSE_FIRST),
    ("a gateway stop cut short leaves the policy connection open", GATEWAY,
     "            if close is not None:\n                await close()\n",
     "            if close is not None:\n                pass\n"),
    ("the device lookup takes a cursor and goes back for its row", ROSTER,
     LOOKUP, LOOKUP.replace("await self._conn.execute_fetchall(", "await (await self._conn.execute("),
     "            (device_pubkey,),\n        )\n        row = next(iter(rows), None)",
     "            (device_pubkey,),\n        )).fetchall()\n        row = next(iter(rows), None)"),
    ("the device lookup ignores the state of the owner", ROSTER,
     "WHERE d.device_pubkey=? AND d.status='active' AND u.status='active'",
     "WHERE d.device_pubkey=? AND d.status='active'"),
)


def run_tests(copy: Path, tests) -> tuple[bool, str]:
    paths = [str(copy / source) for source in SOURCES]
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(paths + [os.environ.get("PYTHONPATH", "")]))
    command = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
               "-o", "faulthandler_timeout=120", *tests]
    try:
        done = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=400)
    except subprocess.TimeoutExpired:
        return False, "the tests did not finish"
    first = next((line for line in done.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))), "")
    return done.returncode == 0, first or done.stdout.strip().splitlines()[-1]


def main() -> int:
    wanted = sys.argv[1] if len(sys.argv) > 1 else ""
    with tempfile.TemporaryDirectory(prefix="policy-mutations-") as temporary:
        copy = Path(temporary)
        for source in SOURCES:
            shutil.copytree(ROOT / source, copy / source, ignore=shutil.ignore_patterns("__pycache__"))
        passed, detail = run_tests(copy, sorted({test for tests in TESTS.values() for test in tests}))
        if not passed:
            print(f"The unchanged sources do not pass: {detail}")
            return 1
        missed = 0
        for name, file, *changes in MUTATIONS:
            if wanted not in name:
                continue
            original = (ROOT / file).read_text(encoding="utf-8")
            text = original
            for find, replacement in zip(changes[::2], changes[1::2]):
                if text.count(find) != 1:
                    print(f"NOT APPLIED  {name}: the source no longer has the text to change")
                    missed += 1
                    break
                text = text.replace(find, replacement)
            else:
                (copy / file).write_text(text, encoding="utf-8")
                passed, detail = run_tests(copy, TESTS[file])
                (copy / file).write_text(original, encoding="utf-8")
                missed += passed
                print(("MISSED       " if passed else "noticed      ") + name + ("" if passed else f" -> {detail[:140]}"))
        print("Every mutation was noticed." if not missed else f"{missed} not noticed.")
        return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
