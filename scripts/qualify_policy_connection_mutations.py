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
STAMP = "        stamp = (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, main.st_ctime_ns)\n"
FILES = "        files = (stamp, self._log_seen.file, self._log_written_over, _inode(self._index))\n"
STEP = "        return files, now - self._stamp_seen >= _STAMP_STEP\n"
LOG = "            file = (status.st_dev, status.st_ino)\n"
SEEN = "        if stamp != self._stamp:\n            self._stamp, self._stamp_seen = stamp, now\n"
SAME_CHECK = "read.check is not None and read.check is self._check"
RELEASE = '            self._connection.execute("PRAGMA shrink_memory").close()\n'
LOOK_AT_INDEX = ("    try:\n"
                 "        status = os.stat(path)\n"
                 "    except OSError:\n"
                 "        return None\n"
                 "    return status.st_dev, status.st_ino\n")
LOOK_AT_DATABASE = "            main = os.stat(self._path)\n"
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
    ("pages read for one statement answer the next", ACCESS, RELEASE, ""),
    ("pages read by a statement that found no row answer the next", ACCESS,
     RELEASE, "            if rows:\n    " + RELEASE),
    ("pages read by the later statements of a check answer the next", ACCESS,
     RELEASE, "            if not same_check:\n    " + RELEASE),
    ("a connection that cannot give up its pages is used all the same", ACCESS,
     RELEASE, "            try:\n    " + RELEASE + "            except sqlite3.Error:\n                pass\n"),
    ("looking at the log index opens and closes it, which drops the locks of the process on it", ACCESS,
     LOOK_AT_INDEX,
     "    try:\n"
     "        descriptor = os.open(path, os.O_RDONLY)\n"
     "    except OSError:\n"
     "        return None\n"
     "    try:\n"
     "        status = os.fstat(descriptor)\n"
     "    finally:\n"
     "        os.close(descriptor)\n"
     "    return status.st_dev, status.st_ino\n"),
    ("looking at the log index leaves a descriptor of it open every time", ACCESS,
     LOOK_AT_INDEX,
     "    try:\n"
     "        status = os.fstat(os.open(path, os.O_RDONLY))\n"
     "    except OSError:\n"
     "        return None\n"
     "    return status.st_dev, status.st_ino\n"),
    ("looking at the database file opens and closes it, which drops the locks of the process on it", ACCESS,
     LOOK_AT_DATABASE,
     "            descriptor = os.open(self._path, os.O_RDONLY)\n"
     "            try:\n"
     "                main = os.fstat(descriptor)\n"
     "            finally:\n"
     "                os.close(descriptor)\n"),
    ("a replaced or missing file is not noticed", ACCESS,
     "            kept = (self._connection is not None and current is not None and current == self._files\n"
     "                    and (self._settled or same_check))\n",
     "            kept = self._connection is not None\n"),
    ("a database file put in place under the name is not noticed", ACCESS,
     STAMP, STAMP.replace("main.st_dev, main.st_ino, ", "")),
    ("a database file is known by its number alone, whatever the device", ACCESS,
     STAMP, STAMP.replace("main.st_dev, ", "")),
    ("a file that could not be looked at keeps the times seen before", ACCESS,
     "            self._stamp = None\n            return None, False\n", "            return None, False\n"),
    ("a database file of another size is not noticed", ACCESS, STAMP, STAMP.replace(" main.st_size,", "")),
    ("a database file with another time of writing is not noticed", ACCESS,
     STAMP, STAMP.replace(" main.st_mtime_ns,", "")),
    ("a database file with another time of change is not noticed", ACCESS,
     STAMP, STAMP.replace(", main.st_ctime_ns)", ")")),
    ("a write-ahead log removed or created is not noticed", ACCESS,
     FILES, FILES.replace("self._log_seen.file", "None")),
    ("a write-ahead log put in place under the name is not noticed", ACCESS,
     LOG, LOG.replace("(status.st_dev, status.st_ino)", "(0, 0)")),
    ("a write-ahead log is known by its number alone, whatever the device", ACCESS,
     LOG, LOG.replace("(status.st_dev, status.st_ino)", "(status.st_ino,)")),
    ("a write-ahead log that is gone is taken for the one seen before", ACCESS,
     "        except OSError:\n            return _Log(), True\n        try:\n",
     "        except OSError:\n            return self, True\n        try:\n"),
    ("the last frame seen in a log is compared without its checksum", ACCESS,
     "            held = not seen or frame(seen) == self.last\n",
     "            held = not seen or frame(seen)[:16] == self.last[:16]\n"),
    ("a log written over a second time is taken for the log it was after the first", ACCESS,
     "            self._log_written_over += 1\n", "            self._log_written_over = 1\n"),
    ("only the first hundred frames of a log are looked at", ACCESS,
     "            frames = (status.st_size - _LOG_HEADER) // (page + _FRAME_HEADER)\n",
     "            frames = min(100, (status.st_size - _LOG_HEADER) // (page + _FRAME_HEADER))\n"),
    ("a write-ahead log started over or written over in the same file is not noticed", ACCESS,
     "            held = not seen or frame(seen) == self.last\n", "            held = True\n"),
    ("a write-ahead log is looked at only as far as it went when it was first seen", ACCESS,
     "            while end + step <= frames and frame(end + step):\n",
     "            while not seen and end + step <= frames and frame(end + step):\n",
     "                if frame(middle):\n", "                if not seen and frame(middle):\n"),
    ("a write-ahead log left without a frame is taken for the one seen before", ACCESS,
     "                return _Log(file), not seen  # No frame is left in it.\n",
     "                return _Log(file), True\n"),
    ("a log index removed or put in place is not noticed", ACCESS,
     FILES, FILES.replace("_inode(self._index)", "None")),
    ("a log index is known by its number alone, whatever the device", ACCESS,
     LOOK_AT_INDEX, LOOK_AT_INDEX.replace("return status.st_dev, status.st_ino", "return status.st_ino")),
    ("the files are looked at after the statement, not before the connection is opened", ACCESS,
     RELEASE + "            return rows\n",
     RELEASE + "            if _TRUE_CHANGE_TIME:\n                self._files = self._look()[0]\n            return rows\n"),
    ("times seen for less than a step are relied on", ACCESS,
     "                    and (self._settled or same_check))\n", "                    and True)\n"),
    ("the step is counted on the clock of the file system", ACCESS,
     STEP, STEP.replace("now - self._stamp_seen",
                        "time.time() - max(main.st_mtime_ns, main.st_ctime_ns) / 1e9")),
    ("the step starts over at every look", ACCESS, SEEN, SEEN.replace("        if stamp != self._stamp:\n    ", "")),
    ("times that have just moved are relied on like the ones seen before them", ACCESS,
     SEEN, SEEN.replace("if stamp != self._stamp:", "if self._stamp is None:")),
    ("the step starts over whenever the connection is closed", ACCESS,
     "        self._check = None\n        if connection is not None:\n",
     "        self._check = self._stamp = None\n        if connection is not None:\n"),
    ("a connection opened on times just seen serves other checks too", ACCESS,
     SAME_CHECK, "read.check is not None"),
    ("reads that name no check share a connection opened on times just seen", ACCESS,
     SAME_CHECK, "read.check is self._check"),
    ("a connection opened on times just seen is opened again for each statement of its check", ACCESS,
     "        return _Rows(await self._reader.rows(sql, parameters, self._check))",
     "        return _Rows(await self._reader.rows(sql, parameters))"),
    ("the connection is kept on a host without a time that moves with every write", ACCESS,
     '    return host != "nt"\n', "    return True\n"),
    ("what the host can tell is not asked", ACCESS,
     "        if _TRUE_CHANGE_TIME:\n            current, settled = self._look()\n",
     "        if True:\n            current, settled = self._look()\n"),
    ("on a host that cannot tell, a connection serves more than its check", ACCESS,
     "            kept = self._connection is not None and same_check\n",
     "            kept = self._connection is not None\n"),
    ("a failed statement keeps its connection", ACCESS,
     "            return rows\n        except BaseException:\n            self.discard()\n            raise\n",
     "            return rows\n        except BaseException:\n            raise\n"),
    ("every check opens a new connection", ACCESS,
     "            current, settled = self._look()\n",
     "            current, settled = self._look(); self.discard()\n"),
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
    ("the gateway closes the policy connection before its parts have stopped", GATEWAY,
     "        try:\n            await self._stop_parts()\n        finally:\n",
     "        first = getattr(getattr(self, 'runtime_service', None), 'close_policy_connection', None)\n"
     "        if first is not None:\n            await first()\n"
     "        try:\n            await self._stop_parts()\n        finally:\n"),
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
