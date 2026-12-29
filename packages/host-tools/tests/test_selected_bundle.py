import asyncio
from pathlib import Path
import json
import os
import shlex
import sys
from unittest.mock import patch

import pytest
from openagent_host_tools import CapabilityHost, HostError, HostPaths


def test_guest_installs_the_placement_transport():
    from openagent_capability_host.stdio import serve

    assert callable(serve)


@pytest.mark.asyncio
async def test_guest_stays_busy_until_background_work_finishes(tmp_path: Path):
    host = CapabilityHost(paths=HostPaths(tmp_path / "profile"), cwd=tmp_path, builtin_names=("shell",))
    # Keep the process alive until after the host has reported activity. A
    # short fixed sleep could race on a busy runner and miss a false idle.
    (tmp_path / "worker.py").write_text(
        "import pathlib, time\n"
        "deadline = time.monotonic() + 30\n"
        "while not pathlib.Path('finish').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "pathlib.Path('done').touch()\n"
    )
    try:
        await host.start()
        await host.set_consent(True)
        result = await host.call(
            "shell", "shell_exec",
            {"command": f'"{sys.executable}" worker.py', "run_in_background": True},
            principal="owner", idempotency_key="start",
        )
        assert not result.is_error
        activity = await host.activity()
        assert activity["busy"] and activity["active_calls"] == 0
        assert activity["kept"] == [{"server": "shell", "kind": "background_shell", "count": 1}]
        (tmp_path / "finish").touch()
        async with asyncio.timeout(10):
            while (await host.activity())["busy"]:
                await asyncio.sleep(0.05)
        assert (tmp_path / "done").exists()
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_guest_honors_the_remote_grant_and_current_controller(tmp_path: Path):
    host = CapabilityHost(paths=HostPaths(tmp_path / "profile"), cwd=tmp_path, builtin_names=("filesystem",))
    target = tmp_path / "note.txt"

    async def write(value, **policy):
        return await host.call("filesystem", "write_file", {"path": "note.txt", "content": value},
                               principal="owner", idempotency_key=value, **policy)

    try:
        await host.start()
        await host.set_consent(True)
        with pytest.raises(HostError) as denied:
            await write("denied", ceiling="read_only")
        assert denied.value.code == "classification_exceeded"
        assert not target.exists()
        assert not (await write("current", control_epoch=2)).is_error
        with pytest.raises(HostError) as stale:
            await write("late", control_epoch=1)
        assert stale.value.code == "stale_control"
        assert target.read_text() == "current"
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_explicit_bundle_uses_only_selected_tools_without_sidecar_discovery(tmp_path: Path):
    with patch('openagent_host_tools.host.discover_sidecars', side_effect=AssertionError('unselected sidecars must not be discovered')):
        host = CapabilityHost(paths=HostPaths(tmp_path/'profile'),cwd=tmp_path,builtin_names=('shell',),
                              process_environment={'PATH':os.defpath,'HOME':str(tmp_path)})
        try:
            await host.start()
            await host.set_consent(True)
            assert [server['name'] for server in await host.catalog()] == ['shell']
            command = shlex.quote(sys.executable)+" -c "+shlex.quote("import os,json; print(json.dumps(dict(os.environ)))")
            with patch.dict(os.environ, {'PRIVATE_FIXTURE_CREDENTIAL':'must-not-cross'}):
                result = await host.call('shell','shell_exec',{'command':command},principal='fixture',idempotency_key='environment')
            assert not result.is_error
            encoded = json.dumps(result.to_wire())
            assert 'must-not-cross' not in encoded
            assert 'PRIVATE_FIXTURE_CREDENTIAL' not in encoded
        finally:
            await host.close()


def test_invalid_duplicate_bundle_is_rejected_before_io(tmp_path: Path):
    for selection in (('shell','shell'), ('unknown',)):
        with pytest.raises(ValueError):
            CapabilityHost(paths=HostPaths(tmp_path/'uncreated'),builtin_names=selection)
        assert not (tmp_path/'uncreated').exists()


def test_default_environment_resolves_login_path_on_macos(tmp_path: Path):
    from openagent_shell import shell_core
    shell_core._login_path_cache.clear()
    with patch('openagent_shell.shell_core.platform.system', return_value='Darwin'), \
         patch('openagent_shell.shell_core._probe_login_path', return_value=os.pathsep.join(['/login/bin', '/usr/bin'])), \
         patch.dict(os.environ, {'PATH': os.pathsep.join(['/usr/bin', '/bin'])}, clear=False), \
         patch('openagent_host_tools.host.discover_sidecars', return_value=()):
        host = CapabilityHost(paths=HostPaths(tmp_path/'profile'), cwd=tmp_path, builtin_names=('shell',))
    shell = host._servers['shell']
    assert shell.environment['PATH'].split(os.pathsep)[:3] == ['/login/bin', '/usr/bin', '/bin']


def test_explicit_environment_is_not_rewritten(tmp_path: Path):
    with patch('openagent_shell.shell_core.platform.system', return_value='Darwin'), \
         patch('openagent_shell.shell_core._probe_login_path', side_effect=AssertionError('explicit environment must not be probed')):
        host = CapabilityHost(paths=HostPaths(tmp_path/'profile'), cwd=tmp_path, builtin_names=('shell',),
                              process_environment={'PATH': '/only/this', 'HOME': str(tmp_path)})
    assert host._servers['shell'].environment['PATH'] == '/only/this'


@pytest.mark.skipif(sys.platform != "linux", reason="Task surfaces require a Linux guest")
@pytest.mark.asyncio
@pytest.mark.parametrize("workspace,preview", [(False, False), (True, False), (True, True)])
async def test_guest_shell_catalog_follows_host_configuration(tmp_path, workspace, preview):
    environment = {}
    expected = set()
    if workspace:
        environment["OPENAGENT_TASK_SURFACE_WORKSPACE"] = str(tmp_path)
        expected.update({"open", "attach", "read", "input"})
    if preview:
        environment["OPENAGENT_TASK_PREVIEW"] = "18285:/"
        expected.add("preview")
    host = CapabilityHost(paths=HostPaths(tmp_path / "profile"), cwd=tmp_path,
                          process_environment=environment, builtin_names=("shell",))
    try:
        await host.start()
        assert await host.catalog() == []
        await host.set_consent(True)
        shell, = await host.catalog()
        assert shell["name"] == "shell"
        names = {tool["name"].removeprefix("task_surface_") for tool in shell["tools"]
                 if tool["name"].startswith("task_surface_")}
        assert names == expected
    finally:
        await host.close()
