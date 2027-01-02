import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from openagent_server.isolated_task import (
    _json_file,
    _read,
    _Transform,
    _Workspace,
    run_isolated_task,
)


@unittest.skipUnless(hasattr(os, "O_DIRECTORY"), "Linux disposable guest")
class IsolatedChecks(unittest.IsolatedAsyncioTestCase):
    def test_workspace_file_constraints(self):
        with tempfile.TemporaryDirectory() as root:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, directory)
            p = Path(root) / "value"
            for value in (
                b'{"k":true,"k":false}',
                b"NaN",
                b"[1e9999]",
                b"[1",
                b"\xff",
                b" " * 1048576 + b"0",
            ):
                p.write_bytes(value)
                self.assertFalse(_json_file(directory, "value"))
            p.write_text("[1,2,3]")
            self.assertTrue(_json_file(directory, "value"))
            self.assertEqual(_read(directory, "value", 3), (b"[1,", 7))
            (p.parent / "link").symlink_to(p)
            os.mkfifo(p.parent / "pipe")
            for name in ("link", "pipe", "missing", "../value", str(p), ".", ".."):
                self.assertFalse(_json_file(directory, name))

    async def test_transform_requires_typed_exit_status(self):
        shell = AsyncMock()
        shell.call.return_value.is_error = False
        transform = _Transform(shell, "owner", "source", "out")
        for index, value in enumerate((None, False, "0", 0.0)):
            shell.call.return_value.structured_content = {"exit_code": value}
            with self.assertRaises(RuntimeError):
                await transform.invoke(
                    "owner", "transform_json", {"code": "result = data"}, str(index)
                )

    async def test_no_implicit_authority_or_retry(self):
        with self.assertRaises(PermissionError):
            await run_isolated_task(
                endpoint="",
                model="",
                workspace=Path(),
                message="",
                grant_sandbox_shell=False,
            )
        shell = AsyncMock()
        workspace = _Workspace(shell, "owner")
        for principal, name in (("other", "shell_exec"), ("owner", "anything")):
            with self.assertRaises(PermissionError):
                await workspace.invoke(principal, name, {}, "key")
        shell.call.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await workspace.invoke("owner", "shell_exec", {"command": "ignored"}, "key")
        with self.assertRaises(PermissionError):
            await workspace.invoke("owner", "shell_exec", {}, "key")
        shell.call.assert_awaited_once()

    def test_domain_check_rejects_well_formed_but_incorrect_totals(self):
        with tempfile.TemporaryDirectory() as root:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, directory)
            p = Path(root) / "value"

            def check(value):
                return type(value) is int and value * 4 == (100 - 8)

            for candidate in ("368", "25", "true", '{"value":23}'):
                p.write_text(candidate)
                self.assertFalse(_json_file(directory, "value", check))
            p.write_text("23")
            self.assertTrue(_json_file(directory, "value", check))

    async def test_transform_checks_entire_file_and_repairs_once(self):
        import json
        from unittest.mock import patch

        from openagent_core.ephemeral import EphemeralTurnError
        from openagent_server import isolated_task

        class Provider:
            def __init__(self):
                self.history = []

            async def reply(self, context, messages, tools):
                self.history.append(messages[-1])
                n = len(self.history)
                if n % 2 == 0:
                    return {"role": "assistant", "content": "written"}
                code = "result = sum(data[:2])" if n == 1 else "result = sum(data)"
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": str(n),
                            "type": "function",
                            "function": {
                                "name": "transform_json",
                                "arguments": json.dumps({"code": code}),
                            },
                        }
                    ],
                }

        with tempfile.TemporaryDirectory() as root:
            work = Path(root)
            (work / "data.json").write_text("[7, 8, 99999]")
            config = {
                "endpoint": "http://unused",
                "model": "unused",
                "workspace": work,
                "message": "Sum all",
                "grant_sandbox_shell": True,
                "json_output": "sum.json",
                "preview_input": "data.json",
                "transform_json": True,
            }
            provider = Provider()
            with patch.object(
                isolated_task, "OpenAIChatTurnProvider", return_value=provider
            ):
                result = await run_isolated_task(
                    **config, check_json=lambda value: value == 100014
                )
                self.assertEqual(result.tool_calls, 2)
                self.assertEqual((work / "sum.json").read_text(), "100014")
                self.assertNotIn("99999", provider.history[0]["content"])
                self.assertNotIn("100014", provider.history[2]["content"])
                with self.assertRaises(FileExistsError):
                    await run_isolated_task(**config)
                (work / "sum.json").unlink()
                provider.history.clear()
                with self.assertRaisesRegex(EphemeralTurnError, "verification_failed"):
                    await run_isolated_task(**config, check_json=lambda _: False)
                self.assertEqual(len(provider.history), 4)

    async def test_inline_python_passes_one_quoted_script(self):
        import shlex
        from types import SimpleNamespace

        shell = AsyncMock()
        shell.call.return_value = SimpleNamespace(
            is_error=False, structured_content={"exit_code": 0}
        )
        workspace = _Workspace(shell, "owner")
        code = """print("It's one command. $(date)")"""
        await workspace.invoke("owner", "run_python", {"code": code}, "key")
        tool, args = shell.call.await_args.args
        self.assertEqual(tool, "shell_exec")
        self.assertEqual(shlex.split(args["command"]), ["python3", "-B", "-c", code])
        with self.assertRaises(PermissionError):
            await workspace.invoke("owner", "shell_exec", {}, "key")

    async def test_host_regression_exercises_independent_instances_in_guest(self):
        import json
        from unittest.mock import patch

        from openagent_core.ephemeral import EphemeralTurnError
        from openagent_server import isolated_task

        class Writer:
            def __init__(self):
                self.calls = 0

            async def reply(self, context, messages, tools):
                self.calls += 1
                if self.calls % 2 == 0:
                    return {"role": "assistant", "content": "done"}
                code = (
                    "class Record:\n    entries = []"
                    if self.calls == 1
                    else "class Record:\n    def __init__(self): self.entries = []"
                )
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": str(self.calls),
                            "type": "function",
                            "function": {
                                "name": "shell_exec",
                                "arguments": json.dumps(
                                    {
                                        "command": "cat > record.py <<'END'\n"
                                        + code
                                        + "\nEND"
                                    }
                                ),
                            },
                        }
                    ],
                }

        with tempfile.TemporaryDirectory() as root:
            writer = Writer()
            args = {
                "endpoint": "http://unused",
                "model": "unused",
                "workspace": Path(root),
                "message": "fix state",
                "grant_sandbox_shell": True,
            }
            with patch.object(
                isolated_task, "OpenAIChatTurnProvider", return_value=writer
            ):
                result = await run_isolated_task(
                    **args,
                    test_command="python3 -B -c 'from record import Record; a=Record(); a.entries.append(1); assert not Record().entries'",
                )
                self.assertEqual(result.tool_calls, 2)
                writer.calls = 0
                with self.assertRaisesRegex(EphemeralTurnError, "verification_failed"):
                    await run_isolated_task(**args, test_command="exit 1")
                self.assertEqual(writer.calls, 4)

    async def test_duplicate_success_never_runs_again_until_an_intervening_command(
        self,
    ):
        from types import SimpleNamespace

        shell = AsyncMock()
        workspace = _Workspace(shell, "owner")
        shell.call.return_value = SimpleNamespace(
            is_error=False, structured_content={"exit_code": 0}
        )

        async def submit(command, key):
            return await workspace.invoke(
                "owner", "shell_exec", {"command": command}, key
            )

        self.assertEqual((await submit("write", "1"))["exit_code"], 0)
        self.assertFalse((await submit("write", "2"))["executed"])
        self.assertFalse((await submit("write", "3"))["executed"])
        self.assertEqual(shell.call.await_count, 1)
        await submit("read", "4")
        await submit("write", "5")
        shell.call.return_value.structured_content = {"exit_code": 1}
        await submit("search", "6")
        await submit("search", "7")
        self.assertEqual(shell.call.await_count, 5)

    def test_selected_file_samples_are_bounded_and_do_not_follow_links(self):
        from openagent_server.isolated_task import _file_samples

        with tempfile.TemporaryDirectory() as root:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, directory)
            nested = Path(root) / "folder"
            nested.mkdir()
            (nested / "data").write_text("a" * 2048 + "tail")
            (nested / "private").write_text("not selected")
            (Path(root) / "alias").symlink_to(nested)
            sample = _file_samples(directory, ["folder/data"] * 60)
            self.assertEqual(sample.count("a" * 400), 30)
            self.assertNotIn("tail", sample)
            self.assertNotIn("not selected", sample)
            for path in ("alias/data", "/data", "../data", "folder/../data"):
                with self.assertRaises((ValueError, OSError)):
                    _file_samples(directory, [path])

    async def test_unparsed_command_is_never_delivered(self):
        from unittest.mock import patch

        from openagent_core.ephemeral import EphemeralTurnError
        from openagent_server import isolated_task

        provider = AsyncMock()
        provider.reply.side_effect = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "1",
                        "type": "function",
                        "function": {
                            "name": "shell_exec",
                            "arguments": '{"command":"pwd"}',
                        },
                    }
                ],
            },
            *[{"role": "assistant", "content": "<tool_call>pwd</tool_call>"}] * 2,
        ]
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(
                isolated_task, "OpenAIChatTurnProvider", return_value=provider
            ),
            self.assertRaisesRegex(EphemeralTurnError, "verification_failed"),
        ):
            await run_isolated_task(
                endpoint="http://unused",
                model="unused",
                workspace=Path(root),
                message="show path",
                grant_sandbox_shell=True,
            )
        self.assertEqual(provider.reply.await_count, 3)

    async def test_final_receipt_reports_no_remaining_calls_even_on_repeat(self):
        from types import SimpleNamespace

        from openagent_server.isolated_task import _TOOL_LIMIT

        shell = AsyncMock()
        shell.call.return_value = SimpleNamespace(
            is_error=False, structured_content={"exit_code": 0}
        )
        workspace = _Workspace(shell, "owner")
        for i in range(_TOOL_LIMIT):
            result = await workspace.invoke(
                "owner", "shell_exec", {"command": "write"}, str(i)
            )
            if i >= _TOOL_LIMIT - 3:
                self.assertEqual(result["remaining_tool_calls"], _TOOL_LIMIT - i - 1)
        self.assertIn("plain text", result["next_step"])
        self.assertFalse(result["executed"])
        shell.call.assert_awaited_once()

    async def test_auto_artifact_independent_source_check_and_repair(self):
        import json
        from unittest.mock import patch

        from openagent_core.ephemeral import EphemeralTurnError
        from openagent_server import isolated_task

        def step(n, code):
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": str(n),
                        "type": "function",
                        "function": {
                            "name": "transform_json",
                            "arguments": json.dumps({"code": code}),
                        },
                    }
                ],
            }

        with tempfile.TemporaryDirectory() as root:
            work = Path(root)
            source, out = work / "source.json", work / "answer.json"
            source.write_text("[7, 1, 21]")
            options = {
                "endpoint": "http://unused",
                "model": "unused",
                "workspace": work,
                "message": "write answer.json",
                "grant_sandbox_shell": True,
                "preview_input": source.name,
                "json_output": out.name,
                "auto_route": True,
                "artifact_only": True,
            }
            seen = []

            def independent(original, result):
                seen.append(result)
                total = sum(original)
                original.clear()
                return type(result) is int and result == total

            provider = AsyncMock()
            with patch.object(
                isolated_task, "OpenAIChatTurnProvider", return_value=provider
            ):
                provider.reply.side_effect = [
                    step(1, "result = sum(data[:2])"),
                    step(2, "result = sum(data)"),
                ]
                result = await run_isolated_task(
                    **options, verify_transform=independent
                )
                self.assertEqual(seen, [8, 29])
                self.assertEqual(result.tool_calls, 2)
                self.assertEqual(provider.reply.await_count, 2)
                self.assertEqual(out.read_text(), "29")
                self.assertEqual(
                    [x.name for x in provider.reply.await_args.args[2]],
                    ["transform_json"],
                )
                out.unlink()
                provider.reply.side_effect = [
                    step(1, "result = sum(data)"),
                    step(2, "raise ValueError()"),
                ]
                with self.assertRaisesRegex(EphemeralTurnError, "verification_failed"):
                    await run_isolated_task(
                        **options, verify_transform=lambda *_: False
                    )
                out.unlink()
                provider.reply.side_effect = [
                    step(1, "open('source.json','w').write('[]'); result=0")
                ]
                with self.assertRaisesRegex(
                    EphemeralTurnError, "verification_unavailable"
                ):
                    await run_isolated_task(**options)
                for overrides in (
                    {"auto_route": 1},
                    {"transform_json": True},
                    {"preview_input": None},
                    {"json_output": "note.txt"},
                ):
                    with self.assertRaises(ValueError):
                        await run_isolated_task(**(options | overrides))

    async def test_native_call_format_retry_once_before_effects_only(self):
        from openagent_core.ephemeral import EphemeralProviderReply
        from openagent_server.isolated_task import _ArtifactProvider

        def response(text, n):
            return EphemeralProviderReply(
                {"role": "assistant", "content": text},
                usage={"total_tokens": n},
            )

        invalid = response("transform_json>\nprivate-content", 8)
        client = AsyncMock()
        client.reply.side_effect = [invalid, invalid, invalid]
        provider = _ArtifactProvider(client)
        first = await provider.reply("ctx", [], ())
        self.assertEqual(first.usage["total_tokens"], 16)
        self.assertNotIn("private-content", str(client.reply.await_args))
        await provider.reply("ctx", [], ())
        self.assertEqual(client.reply.await_count, 3)
        for msg in (
            response("cannot complete", 1),
            invalid | {"tool_calls": [{"id": "a"}]},
        ):
            client = AsyncMock()
            client.reply.return_value = EphemeralProviderReply(msg)
            await _ArtifactProvider(client).reply("ctx", [], ())
            client.reply.assert_awaited_once()

    async def test_full_preview_permission_has_a_byte_limit(self):
        import json
        from unittest.mock import patch

        from openagent_core.ephemeral import EphemeralTurnError
        from openagent_server import isolated_task

        provider = AsyncMock()
        provider.reply.return_value = {"role": "assistant", "content": "no artifact"}
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(
                isolated_task, "OpenAIChatTurnProvider", return_value=provider
            ),
        ):
            work = Path(root)
            opts = {
                "endpoint": "http://unused",
                "model": "unused",
                "workspace": work,
                "message": "write answer.json",
                "grant_sandbox_shell": True,
                "preview_input": "source.json",
                "json_output": "answer.json",
                "auto_route": True,
                "artifact_only": True,
            }
            for permit, length, visible in [
                (False, 1, False),
                (True, 1, True),
                (True, 2100, False),
            ]:
                (work / "source.json").write_text(
                    json.dumps(["à" * length, "b", "marker-value"], ensure_ascii=False)
                )
                with self.assertRaisesRegex(EphemeralTurnError, "verification_failed"):
                    await run_isolated_task(**opts, include_small_input=permit)
                self.assertEqual(
                    "marker-value" in provider.reply.await_args.args[1][-1]["content"],
                    visible,
                )
            with self.assertRaises(ValueError):
                await run_isolated_task(**opts, include_small_input=1)
