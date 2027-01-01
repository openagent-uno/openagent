"""Stopping the network node: a process that exits bounds the drain, a node that lives on waits for it."""
import asyncio
import unittest

from openagent_identity.iroh_node import IrohNode


class _Draining:
    def __init__(self, seconds):
        self.seconds, self.finished = seconds, False

    def node(self):
        return self

    async def shutdown(self):
        await asyncio.sleep(self.seconds)
        self.finished = True


def _started(native):
    node = IrohNode.__new__(IrohNode)
    node._coordinator_rpc_pool = None
    node._coordinator_rpc_stopped = False
    node._node, node._endpoint = native, object()
    return node


class IrohNodeStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_an_exiting_process_waits_only_for_its_grace(self):
        native = _Draining(30)
        node = _started(native)
        await asyncio.wait_for(node.stop(grace=0.05), 2)
        self.assertFalse(native.finished)
        self.assertIsNone(node._node)
        self.assertIsNone(node._endpoint)

    async def test_a_drain_shorter_than_the_grace_completes(self):
        native = _Draining(0.01)
        await _started(native).stop(grace=5)
        self.assertTrue(native.finished)

    async def test_without_a_grace_the_drain_is_awaited(self):
        native = _Draining(0.2)
        await _started(native).stop()
        self.assertTrue(native.finished)

    async def test_a_failing_shutdown_still_releases_the_node(self):
        class Failing(_Draining):
            async def shutdown(self):
                raise RuntimeError("endpoint already closed")

        node = _started(Failing(0))
        await node.stop(grace=0.05)
        self.assertIsNone(node._node)


class IrohNodePortTests(unittest.IsolatedAsyncioTestCase):
    async def _options_of(self, **kwargs):
        from unittest.mock import patch
        import openagent_identity.iroh_node as module

        seen = {}

        class _Native:
            def node(self):
                return self

            def endpoint(self):
                return self

            def node_id(self):
                return "node"

        async def memory_with_options(options):
            return _Native()

        def options(**given):
            seen.update(given)
            return object()

        identity = type("I", (), {"secret_bytes": b"k" * 32})()
        with patch.object(module.iroh, "NodeOptions", options), \
                patch.object(module.iroh.Iroh, "memory_with_options", memory_with_options), \
                patch("iroh.iroh_ffi.uniffi_set_event_loop", lambda loop: None):
            await IrohNode(identity, **kwargs).start()
        return seen

    async def test_a_preferred_port_is_asked_of_the_node(self):
        seen = await self._options_of(bind_port=41234)
        self.assertEqual(seen["ipv4_addr"], "0.0.0.0:41234")

    async def test_without_a_preference_the_node_chooses_its_port(self):
        seen = await self._options_of()
        self.assertNotIn("ipv4_addr", seen)


class IrohNodePortValidationTests(unittest.TestCase):
    def test_a_value_that_is_not_a_port_is_refused_before_the_node_starts(self):
        identity = type("I", (), {"secret_bytes": b"k" * 32})()
        for value in (0, -1, 65536, 70000):
            with self.assertRaises(ValueError, msg=value):
                IrohNode(identity, bind_port=value)
        self.assertEqual(IrohNode(identity, bind_port=65535).bind_port, 65535)
        self.assertIsNone(IrohNode(identity).bind_port)


class RealNodeTests(unittest.IsolatedAsyncioTestCase):
    """The behaviour of the network library itself, which the fakes above cannot show."""

    async def test_the_node_binds_the_port_it_is_asked_for_and_a_second_one_falls_back(self):
        import os
        import socket
        import time
        from unittest.mock import patch

        from openagent_identity.identity import Identity

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", 0))
            port = probe.getsockname()[1]

        def taken() -> bool:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
                try:
                    other.bind(("0.0.0.0", port))
                except OSError:
                    return True
                return False

        self.assertFalse(taken())
        with patch.dict(os.environ, {"OPENAGENT_IROH_DISCOVERY": "none"}):
            first = IrohNode(Identity.generate(), bind_port=port)
            second = IrohNode(Identity.generate(), bind_port=port)
            await first.start()
            try:
                self.assertTrue(taken())
                # The port is a preference: the second node starts elsewhere.
                await second.start()
                self.assertTrue(await second.node_id())
            finally:
                started = time.monotonic()
                await second.stop(grace=0.05)
                bounded = time.monotonic() - started
                await first.stop()
        self.assertLess(bounded, 0.9)
        self.assertIsNone(second._node)
        self.assertIsNone(first._node)


