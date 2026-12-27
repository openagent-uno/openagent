from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
import pytest
from openagent_server import task_learning as tasks, skill_prose as prose
from test_procedure_learning import setup, owner, turn
from test_skill_impact import provider
from test_skill_fusion import seed, NAME, TASK
from test_skill_prose import EDIT, TEXT, runtime_registry

FILES = {
    "scripts/demo.py": "raise RuntimeError('inert')",
    "references/rules.md": "Cite sources",
    "templates/row.md": "First column",
}


async def test_package_roundtrip(owner, provider):
    f = owner[0].workflow
    seed(f)
    for i, files in enumerate((FILES, {}, FILES, None), 1):
        data = {"body": TEXT if i < 4 else TEXT + "!"}
        if files is not None:
            data["files"] = files
        provider.return_value.content = json.dumps(data)
        assert "activated" in str(await turn(owner, "edit" + str(i), EDIT))
        assert prose.resources(f, NAME, 1, i) == (FILES if files is None else files)
    block = str(await turn(owner, "use", TASK))
    assert "Cite sources" in block and "First column" in block and "inert" not in block
    assert "inert" in str(
        await turn(owner, "inspect", f"Mostra skill {NAME} scripts/demo.py")
    )
    for j in (0, 1, 2):
        assert "activated" in str(
            await turn(owner, "reset" + str(j), f"Restore skill {NAME} r{j}")
        )
        assert prose.resources(f, NAME, 1, j + 5) == (FILES if j == 1 else {})
    assert not f.library.db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize(
    "files",
    [
        None,
        [],
        {"/tmp/x": "a"},
        {"scripts/../x.py": "x"},
        {"scripts/A.sh": "x"},
        {"scripts/a.py": "\0"},
        {"scripts/a.py": " "},
        {"references/a.md": "a" * 8001},
        {f"templates/{i}.md": "x" for i in range(9)},
        {f"templates/{i}.md": "x" * 6000 for i in range(3)},
    ],
)
def test_bad_files(files):
    assert not prose.parse(json.dumps(dict(body="ok", files=files)))
    assert not prose.parse('{"body":"ok","files":{},"files":{}}')


def fixture(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE scheduled_tasks(id,enabled);
        CREATE TABLE task_runs(id,task_id,session_id,started_at,finished_at,trigger,status);
        CREATE TABLE standalone_automation_grants(id,kind,definition_id,digest,revoked);
        CREATE TABLE session_runs(id,session_id,tenant_id,created_at_ms,runner_kind,status,metadata_json);
        CREATE TABLE tool_invocations(session_run_id,session_id,ordinal,tool_name,status);
        INSERT INTO scheduled_tasks VALUES('private',1);
        INSERT INTO standalone_automation_grants VALUES('grant','task','private','revision',0);
        """)
        for run in (1, 2):
            db.execute(
                "INSERT INTO task_runs VALUES(?,'private',?,unixepoch()-5,unixepoch(),'schedule','success')",
                (run, run),
            )
            db.execute(
                """INSERT INTO session_runs VALUES(?,?,'team',unixepoch()*1000,'agent','success',
            '{"execution_context":{"delegation_id":"grant","deferred":true}}')""",
                (run, run),
            )
            for i, name in enumerate(
                ("vault_search", "vault_read_note", "send_mail", "private")
            ):
                db.execute(
                    "INSERT INTO tool_invocations VALUES(?,?,?,?,'success')",
                    (run, run, i, name),
                )


@pytest.mark.parametrize(
    "change",
    [
        "scheduled_tasks SET enabled=0",
        "standalone_automation_grants SET revoked=1",
        "task_runs SET trigger='automatic-retry' WHERE id=2",
        "task_runs SET status='failed' WHERE id=2",
        "session_runs SET tenant_id='other' WHERE id=1",
        "session_runs SET metadata_json='{}'",
        "session_runs SET status='failed'",
        "tool_invocations SET status='failed' WHERE session_id=1",
        "tool_invocations SET session_id=3",
        "task_runs SET started_at=1",
    ],
)
def test_filtered(tmp_path, change):
    db = tmp_path / "source"
    fixture(db)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE " + change)
    assert tasks.patterns(db, "team") == {}


async def test_isolated_scheduled(owner, tmp_path):
    host, agent, _, ctx = owner
    path = tmp_path / "source"
    fixture(path)
    agent.memory_db = SimpleNamespace(db_path=path)
    parent = replace(ctx, deferred=True, delegation_id="grant")
    child = replace(parent, parent_run_id="parent", session_id="child")
    for revision in ("wrong", "revision"):
        await tasks.begin(host, "parent", parent, "private", revision)
        if revision == "wrong":
            assert not host.blocks(child)
    assert "search -> read" in agent.host_prompt_provider.prompt_blocks(child)[0].text
    for other in (
        ctx,
        parent,
        replace(child, deferred=False),
        replace(child, delegation_id="other"),
        replace(child, agent_id="b"),
    ):
        assert not host.blocks(other)
    rows = host.workflow.library.db.execute(
        "SELECT * FROM owner_task_routes"
    ).fetchall()
    assert len(rows) == 1 and rows[0][2:] == ("search -> read", 2)
    assert "private" not in str(rows) and "grant" not in str(rows)
    assert "Scheduled read patterns: 1" in str(
        await turn(owner, "impact", "Efficacia skill")
    )
    with sqlite3.connect(path) as db:
        db.execute("UPDATE tool_invocations SET status='failed' WHERE ordinal=1")
    await tasks.refresh(host)
    assert host.workflow.library.db.execute(
        "SELECT phases FROM owner_task_routes"
    ).fetchone() == ("search",)


async def test_stale_and_duplicate(owner, tmp_path):
    host, agent, _, ctx = owner
    path = tmp_path / "source"
    fixture(path)
    agent.memory_db = SimpleNamespace(db_path=path)
    parent = replace(ctx, deferred=True, delegation_id="grant")
    assert await tasks.refresh(host)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO task_runs SELECT 3,task_id,session_id,started_at,finished_at,trigger,status FROM task_runs WHERE id=2"
        )
    assert not tasks.patterns(path, "team")
    agent.config["skills"]["enabled"] = False
    assert not await tasks.refresh(host)
    agent.config["skills"]["enabled"] = True
    path.unlink()
    await tasks.begin(host, "x", parent, "private", "revision")
    assert not host.task_hints and not path.exists()
