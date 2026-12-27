"""Per-use structural measures, separate from Core's retirement decisions."""

import time
import re
from openagent_server.procedure_learning import decode, matches_format
from openagent_server import skill_care, skill_fusion, skill_prose
from openagent_core.prompts import PromptBlock


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS owner_skill_results(
        scope TEXT NOT NULL, ref TEXT NOT NULL, outcome TEXT NOT NULL,
        corrected INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,ref),
        FOREIGN KEY(scope,ref) REFERENCES review_uses(scope,ref))""")

    skill_care.install(db)
    skill_prose.install(db)


def measure(flow, record, evidence, report_ok=None, *, eligible=False):
    use = flow._usage(record.run_id)
    if not use:
        return
    lib = flow.library
    name, version = use
    status = "unscored"
    prose_sample = False
    if record.status == "failed":
        status = "error"
    elif record.status == "success" and not getattr(record, "cancel_requested", False):
        if name == "report" and report_ok is not None:
            status = "matched" if report_ok else "missed"
        elif (
            evidence
            and not evidence.invalid
            and isinstance(record.output, str)
            and record.output.strip()
        ):
            parsed = decode(lib.read(flow.scope, flow.actor, name, version)[1])
            if parsed and evidence.failed:
                status = "error"
            elif parsed and not re.search(
                r"\b(?:error|failed|unable|cannot|can't|could not|couldn't|sorry|errore|impossibile|non posso|non riesco|mi dispiace)\b",
                record.output,
                re.I,
            ):
                steps, _, style = parsed
                if lib.db.execute(
                    """SELECT 1 FROM owner_skill_readings h JOIN review_uses u USING(scope,ref)
                       JOIN review_versions v USING(scope,name,version)
                       JOIN owner_skill_editions e USING(scope,name,version,edition)
                       WHERE h.scope=? AND h.ref=? AND (e.body!=v.body OR EXISTS (
                        SELECT 1 FROM owner_skill_files a WHERE a.scope=e.scope AND a.name=e.name
                        AND a.version=e.version AND a.edition=e.edition))""",
                    (flow.scope, record.run_id),
                ).fetchone():
                    prose_sample = True
                    style = None
                elif not steps or evidence.seen:
                    ok = (not steps or steps == evidence.steps) and (
                        not style or matches_format(style, record.output)
                    )
                    status = "matched" if ok else "missed"
    with lib._write(flow.scope, flow.actor, "feedback"):
        inserted = lib.db.execute(
            "INSERT INTO owner_skill_results(scope,ref,outcome) VALUES(?,?,?) ON CONFLICT DO NOTHING",
            (flow.scope, record.run_id, status),
        )
        if (
            inserted.rowcount
            and eligible
            and name in skill_care.NAMES
            and (prose_sample or status in ("matched", "missed"))
        ):
            lib.db.execute(
                "INSERT INTO owner_skill_samples VALUES(?,?)",
                (flow.scope, record.run_id),
            )
            skill_fusion.observe(
                lib.db, flow.scope, record.run_id, evidence, style, record.output
            )


def corrected(flow, ref):
    if ref:
        with flow.library._write(flow.scope, flow.actor, "feedback"):
            flow.library.db.execute(
                "UPDATE owner_skill_results SET corrected=1 WHERE scope=? AND ref=?",
                (flow.scope, ref),
            )


def summary(flow, now=None):
    lib = flow.library
    lib._check(flow.scope, flow.actor, "read")
    now = time.time() if now is None else now
    rows = lib.db.execute(
        """SELECT u.name,u.version,
       CASE WHEN u.created>=? THEN '7d' WHEN u.created>=? THEN 'prior7d' ELSE 'older' END AS period,
       count(*),sum(r.outcome='matched'),sum(r.outcome='missed'),sum(r.outcome='error'),
       sum(r.outcome='unscored'),sum(r.corrected)
       FROM owner_skill_results r JOIN review_uses u USING(scope,ref)
       WHERE r.scope=? GROUP BY u.name,u.version,period ORDER BY max(u.created) DESC LIMIT 51""",
        (now - 604800, now - 1209600, flow.scope),
    ).fetchall()
    return rows


def block(flow):
    rows = summary(flow)
    lines = [
        "Owner requested skill effectiveness. Report these aggregate measurements only. "
        "7d = last week (rolling), prior7d = preceding week. Match measures format and observed steps, not factual accuracy or causal improvement. Adherence = matched / (matched + missed). Errors and unscored uses are excluded. Corrections can overlap matches. Do not infer success from missing observations.",
        "skill version period uses matched missed errors unscored corrected adherence",
    ]
    for name, version, period, total, yes, no, errors, unknown, edits in rows[:50]:
        rate = f"{100 * yes / (yes + no):.1f}%" if yes + no else "n/a"
        lines.append(
            f"{name} v{version} {period} {total} {yes} {no} {errors} {unknown} {edits} {rate}"
        )
    if not rows:
        lines.append("No measured uses yet.")
    if len(rows) > 50:
        lines.append("More groups omitted. Showing 50 most recent.")
    actions = skill_prose.history(flow) + skill_care.history(flow)
    if actions:
        lines.extend(
            [
                "Recent automatic maintenance history (versions retained, later versions may supersede pauses). A new standing preference can relearn a paused procedure.",
                *actions,
            ]
        )
    return (PromptBlock("host.skill_impact", "1", "\n".join(lines), "host"),)
