"""Owner-local, lossless class templates and evidence-backed route rewrites."""

import asyncio
import json
import logging
import time
from collections import Counter

from openagent_core.core.config import skills_settings

from openagent_server import procedure_learning as proc
from openagent_server import skill_reviewer

# Consolidation criterion adapted from Nous Research's Hermes Agent,
# agent/curator.py @ 95e707d1a2d73f8624480957e192a7bdb4cb6e5b.
# MIT License
#
# Copyright (c) 2025 Nous Research
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
PROMPT = """Review two abstract read-only procedures. Judge overlap on CONTENT.
The right bar is: 'would a human maintainer write this as N separate skills, or as one skill with N labeled subsections?'
Reply exactly merge only if both serve the same purpose and the common steps form a coherent reusable procedure.
The two task-specific variants retain their own extra steps, ordering, recovery and presentation. If ambiguous or incompatible, reply skip."""


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS owner_skill_routes(
        scope TEXT NOT NULL, ref TEXT NOT NULL, route TEXT NOT NULL,
        PRIMARY KEY(scope,ref), FOREIGN KEY(scope,ref) REFERENCES owner_skill_samples(scope,ref))""")
    db.execute("""CREATE TABLE IF NOT EXISTS owner_skill_pairs(
        scope TEXT NOT NULL, a TEXT NOT NULL, av INTEGER NOT NULL,
        b TEXT NOT NULL, bv INTEGER NOT NULL, recipe TEXT, created REAL NOT NULL,
        PRIMARY KEY(scope,a,av,b,bv),
        FOREIGN KEY(scope,a,av) REFERENCES review_versions(scope,name,version),
        FOREIGN KEY(scope,b,bv) REFERENCES review_versions(scope,name,version))""")


def observe(db, scope, ref, evidence, style, output):
    if (
        evidence
        and not evidence.recovered
        and valid(evidence.steps)
        and (not style or proc.matches_format(style, output))
    ):
        db.execute(
            "INSERT INTO owner_skill_routes VALUES(?,?,?)",
            (scope, ref, ",".join(evidence.steps)),
        )


def valid(steps):
    return (
        2 <= len(steps) <= 7
        and all(s in proc.STEPS for s in steps)
        and len(steps) == len(set(steps))
    )


def rewrite(flow, name, version, body, rows):
    """Only add a repeatedly observed checking step. Never remove an instruction."""
    old, recovery, style = proc.decode(body)
    if not valid(old):
        return
    counts = Counter(
        route for _, outcome, route in rows if outcome == "missed" and route
    )
    if not counts:
        return
    route, votes = counts.most_common(1)[0]
    steps = route.split(",")
    if votes < 8 or not valid(steps) or len(steps) != len(old) + 1:
        return
    if not any(
        s in ("read", "verify", "filter") and steps[:i] + steps[i + 1 :] == old
        for i, s in enumerate(steps)
    ):
        return
    lib, scope, actor = flow.library, flow.scope, flow.actor
    candidate = proc.render(steps, recovery, style)
    if (
        lib.read(scope, actor, name) != (version, body)
        or proc.healthy(flow, name)
        or lib.db.execute(
            """SELECT 1 FROM review_versions
            WHERE scope=? AND name=? AND body=?""",
            (scope, name, candidate),
        ).fetchone()
    ):
        return
    # Only new host-tagged automatic learning is eligible. Old versions lack
    # provenance and could represent an explicit owner correction.
    if not lib.db.execute(
        """SELECT 1 FROM review_versions v JOIN review_drafts d
        ON d.scope=v.scope AND d.id=v.proposal WHERE v.scope=? AND v.name=? AND v.version=?
        AND d.source GLOB 'auto:*'""",
        (scope, name, version),
    ).fetchone():
        return
    lib._check(scope, actor, "activate")
    key = lib.submit(
        scope, actor, name, candidate, "rewrite:" + str(version), expected=version
    )
    try:
        replay = flow.evaluate(
            key,
            [
                lambda x: proc.decode(x) is not None,
                lambda x: proc.decode(x)[1:] == (recovery, style),
                lambda x: proc.decode(x)[0] == steps,
            ],
        )
    except Exception:
        lib.decide(scope, actor, key, accept=False)
        raise
    lib.decide(scope, actor, key, accept=bool(replay.improved and not replay.failed))


def recipe(left, right):
    """Factor ordered operations into a common spine and two insertion lists."""
    a, b = proc.decode(left), proc.decode(right)
    if not a or not b or not valid(a[0]) or not valid(b[0]):
        return
    common = [s for s in a[0] if s in b[0]]
    if (
        len(common) < 2
        or common != [s for s in b[0] if s in a[0]]
        or len(common) * 3 < 2 * max(len(a[0]), len(b[0]))
    ):
        return

    def branch(parsed):
        steps, recovery, style = parsed
        return [
            [(i, s) for i, s in enumerate(steps) if s not in common],
            recovery,
            style,
        ]

    return json.dumps([common, branch(a), branch(b)], separators=(",", ":"))


def member(flow, name):
    lib = flow.library
    head = lib.read(flow.scope, flow.actor, name)
    if (
        not head
        or proc.healthy(flow, name) != head
        or lib.db.execute(
            "SELECT 1 FROM owner_skill_editions WHERE scope=? AND name=? AND version=?",
            (flow.scope, name, head[0]),
        ).fetchone()
    ):
        return
    if lib.db.execute(
        """SELECT 1 FROM review_versions WHERE scope=? AND name=?
        AND version=? AND actor=? AND restored IS NULL""",
        (flow.scope, name, head[0], flow.actor),
    ).fetchone():
        return head


def resolve(flow, name, row):
    """A missing, stale or invalid pair cannot change either original prompt."""
    db = flow.library.db
    for a, av, b, bv, data in db.execute(
        """SELECT a,av,b,bv,recipe FROM owner_skill_pairs
        WHERE scope=? AND recipe IS NOT NULL AND ((a=? AND av=?) OR (b=? AND bv=?))
        ORDER BY created DESC LIMIT 8""",
        (flow.scope, name, row[0], name, row[0]),
    ):
        left, right = member(flow, a), member(flow, b)
        if (
            not left
            or not right
            or (left[0], right[0]) != (av, bv)
            or recipe(left[1], right[1]) != data
        ):
            continue
        steps, first, second = json.loads(data)
        inserts, recover, style = first if name == a else second
        for i, s in inserts:
            steps.insert(i, s)
        body = proc.render(steps, recover, style)
        if body == row[1]:
            return body
    return row[1]


def proposal(flow, name):
    scope, db = flow.scope, flow.library.db
    left = member(flow, name)
    if not left:
        return

    now = time.time()

    def qualified(n, v):
        return db.execute(
            """SELECT 1 FROM review_uses u JOIN owner_skill_samples s USING(scope,ref)
            JOIN owner_skill_results r USING(scope,ref)
            WHERE u.scope=? AND u.name=? AND u.version=? AND r.outcome='matched'
              AND r.corrected=0 AND u.created BETWEEN ? AND ? LIMIT 1 OFFSET 2""",
            (scope, n, v, now - 30 * 86400, now),
        ).fetchone()

    if not qualified(name, left[0]):
        return
    prefix = name.rsplit("-", 1)[0]
    for topic in sorted(proc.TOPICS):
        peer = prefix + "-" + topic
        if peer == name:
            continue
        right = member(flow, peer)
        if not right:
            continue
        (a, (av, x)), (b, (bv, y)) = sorted([(name, left), (peer, right)])
        key = (scope, a, av, b, bv)
        data = recipe(x, y)
        if (
            data
            and qualified(peer, right[0])
            and not db.execute(
                "SELECT 1 FROM owner_skill_pairs WHERE scope=? AND a=? AND av=? AND b=? AND bv=?",
                key,
            ).fetchone()
        ):
            return key, data


async def consolidate(host, turn, plan, model, pin):
    flow = host.workflow
    key, data = plan
    _, a, _av, b, _bv = key
    ctx = turn.context

    async def current():
        if host.closed or not await host.allowed(ctx):
            return False
        config = skills_settings(host.agent.config)
        return (
            not host.closed
            and config.enabled
            and config.review_enabled
            and config.review_mode == "propose"
            and host.recent.get(ctx.session_id) is turn
            and host.unchanged(turn)
            and proposal(flow, turn.name) == plan
        )

    try:
        async with asyncio.timeout(25):
            if not await current():
                return
            common, first, second = json.loads(data)
            payload = {"shared": common, a: first, b: second}
            decision = await skill_reviewer.classify(
                host.agent,
                ctx,
                host.authorizer,
                model,
                pin,
                payload,
                {"merge": True, "skip": False},
                current,
                instructions=PROMPT,
            )
            if decision is None or not await current():
                return
            with flow.library._write(flow.scope, flow.actor, "activate"):
                if proposal(flow, turn.name) == plan:
                    flow.library.db.execute(
                        "INSERT INTO owner_skill_pairs VALUES(?,?,?,?,?,?,?)",
                        (*key, data if decision else None, time.time()),
                    )
    except Exception as error:  # noqa: BLE001 - async adapter errors must not affect the owner turn
        logging.getLogger(__name__).warning(
            "Procedure consolidation unavailable (%s)", type(error).__name__
        )


def launch(host, turn, request):
    if (
        host.reviews
        or host.closed
        or not turn.complete
        or turn.correction
        or turn.needs_review
        or not turn.healthy_version
        or host.recent.get(request.session_id) is not turn
        or (getattr(turn.context, "ingress_id", None) or "").startswith("channel:")
        or not getattr(host.agent, "model", None)
        or not host.unchanged(turn)
    ):
        return
    plan = proposal(host.workflow, turn.name)
    if plan:
        pin = request.model_ref
        model = skill_reviewer.resolved_model(host.agent.model, request.session_id, pin)
        if model:
            task = asyncio.create_task(consolidate(host, turn, plan, model, pin))
            host.reviews.add(task)
            task.add_done_callback(host.reviews.discard)


def history(flow):
    flow.library._check(flow.scope, flow.actor, "read")
    db = flow.library.db
    rows = db.execute(
        """SELECT name,version,created FROM review_versions v
        WHERE v.scope=? AND EXISTS (SELECT 1 FROM review_drafts d WHERE d.scope=v.scope
        AND d.id=v.proposal AND d.source LIKE 'rewrite:%') ORDER BY created DESC LIMIT 10""",
        (flow.scope,),
    )
    events = [(t, f"{n} v{v} rewritten from v{v - 1}") for n, v, t in rows]
    for a, av, b, bv, t in db.execute(
        """SELECT a,av,b,bv,created FROM owner_skill_pairs
        WHERE scope=? AND recipe IS NOT NULL ORDER BY created DESC LIMIT 10""",
        (flow.scope,),
    ):
        events.append(
            (
                t,
                f"{a} v{av} and {b} v{bv} merged into a shared procedure with task-specific variants",
            )
        )
    return [s for _, s in sorted(events, reverse=True)[:10]]
