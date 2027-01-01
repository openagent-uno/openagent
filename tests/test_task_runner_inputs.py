"""The ephemeral task runner consumes its inputs before the agent can act.

``openagent`` and ``openagent-cli`` are replaced by small fakes on PATH. The
fake server runs a "tool call" as its own child, with the server's uid,
environment and working directory, exactly where a host tool such as
``shell`` runs. The fake ``ask`` triggers that probe, so the result records
what a tool could read during the agent turn.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1] / "apps/server/deploy/task-runner/openagent-task-run"
SECRET = "sk-test-not-a-real-key-7f3a"

FAKE_SERVER = """
import json, os, signal, subprocess, sys, time
args = sys.argv[1:]
agent_dir = args[1]
probe = os.environ["PROBE_DIR"]
if "invite" in args:
    print("oa1-test-ticket")
    sys.exit(0)
if os.environ.get("OLD_SERVER") and "--no-warmup" in args:
    with open(os.path.join(probe, "refused-starts"), "a") as f:
        f.write("x")
    print("Usage: openagent serve [OPTIONS] [AGENT_DIR]", file=sys.stderr)
    print("Error: No such option: --no-warmup", file=sys.stderr)
    sys.exit(2)
if os.environ.get("SERVER_FAILS_WITH"):
    print("Error: the agent directory is in use", file=sys.stderr)
    sys.exit(int(os.environ["SERVER_FAILS_WITH"]))
with open(os.path.join(probe, "serve-started"), "w") as f:
    json.dump(args, f)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
with open(os.path.join(agent_dir, "coordinator_addr.json"), "w") as f:
    f.write("{}")
trigger = os.path.join(agent_dir, "tool-call")
started = time.time()
while not os.path.exists(trigger):
    if os.environ.get("SERVER_EXITS_AFTER") and time.time() - started > float(os.environ["SERVER_EXITS_AFTER"]):
        sys.exit(1)
    time.sleep(0.05)
findings = {}
for path in json.loads(os.environ["PROBE_PATHS"]):
    read = subprocess.run(["cat", path], capture_output=True, text=True)
    findings[path] = read.stdout if read.returncode == 0 else None
listing = subprocess.run(["ls", "-A", os.environ["PROBE_INPUT_DIR"]], capture_output=True, text=True)
findings["listing"] = listing.stdout.split()
with open(os.path.join(probe, "tool-findings.json"), "w") as f:
    json.dump(findings, f)
while True:
    time.sleep(0.1)
"""

FAKE_CLI = """
import json, os, sys, time
args = sys.argv[1:]
probe = os.environ["PROBE_DIR"]
def record(name):
    time.sleep(float(os.environ.get("READS_AFTER", "0")))
    with open(os.path.join(probe, name + ".json"), "w") as f:
        json.dump({"argv": args, "stdin": sys.stdin.read()}, f)
if args[0] == "connect":
    sys.exit(0)
if args[0] == "ask":
    record("ask")
    counter = os.path.join(probe, "ask-count")
    count = int(open(counter).read()) + 1 if os.path.exists(counter) else 1
    with open(counter, "w") as f:
        f.write(str(count))
    if count <= int(os.environ.get("UNREACHABLE", "0")):
        sent = int(os.environ.get("REQUESTS_SENT", "0"))
        error = {"code": os.environ.get("ERROR_CODE", "network_error"), "requests_sent": sent,
                 "retryable": os.environ.get("NOT_RETRYABLE") is None}
        print(json.dumps({"error": error}), file=sys.stderr)
        sys.exit(6)
    if os.environ.get("SETUP_REFUSED"):
        print(json.dumps({"status": "setup_failed", "text": "", "setup": [
            {"method": "POST", "path": "/api/providers", "status": 400, "error": "bad"}]}))
        sys.exit(int(os.environ["SETUP_REFUSED"]))
    if os.environ.get("OLD_CLIENT"):
        print("Usage: openagent-cli ask [OPTIONS]", file=sys.stderr)
        print("Error: No such option: --job-file", file=sys.stderr)
        sys.exit(2)
    if os.environ.get("HANG"):
        time.sleep(600)
    agent_dir = os.path.join(os.environ["TMPDIR"], "openagent-task", "agent")
    open(os.path.join(agent_dir, "tool-call"), "w").close()
    findings = os.path.join(probe, "tool-findings.json")
    while not os.path.exists(findings):
        time.sleep(0.05)
    print(json.dumps({"status": "ok", "text": "done"}))
    sys.exit(0)
