"""Private patterns for authenticated, single-member native conversations."""

import hashlib
import json
import logging
import time
from openagent_core.contracts import ResourceRef
from openagent_core.tool_scope import current_tool_allowlist
from openagent_server import procedure_learning as proc, task_learning

LOG = logging.getLogger(__name__)


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS member_patterns(
    scope TEXT NOT NULL,member TEXT NOT NULL,intent TEXT NOT NULL,ref TEXT NOT NULL,
    steps TEXT NOT NULL,style TEXT,created REAL NOT NULL,PRIMARY KEY(scope,ref))""")
    db.execute("""CREATE INDEX IF NOT EXISTS member_pattern_lookup ON member_patterns(
    scope,member,intent,created DESC)""")


def digest(*values):
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


async def member(host, ctx):
    p = ctx.author
    if (
        p.authority != "openagent"
        or p.kind != "user"
        or not p.subject_id
        or p.subject_id in (host.owner, "system")
        or p.tenant_id != host.tenant
        or ctx.agent_id != host.agent.name
        or ctx.authority != p
        or ctx.initiator != p
        or ctx.audience != (p,)
        or ctx.parent_run_id
        or ctx.deferred
        or ctx.delegation_id
        or ctx.capabilities
        or (ctx.ingress_id or "").startswith("channel:")
        or p.subject_id.startswith("__bridge_")
        or getattr(ctx, "catalog_partition", None)
        or current_tool_allowlist() is not None
        or not task_learning.enabled(host)
    ):
        return
    if (
        await host.directory.owner_handle() == host.owner
        and await host.directory.principal_active(p)
        and await host.authorizer.authorize(
            ctx,
            "run.execute",
            ResourceRef("session", host.tenant, ctx.session_id),
            audience=ctx.audience,
        )
    ):
        return digest(host.workflow.scope, p.subject_id)


async def prepare(host, req, ctx):
    if (
        not host.learn_procedures
        or ctx.author.subject_id == host.owner
        or ctx.deferred
        or req.session_id != ctx.session_id
    ):
        return
    try:
        intent = proc.intent(req)
        if not intent or proc.temporary(req.input):
            return
        who = await member(host, ctx)
        if not who:
            return
        f = host.workflow
        f.library._check(f.scope, f.actor, "read")
        now = time.time()
        rows = f.library.db.execute(
            """SELECT steps,style FROM member_patterns
        WHERE scope=? AND member=? AND intent=? AND created BETWEEN ? AND ?
        ORDER BY created DESC,ref DESC LIMIT 2""",
            (f.scope, who, intent, now - 30 * 86400, now),
        ).fetchall()
        route = (
            rows[0][0].split() if len(rows) == 2 and rows[0][0] == rows[1][0] else []
        )
        style = rows[0][1] if rows else None
        if not set(route) <= proc.STEPS.keys() or style not in (None, *proc.FORMAT):
            return
        if len(host.member_pending) >= 128:
            host.member_pending.pop(next(iter(host.member_pending)))
        host.member_pending[req.run_id] = (
            ctx,
            who,
            intent,
            req.fingerprint(ctx),
            time.monotonic(),
        )
        if route or style:
            return proc.render(route, False, style)
    except Exception as error:
        LOG.warning("Member guidance unavailable (%s)", type(error).__name__)


async def observe(host, req, ctx, record, evidence):
    entry = host.member_pending.pop(req.run_id, None)
    if (
        not entry
        or record.status != "success"
        or record.cancel_requested
        or getattr(record, "parent_run_id", None)
        or not evidence
    ):
        return
    try:
        prior, who, intent, fp, at = entry
        if (
            ctx != prior
            or req.fingerprint(ctx) != fp
            or record.request_digest != fp
            or time.monotonic() - at > 1800
            or evidence.invalid
            or evidence.failed
            or evidence.recovered
            or not record.output
            or not record.output.strip()
            or not set(evidence.steps) <= proc.STEPS.keys()
            or await member(host, ctx) != who
        ):
            return
        style = proc.preference(req.input, record.output)
        steps = " ".join(evidence.steps) if len(set(evidence.steps)) >= 2 else ""
        if not style and not steps:
            return
        f = host.workflow
        with f.library._write(f.scope, f.actor, "activate"):
            db = f.library.db
            if not style:
                row = db.execute(
                    """SELECT style FROM member_patterns WHERE scope=? AND member=? AND intent=?
                    AND created>=? ORDER BY created DESC LIMIT 1""",
                    (f.scope, who, intent, time.time() - 30 * 86400),
                ).fetchone()
                style = row[0] if row else None
            db.execute(
                "INSERT OR IGNORE INTO member_patterns VALUES(?,?,?,?,?,?,?)",
                (f.scope, who, intent, digest(req.run_id), steps, style, time.time()),
            )
    except Exception as error:
        LOG.warning("Member observation unavailable (%s)", type(error).__name__)
