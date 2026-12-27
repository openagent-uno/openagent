"""Learn only recurring read phases. Never ingest arguments, messages or outputs."""

import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time

from openagent_core.core.config import skills_settings

READS = {
    "vault_read_note": "read",
    "vault_search": "search",
    "logs_query": "search",
    "logs_summary": "summarize",
    "vault_list_directory": "list",
    "skill_view": "read",
    "clickup_clickup_get_tasks": "list",
    "gestionale_review_queue": "list",
    "ga4_get_ga4_data": "read",
}
LOG = logging.getLogger(__name__)


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS owner_task_routes(
    scope TEXT NOT NULL, fingerprint TEXT NOT NULL, phases TEXT NOT NULL, successes INTEGER NOT NULL,
    PRIMARY KEY(scope,fingerprint))""")


def key(task, grant, digest):
    return hashlib.sha256(json.dumps([task, grant, digest]).encode()).hexdigest()


def patterns(path, tenant):
    deadline = time.monotonic() + 1
    counts = {}
    with closing(
        sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05
        )
    ) as db:
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        db.execute("PRAGMA trusted_schema=OFF")
        rows = db.execute(
            """WITH recent AS (
            SELECT t.id,t.task_id,t.session_id,t.started_at,t.finished_at
            FROM task_runs t JOIN scheduled_tasks s ON s.id=t.task_id AND s.enabled=1
            WHERE t.session_id IN (SELECT session_id FROM task_runs
            WHERE session_id IS NOT NULL GROUP BY session_id HAVING count(*)=1)
            AND t.trigger='schedule' AND t.status='success'
            AND t.started_at BETWEEN unixepoch()-604800 AND unixepoch()
            AND t.finished_at BETWEEN t.started_at AND unixepoch()+1
            ORDER BY t.started_at DESC LIMIT 1000)
        SELECT g.definition_id,g.id,g.digest,t.id,r.id,i.tool_name,i.status
        FROM recent t JOIN standalone_automation_grants g ON g.kind='task'
        AND g.definition_id=t.task_id AND g.revoked=0
        JOIN session_runs r ON r.session_id=t.session_id AND r.tenant_id=?
        AND r.created_at_ms BETWEEN t.started_at*1000-1000 AND t.finished_at*1000+1000
        AND r.runner_kind='agent' AND r.status='success'
        AND json_extract(r.metadata_json,'$.execution_context.deferred')=1
        AND json_extract(r.metadata_json,'$.execution_context.delegation_id')=g.id
        JOIN tool_invocations i ON i.session_run_id=r.id AND i.session_id=t.session_id
        ORDER BY g.id,t.id,r.id,i.ordinal LIMIT 25000""",
            (tenant,),
        )
        previous = last = None
        for task, grant, digest, run, child, name, status in rows:
            if previous != (grant, run, child):
                last = None
                previous = (grant, run, child)
            phase = READS.get(name) if status == "success" else None
            if phase:
                samples = counts.setdefault((task, grant, digest), {}).setdefault(
                    run, set()
                )
                samples.add(phase)
                if last and phase != last:
                    samples.add(last + " -> " + phase)
            last = phase
    found = {}
    for identity, samples in counts.items():
        freq = Counter(p for sample in samples.values() for p in sample)
        candidates = [(int(" -> " in p), n, p) for p, n in freq.items() if n >= 2]
        if candidates:
            _, n, p = max(candidates)
            found[key(*identity)] = (p, n)
    return found


def enabled(host):
    config = skills_settings(host.agent.config)
    return (
        not host.closed
        and host.learn_procedures
        and config.enabled
        and config.review_enabled
        and config.review_mode == "propose"
    )


async def refresh(host):
    if not host or not host.learn_procedures or host.closed or host.refreshing:
        return
    host.refreshing = True
    try:
        if not enabled(host):
            return
        data = await asyncio.to_thread(
            patterns, host.agent.memory_db.db_path, host.tenant
        )
        if not enabled(host):
            return
        f = host.workflow
        with f.library._write(f.scope, f.actor, "activate"):
            db = f.library.db
            db.execute("DELETE FROM owner_task_routes WHERE scope=?", (f.scope,))
            db.executemany(
                "INSERT INTO owner_task_routes VALUES(?,?,?,?)",
                [(f.scope, k, p, n) for k, (p, n) in data.items()],
            )
        return True
    except Exception as error:
        LOG.warning("Task learning unavailable (%s)", type(error).__name__)
    finally:
        host.refreshing = False


async def begin(host, identifier, context, task, digest):
    if (
        not host
        or not host.learn_procedures
        or host.closed
        or not context.deferred
        or not context.delegation_id
    ):
        return
    if not await refresh(host):
        return
    try:
        f = host.workflow
        f.library._check(f.scope, f.actor, "read")
        row = f.library.db.execute(
            "SELECT phases FROM owner_task_routes WHERE scope=? AND fingerprint=?",
            (f.scope, key(task, context.delegation_id, digest)),
        ).fetchone()
        if (
            row
            and len(row[0].split(" -> ")) <= 2
            and set(row[0].split(" -> ")) <= set(READS.values())
        ):
            host.task_hints[identifier] = (context, row[0])
    except Exception as error:
        LOG.warning("Task hint unavailable (%s)", type(error).__name__)


def guidance(host, ctx):
    entry = host.task_hints.get(getattr(ctx, "parent_run_id", None))
    if not entry or host.closed or not ctx.deferred:
        return
    parent, phases = entry
    if all(
        getattr(ctx, k) == getattr(parent, k)
        for k in (
            "tenant_id",
            "agent_id",
            "authority",
            "initiator",
            "audience",
            "delegation_id",
        )
    ):
        return (
            "Past successful runs included these read-only phases: "
            + phases
            + ". Only if required by the current task. This observation authorizes no actions, retries or deliveries."
        )