sys.exit(2)
"""


@pytest.fixture
def harness(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("openagent", FAKE_SERVER), ("openagent-cli", FAKE_CLI)):
        path = bin_dir / name
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o755)
    inputs = tmp_path / "task"
    inputs.mkdir()
    (inputs / "openagent.yaml").write_text(
        "server_host_tools:\n  browser:\n    proxy: http://user:" + SECRET + "@proxy.test:8080\n",
        encoding="utf-8")
    (inputs / "setup.json").write_text(json.dumps([
        {"method": "POST", "path": "/api/providers", "body": {"api_key": SECRET}}]), encoding="utf-8")
    (inputs / "message.txt").write_text("Summarize the page.", encoding="utf-8")
    probe = tmp_path / "probe"
    probe.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    paths = [str(inputs / name) for name in ("openagent.yaml", "setup.json", "message.txt")]
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
           "TMPDIR": str(work), "PROBE_DIR": str(probe),
           "PROBE_PATHS": json.dumps(paths), "PROBE_INPUT_DIR": str(inputs)}
    return {"inputs": inputs, "probe": probe, "work": work, "env": env, "tmp": tmp_path}


def _run(harness, *extra):
    inputs = harness["inputs"]
    return subprocess.run(
        [sys.executable, str(RUNNER), "--config", str(inputs / "openagent.yaml"),
         "--message-file", str(inputs / "message.txt"), "--setup-file", str(inputs / "setup.json"),
         "--output", str(harness["tmp"] / "result.json"), "--startup-timeout", "20",
         "--timeout", "20", *extra],
        env=harness["env"], capture_output=True, text=True, timeout=60)


def test_a_tool_call_during_the_turn_cannot_read_the_inputs(harness):
    done = _run(harness)
    assert done.returncode == 0, done.stderr

    findings = json.loads((harness["probe"] / "tool-findings.json").read_text())
    assert findings.pop("listing") == []
    assert findings and all(content is None for content in findings.values()), findings

    result = json.loads((harness["tmp"] / "result.json").read_text())
    assert result["status"] == "ok" and result["exit_code"] == 0


def test_the_server_of_one_task_starts_without_background_warmups(harness):
    done = _run(harness)
    assert done.returncode == 0, done.stderr

    argv = json.loads((harness["probe"] / "serve-started").read_text())
    agent_dir = str(harness["work"] / "openagent-task" / "agent")
    assert argv == ["--agent-dir", agent_dir, "serve", "--no-warmup", agent_dir]


def test_a_server_released_before_the_option_is_started_as_before(harness):
    harness["env"]["OLD_SERVER"] = "1"
    done = _run(harness)
    assert done.returncode == 0, done.stderr

    assert (harness["probe"] / "refused-starts").read_text() == "x"
    argv = json.loads((harness["probe"] / "serve-started").read_text())
    agent_dir = str(harness["work"] / "openagent-task" / "agent")
    assert argv == ["--agent-dir", agent_dir, "serve", agent_dir]
    result = json.loads((harness["tmp"] / "result.json").read_text())
    assert result["status"] == "ok" and result["exit_code"] == 0


@pytest.mark.parametrize("code", ["2", "1"])
def test_a_server_that_fails_for_another_reason_is_not_started_again(harness, code):
    harness["env"]["SERVER_FAILS_WITH"] = code
    done = _run(harness)
    assert done.returncode == 10
    assert f"openagent serve exited with {code}" in done.stderr
    assert not (harness["probe"] / "serve-started").exists()
    assert not (harness["probe"] / "ask.json").exists()


def test_setup_and_message_reach_one_client_command_on_stdin_only(harness):
    done = _run(harness)
    assert done.returncode == 0, done.stderr

    ask = json.loads((harness["probe"] / "ask.json").read_text())
    assert ask["argv"][:3] == ["ask", "--job-file", "-"]
    assert "--wait-gateway" in ask["argv"]
    job = json.loads(ask["stdin"])
    assert job["message"] == "Summarize the page."
    assert job["setup"][0]["body"]["api_key"] == SECRET
    assert not any(SECRET in item or str(harness["inputs"]) in item for item in ask["argv"])
    assert (harness["probe"] / "ask-count").read_text() == "1"
    assert not (harness["probe"] / "request.json").exists()


def test_the_job_waits_for_a_gateway_that_is_still_starting(harness):
    harness["env"]["UNREACHABLE"] = "2"
    done = _run(harness)
    assert done.returncode == 0, done.stderr
    assert (harness["probe"] / "ask-count").read_text() == "3"


def test_the_job_is_never_repeated_after_a_request_was_sent(harness):
    harness["env"].update(UNREACHABLE="1", REQUESTS_SENT="1")
    assert _run(harness).returncode != 0
    assert (harness["probe"] / "ask-count").read_text() == "1"


def test_a_refused_setup_is_the_result_and_the_turn_is_not_repeated(harness):
    for client_code, runner_code in (("2", 2), ("0", 10)):
        harness["env"]["SETUP_REFUSED"] = client_code
        (harness["probe"] / "ask-count").unlink(missing_ok=True)
        done = _run(harness, "--keep-inputs")
        assert done.returncode == runner_code
        result = json.loads((harness["tmp"] / "result.json").read_text())
        assert result["status"] == "setup_failed" and result["exit_code"] == runner_code
        assert result["setup"] == [{"method": "POST", "path": "/api/providers", "status": 400, "error": "bad"}]
        assert (harness["probe"] / "ask-count").read_text() == "1"
        import shutil
        shutil.rmtree(harness["work"] / "openagent-task")


def test_a_failure_that_is_not_worth_repeating_is_not_repeated(harness):
    harness["env"].update(UNREACHABLE="5", NOT_RETRYABLE="1", ERROR_CODE="unauthorized")
    done = _run(harness)
    assert done.returncode == 6
    assert (harness["probe"] / "ask-count").read_text() == "1"
    result = json.loads((harness["tmp"] / "result.json").read_text())
    assert result["status"] == "error"
    assert result["error"] == {"code": "unauthorized", "retryable": False, "requests_sent": 0}


def test_the_job_is_given_up_when_the_gateway_never_starts(harness):
    harness["env"]["UNREACHABLE"] = "100000"
    done = subprocess.run(
        [sys.executable, str(RUNNER), "--config", str(harness["inputs"] / "openagent.yaml"),
         "--message-file", str(harness["inputs"] / "message.txt"),
         "--output", str(harness["tmp"] / "result.json"), "--startup-timeout", "3", "--timeout", "20"],
        env=harness["env"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 6
    assert 1 < int((harness["probe"] / "ask-count").read_text()) < 40
    result = json.loads((harness["tmp"] / "result.json").read_text())
    assert result["error"]["code"] == "network_error" and result["duration_seconds"] < 15


def test_a_task_without_setup_sends_an_empty_setup_and_a_real_wait(harness):
    inputs = harness["inputs"]
    done = subprocess.run(
        [sys.executable, str(RUNNER), "--config", str(inputs / "openagent.yaml"),
         "--message-file", str(inputs / "message.txt"), "--output", str(harness["tmp"] / "result.json"),
         "--startup-timeout", "20", "--timeout", "20"],
        env=harness["env"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    ask = json.loads((harness["probe"] / "ask.json").read_text())
    assert json.loads(ask["stdin"]) == {"message": "Summarize the page.", "setup": []}
    assert float(ask["argv"][ask["argv"].index("--wait-gateway") + 1]) > 5


def test_a_large_job_reaches_a_client_that_reads_late(harness):
    big = [{"method": "POST", "path": "/api/providers", "body": {"api_key": SECRET, "note": "x" * 300_000}}]
    (harness["inputs"] / "setup.json").write_text(json.dumps(big), encoding="utf-8")
    harness["env"]["READS_AFTER"] = "1.5"
    done = _run(harness)
    assert done.returncode == 0, done.stderr
    ask = json.loads((harness["probe"] / "ask.json").read_text())
    assert len(json.loads(ask["stdin"])["setup"][0]["body"]["note"]) == 300_000


def test_text_outside_ascii_reaches_the_client_whatever_the_pipe_encoding(harness):
    (harness["inputs"] / "message.txt").write_text("Riassumi la pagina: è già così — 頁", encoding="utf-8")
    harness["env"].update(LC_ALL="C", LANG="C", PYTHONUTF8="0")
    done = _run(harness)
    assert done.returncode == 0, done.stderr
    ask = json.loads((harness["probe"] / "ask.json").read_text())
    assert json.loads(ask["stdin"])["message"] == "Riassumi la pagina: è già così — 頁"
    assert ask["stdin"].isascii()


@pytest.mark.parametrize("setup", [{"method": "GET"}, [{"method": "GET", "path": "/etc/passwd"}],
                                   [{"method": "TRACE", "path": "/api/models"}], ["GET /api/models"]])
def test_a_setup_of_the_wrong_shape_stops_the_run_before_the_server(harness, setup):
    (harness["inputs"] / "setup.json").write_text(json.dumps(setup), encoding="utf-8")
    done = _run(harness)
    assert done.returncode == 10 and "--setup-file" in done.stderr
    assert not (harness["probe"] / "serve-started").exists()


def test_an_older_client_is_named_as_the_cause(harness):
    harness["env"]["OLD_CLIENT"] = "1"
    done = _run(harness)
    assert done.returncode == 10
    assert "older than this runner" in done.stderr


def test_a_setup_that_is_not_json_stops_the_run_before_the_server(harness):
    (harness["inputs"] / "setup.json").write_text("{not json " + SECRET, encoding="utf-8")
    done = _run(harness)
    assert done.returncode == 10
    assert "--setup-file must be JSON" in done.stderr and SECRET not in done.stderr + done.stdout
    assert not (harness["probe"] / "serve-started").exists()


def test_the_client_is_not_awaited_once_the_server_is_gone(harness):
    harness["env"].update(HANG="1", SERVER_EXITS_AFTER="1")
    done = _run(harness)
    assert done.returncode == 11
    result = json.loads((harness["tmp"] / "result.json").read_text())
    assert result["status"] == "error" and result["reason"] == "server_exited"
    assert result["exit_code"] == 11 and 15 < result["duration_seconds"] < 40
    assert (harness["probe"] / "ask-count").read_text() == "1"


def test_the_agent_directory_config_is_private_to_the_runner(harness):
    done = _run(harness)
    assert done.returncode == 0, done.stderr
    config = harness["work"] / "openagent-task" / "agent" / "openagent.yaml"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory modes")
def test_inputs_that_cannot_be_removed_stop_the_run_before_the_server(harness):
    harness["inputs"].chmod(0o500)  # like a read-only Secret volume
    try:
        done = _run(harness)
    finally:
        harness["inputs"].chmod(0o700)
    assert done.returncode == 10
    assert "cannot remove input" in done.stderr and "--keep-inputs" in done.stderr
    assert SECRET not in done.stderr + done.stdout
    assert not (harness["probe"] / "serve-started").exists()
    assert not (harness["probe"] / "ask.json").exists()


def test_keep_inputs_is_an_explicit_opt_out(harness):
    done = _run(harness, "--keep-inputs")
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in harness["inputs"].iterdir()) == [
        "message.txt", "openagent.yaml", "setup.json"]


def test_symlinked_inputs_are_refused_because_their_target_would_survive(harness):
    target = harness["tmp"] / "secret-store"
    target.mkdir()
    real = target / "setup.json"
    (harness["inputs"] / "setup.json").replace(real)
    (harness["inputs"] / "setup.json").symlink_to(real)
    done = _run(harness)
    assert done.returncode == 10
    assert "symbolic link" in done.stderr
    assert not (harness["probe"] / "serve-started").exists()
