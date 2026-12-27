"""Reversible maintenance of private learned procedures, with no background jobs."""

import logging
import time
from openagent_server import skill_fusion

from openagent_server.procedure_learning import ACTIONS, TOPICS, healthy

NAMES = frozenset(f"procedure-{a}-{t}" for a in ACTIONS for t in TOPICS)
DAY = 86400


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS owner_skill_samples(
        scope TEXT NOT NULL, ref TEXT NOT NULL, PRIMARY KEY(scope,ref),
        FOREIGN KEY(scope,ref) REFERENCES owner_skill_results(scope,ref))""")
    db.execute("""CREATE TABLE IF NOT EXISTS owner_skill_maintenance(
        scope TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
        reason TEXT NOT NULL CHECK(reason IN ('duplicate','paused')),
        successor INTEGER, misses INTEGER, created REAL NOT NULL,
        PRIMARY KEY(scope,name,version),
        FOREIGN KEY(scope,name,version) REFERENCES review_versions(scope,name,version))""")

    skill_fusion.install(db)


def maintain(flow, name, now=None):
    """Run on a private owner request before choosing the version for that turn."""
    if name not in NAMES:
        return
    lib, scope, actor = flow.library, flow.scope, flow.actor
    now = time.time() if now is None else now
    if not lib.read(scope, actor, name):
        return
    with lib._write(scope, actor, "activate"):
        current = healthy(flow, name)
        if not current:
            return
        version, body = current
        if lib.db.execute(
            "SELECT 1 FROM owner_skill_editions WHERE scope=? AND name=? AND version=?",
            (scope, name, version),
        ).fetchone():
            return
        if not lib.db.execute(
            """SELECT 1 FROM review_versions
           WHERE scope=? AND name=? AND version=? AND restored IS NULL AND actor=?""",
            (scope, name, version, actor),
        ).fetchone():
            return
        # Identical older bodies cannot be used to circumvent a later retirement.
        lib.db.execute(
            """INSERT INTO owner_skill_maintenance
            SELECT scope,name,version,'duplicate',?,NULL,? FROM review_versions
            WHERE scope=? AND name=? AND version<? AND body=?
            AND restored IS NULL AND actor=?
            ON CONFLICT(scope,name,version) DO NOTHING""",
            (version, now, scope, name, version, body, actor),
        )
        rows = lib.db.execute(
            """SELECT u.created,r.outcome,t.route FROM review_uses u
          JOIN owner_skill_results r USING(scope,ref)
          JOIN owner_skill_samples s USING(scope,ref) LEFT JOIN owner_skill_routes t USING(scope,ref)
          WHERE u.scope=? AND u.name=? AND u.version=? AND u.created BETWEEN ? AND ?
          AND r.outcome IN ('matched','missed') AND r.corrected=0
          ORDER BY u.created DESC,u.ref DESC LIMIT 10""",
            (scope, name, version, now - 30 * DAY, now),
        ).fetchall()
        misses = sum(row[1] == "missed" for row in rows)
        if len(rows) == 10 and misses >= 8 and rows[0][0] - rows[-1][0] >= DAY:
            lib.db.execute(
                """INSERT INTO owner_skill_maintenance
                VALUES(?,?,?,'paused',NULL,?,?)""",
                (scope, name, version, misses, now),
            )
        else:
            return
    # The pause is durable even if proposal replay or activation fails.
    try:
        skill_fusion.rewrite(flow, name, version, body, rows)
    except Exception as error:  # noqa: BLE001 - the owner request must survive failed replay
        logging.getLogger(__name__).warning(
            "Procedure rewrite unavailable (%s)", type(error).__name__
        )


def history(flow):
    lib = flow.library
    lib._check(flow.scope, flow.actor, "read")
    rows = lib.db.execute(
        """SELECT name,version,reason,successor,misses
      FROM owner_skill_maintenance WHERE scope=? ORDER BY created DESC,version DESC LIMIT 20""",
        (flow.scope,),
    ).fetchall()
    return skill_fusion.history(flow) + [
        f"{name} v{v} "
        + (
            f"paused ({missed}/10 missed)"
            if reason == "paused"
            else f"duplicate of v{new}"
        )
        for name, v, reason, new, missed in rows
        if name in NAMES
    ]
