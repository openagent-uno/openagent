"""Select an operator-configured reserve before inference, without rerunning a job."""

import asyncio
from contextlib import closing
from dataclasses import replace
import logging
from pathlib import Path
import sqlite3
import time
from openagent_core.contracts import ResourceRef
from openagent_core.core.execution_profile import strict_local_only_active
from openagent_core.core.dry_run import is_dry_run

LOG = logging.getLogger(__name__)


def unavailable(path, tenant, source, grant):
    # A successful primary clears the signal. Reserve outcomes cannot extend it.
    deadline = time.monotonic() + 0.5
    with closing(
        sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05
        )
    ) as db:
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        row = db.execute(
            """SELECT t.status='failed' AND r.status='failed'
            AND t.error LIKE 'No available ChatGPT accounts%'
            FROM task_runs t JOIN scheduled_tasks s ON s.id=t.task_id AND s.enabled=1
            CROSS JOIN session_runs r ON r.session_id=t.session_id AND r.tenant_id=?
            AND r.runner_kind='agent' AND (r.model=? OR r.model IS NULL) AND +r.status IN ('failed','success')
            JOIN standalone_automation_grants g ON g.id=json_extract(r.metadata_json,'$.execution_context.delegation_id')
            AND json_extract(r.metadata_json,'$.execution_context.deferred')=1
            AND json_extract(r.metadata_json,'$.execution_context.parent_run_id') IS NOT NULL
            AND json_extract(r.metadata_json,'$.model_ref')=s.model
            AND g.id=? AND g.revoked=0 AND g.kind='task' AND g.definition_id=s.id
            WHERE s.model=? AND t.trigger='schedule' AND t.status IN ('failed','success')
            AND NOT EXISTS (SELECT 1 FROM domain_events e WHERE e.run_id=r.id AND e.event_type='run.reserve_selected')
            AND (t.status='success' OR t.error LIKE 'No available ChatGPT accounts%')
            AND t.finished_at BETWEEN unixepoch()-86400 AND unixepoch()+1
            AND r.created_at_ms BETWEEN t.started_at*1000-1000 AND t.finished_at*1000+1000
            ORDER BY t.finished_at DESC,t.id DESC LIMIT 1""",
            (tenant, source.split(":", 1)[1], grant, source),
        ).fetchone()
        return bool(row and row[0])


async def select(host, req, ctx, runtime):
    entry = host.scheduled_parents.get(ctx.parent_run_id)
    if (
        not entry
        or not ctx.deferred
        or not ctx.delegation_id
        or strict_local_only_active()
        or is_dry_run()
    ):
        return req
    parent, source = entry
    target = host.reserves.get(source)
    if (
        not target
        or source != req.model_ref
        or source == target
        or ctx.session_id != req.session_id
        or not all(
            getattr(ctx, k) == getattr(parent, k)
            for k in (
                "tenant_id",
                "agent_id",
                "authority",
                "initiator",
                "audience",
                "delegation_id",
            )
        )
    ):
        return req
    try:
        if not await asyncio.to_thread(
            unavailable,
            host.agent.memory_db.db_path,
            ctx.tenant_id,
            source,
            ctx.delegation_id,
        ):
            return req
        for model in (source, target):
            await runtime.authorize(
                ctx,
                "model.use",
                ResourceRef("model", ctx.tenant_id, model),
                audience=ctx.audience,
            )
            await host.agent.model._require_run_model(model)
        await runtime.services.store.append_event(
            req.run_id, "run.reserve_selected", {"model_ref": target}
        )
        return replace(req, model_ref=target)
    except Exception as error:
        LOG.warning("Scheduled reserve unavailable (%s)", type(error).__name__)
        return req


def policy(environment):
    # Explicit model pairs from the operator, never from a task or message.
    result = {}
    for pair in environment.get("OPENAGENT_SCHEDULED_RESERVES", "").split(","):
        source, sep, target = pair.partition("=")
        if sep and all(
            ":" in value and value.strip() == value and all(value.split(":"))
            for value in (source, target)
        ):
            result[source] = target
    return result


def counts(path, marker):
    deadline = time.monotonic() + 1
    with closing(
        sqlite3.connect(
            Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05
        )
    ) as db:
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        return dict(
            db.execute(
                """SELECT CASE
        WHEN status='success' AND NOT EXISTS (SELECT 1 FROM session_runs r WHERE r.session_id=task_runs.session_id AND r.runner_kind='agent') AND CASE WHEN json_valid(output)
          THEN json_type(output,?)='true' ELSE 0 END THEN 'budget'
        WHEN status='failed' AND error LIKE 'No available ChatGPT accounts%' THEN 'unavailable'
        WHEN status='success' THEN 'other_success'
        ELSE 'other' END AS outcome,count(*) FROM task_runs
        WHERE trigger='schedule' AND started_at BETWEEN unixepoch()-86400 AND unixepoch()
        GROUP BY outcome""",
                ("$." + marker + ".skipped",),
            )
        )


async def report(host):
    if not host.skip_marker:
        return
    try:
        stats = await asyncio.to_thread(
            counts, host.agent.memory_db.db_path, host.skip_marker
        )
        return (
            "Scheduled tasks in the last 24h excluding retries. "
            f"Budget skips (no work): {stats.get('budget', 0)}. "
            f"Account unavailable: {stats.get('unavailable', 0)}. "
            f"Other recorded successes: {stats.get('other_success', 0)}. Other states: {stats.get('other', 0)}. "
            "These are scheduler statuses, not confirmed customer outcomes."
        )
    except Exception as error:
        LOG.warning("Scheduled statistics unavailable (%s)", type(error).__name__)