class DevicePortTests(unittest.TestCase):
    def _in(self, root):
        import os
        from unittest.mock import patch
        return patch.dict(os.environ, {"OPENAGENT_USER_DIR": str(root)})

    def test_the_port_is_chosen_once_and_kept(self):
        import os
        import stat
        import tempfile
        from pathlib import Path
        from openagent_identity import user_store

        with tempfile.TemporaryDirectory() as tmp, self._in(Path(tmp) / "user"):
            first = user_store.device_port()
            self.assertTrue(1024 <= first <= 65535)
            stored = Path(tmp) / "user" / "device_port"
            self.assertEqual(stored.read_text(), str(first))
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
            self.assertEqual([p.name for p in stored.parent.iterdir()], ["device_port"])
            self.assertEqual(user_store.device_port(), first)

    def test_a_stored_port_is_used_as_it_is(self):
        import tempfile
        from pathlib import Path
        from openagent_identity import user_store

        with tempfile.TemporaryDirectory() as tmp, self._in(tmp):
            (Path(tmp) / "device_port").write_text("45678\n")
            self.assertEqual(user_store.device_port(), 45678)

    def test_an_unusable_stored_value_means_no_preference(self):
        import tempfile
        from pathlib import Path
        from openagent_identity import user_store

        for text in ("80", "70000", "not a port", "-5", "", "\xff\xfe"):
            with tempfile.TemporaryDirectory() as tmp, self._in(tmp):
                (Path(tmp) / "device_port").write_text(text, encoding="latin-1")
                self.assertIsNone(user_store.device_port(), text)
                # The stored value is left for the person to see and fix.
                self.assertEqual((Path(tmp) / "device_port").read_text(encoding="latin-1"), text)

    def test_a_user_directory_that_cannot_be_created_means_no_preference(self):
        import tempfile
        from pathlib import Path
        from openagent_identity import user_store

        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x")
            with self._in(blocker / "user"):
                self.assertIsNone(user_store.device_port())

    def test_a_port_that_cannot_be_stored_means_no_preference(self):
        import tempfile
        from unittest.mock import patch
        from openagent_identity import identity, user_store

        with tempfile.TemporaryDirectory() as tmp, self._in(tmp):
            with patch.object(identity.tempfile, "mkstemp", side_effect=PermissionError("read-only")):
                self.assertIsNone(user_store.device_port())
            with patch.object(identity.os, "link", side_effect=OSError("no hard links here")):
                self.assertIsNone(user_store.device_port())
            # Nothing half-written is left behind, and a later command chooses.
            import os
            self.assertEqual(os.listdir(tmp), [])
            self.assertIsNotNone(user_store.device_port())

    def test_commands_that_choose_at_the_same_moment_end_with_one_port(self):
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        import openagent_identity

        source = str(Path(openagent_identity.__file__).resolve().parent.parent)
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, OPENAGENT_USER_DIR=str(Path(tmp) / "user"),
                       PYTHONPATH=os.pathsep.join([source, os.environ.get("PYTHONPATH", "")]))
            code = ("import sys, time; from openagent_identity import user_store; "
                    "time.sleep(max(0.0, float(sys.argv[1]) - time.time())); print(user_store.device_port())")
            import time
            at = str(time.time() + 1.5)
            workers = [subprocess.Popen([sys.executable, "-c", code, at], stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, env=env) for _ in range(8)]
            answers = []
            try:
                for worker in workers:
                    out, err = worker.communicate(timeout=30)
                    self.assertEqual(worker.returncode, 0, err)
                    answers.append(out.strip())
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.kill()
                        worker.wait()
            stored = (Path(tmp) / "user" / "device_port").read_text()
            # The file appears whole, so the commands that lost read the winner's port.
            self.assertEqual(set(answers), {stored})
            self.assertEqual([p.name for p in (Path(tmp) / "user").iterdir()], ["device_port"])
