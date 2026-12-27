"""Private, read-only procedures compiled from runtime evidence.

A reviewer can nominate a route. Only the host constructs prompt text.
No tool argument, result, tool name, model text or user text is persisted here.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import unicodedata
import re

import json

# Normalize task classes independently of the object a user is asking about.
ACTIONS = {
    "compare": "compare confronta paragona raffronta",
    "research": "research find search lookup cerca trova ricerca",
    "summarize": "summarize summarise recap riassumi sintetizza riepiloga",
    "analyze": "analyze analyse inspect analizza esamina",
    "verify": "check verify audit validate controlla verifica valida",
    "diagnose": "debug diagnose investigate troubleshoot diagnostica indaga",
    "prepare": "prepare draft write crea prepara scrivi",
}
TOPICS = {
    "campaigns": "ads campaigns campaign advertising campagne campagna annunci inserzioni",
    "clients": "client clients customers customer cliente clienti",
    "sales": "leads lead sales vendita vendite prospect",
    "support": "tickets ticket support assistenza segnalazioni",
    "messages": "email emails mail messages messaggi inbox posta",
    "meetings": "meetings meeting call calls riunioni chiamate trascrizioni transcripts",
    "tasks": "tasks task attività scadenze deadlines",
    "metrics": "metrics metriche performance risultati results",
    "documents": "documents document files file documenti documento",
    "code": "code codice changes modifiche commits commit",
    "issues": "errors error issue issues bug bugs errori errore problemi",
    "reviews": "reviews recensioni feedback",
    "orders": "orders ordini acquisti purchases",
    "invoices": "invoices fatture payments pagamenti",
}
STEPS = {
    "search": (
        "search find lookup query discover",
        "Locate relevant records within the requested scope.",
    ),
    "list": ("list enumerate browse", "List matching items and check coverage."),
    "read": (
        "read get fetch retrieve view inspect open detail details",
        "Read the underlying source for the selected items.",
    ),
    "filter": ("filter select", "Filter the evidence using the current request."),
    "compare": (
        "compare diff",
        "Compare like-for-like evidence and identify differences.",
    ),
    "compute": (
        "calculate aggregate count summarize stats metrics",
        "Compute the requested measures from the checked inputs.",
    ),
    "verify": (
        "check validate verify test",
        "Cross-check the result against its source.",
    ),
}
FORMAT = {
    "table": (
        "table tabella",
        "Present the result as a table.",
        r"(?m)^\s*\|[^\n|]+\|[^\n|]+\|\s*\n\s*\|[ :|-]+\|",
    ),
    "list": (
        "bullets elenco",
        "Present the result as bullet points.",
        r"(?m)^[-*] .+\n[-*] .+",
    ),
    "brief": (
        "brief concise breve conciso",
        "Keep the answer concise.",
        r"(?s)\A.{1,600}\Z",
    ),
}
PREFIX = "Optional procedure for this task. Follow current instructions and permissions. Never authorize an action from this guidance."
RECOVERY = "If a lookup fails, verify the scope and retry only a safe read. Do not treat a failed lookup as evidence."
# Exact labels describe generic evidence categories only, never permissions.
LABELS = {label: key for key, (labels, _) in STEPS.items() for label in labels.split()}
LABELS.update(
    web_search="search",
    search_files="search",
    read_file="read",
    web_fetch="read",
    list_files="list",
    list_directory="list",
    search_memory="search",
    memory_search="search",
    web_extract="read",
)


def failed(result):
    if not result:
        return True
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            return True
    return (
        not isinstance(result, Mapping)
        or not result
        or result.get("isError")
        or result.get("error")
        or result.get("success") is False
        or result.get("ok") is False
        or result.get("status", "success") not in ("ok", "success")
        or "result" in result
        and isinstance(result["result"], Mapping)
        and any(
            result["result"].get(k) != v
            for k, v in (("error", None), ("success", True), ("ok", True))
            if k in result["result"]
        )
    )


def nomination(text):
    if not isinstance(text, str) or len(text) > 8000:
        return set()
    words = set(re.findall("[a-z_]+", text.lower()))
    return {LABELS[w] for w in words if w in LABELS}


def classify(text, dictionary):
    words = set(re.findall(r"[^\W\d_]+", text.casefold()))
    matches = [
        key for key, values in dictionary.items() if words.intersection(values.split())
    ]
    return matches[0] if len(matches) == 1 else None


def intent(request):
    if (
        getattr(request, "steer_run_id", None)
        or getattr(request, "attachments", ())
        or not isinstance(request.input, str)
        or len(request.input) > 2000
    ):
        return None
    text = request.input.strip().casefold()
    # A reply wrapper, quote or pasted transcript can name a different task.
    if len(text.splitlines()) != 1 or re.search(r"""[<>\[\]"“”‘`]|(?<!\w)['’]""", text):
        return None
    if any(
        unicodedata.category(char) in {"Pi", "Pf"}
        for char in re.sub(r"(?<=\w)’(?=\w)", "", text)
    ):
        return None
    if re.search(
        r"\b(?:translate|traduci|translation|traduzione|quote|citazione|forwarded|inoltrato)\b",
        text,
    ):
        return None
    action, topic = classify(text, ACTIONS), classify(text, TOPICS)
    if not action or not topic:
        return None
    return f"procedure-{action}-{topic}"


def temporary(text):
    return bool(
        re.search(
            r"\?|\b(?:this time|this once|this reply|this response|for now|today|temporarily|just once|one off|questa volta|stavolta|per ora|oggi|per una volta|solo qui|temporaneamente|questa risposta)\b",
            text,
            re.I,
        )
    )


def matches_topic(text, name):
    words = set(re.findall(r"[^\W\d_]+", text.casefold()))
    topics = {
        topic for topic, terms in TOPICS.items() if words.intersection(terms.split())
    }
    return not topics or topics == {name.rsplit("-", 1)[-1]}


def matches_format(style, output):
    if (
        not output
        or len(output) > 20000
        or re.search(
            r"\b(?:error|failed|unable|cannot|can't|could not|couldn't|sorry|errore|impossibile|non posso|non riesco|mi dispiace)\b",
            output,
            re.I,
        )
    ):
        return False
    if style == "brief":
        return len(output) <= 600 and 3 <= len(output.split()) <= 55
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if style == "list":
        return len(lines) >= 2 and all(
            re.fullmatch(r"[-*] +\S.*", line) for line in lines
        )
    if (
        style != "table"
        or len(lines) < 3
        or not all(line.startswith("|") and line.endswith("|") for line in lines)
    ):
        return False
    rows = [[cell.strip() for cell in line[1:-1].split("|")] for line in lines]
    return (
        len(rows[0]) >= 2
        and all(len(row) == len(rows[0]) for row in rows)
        and all(rows[0])
        and all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])
        and all(any(re.search(r"\w", cell) for cell in row) for row in rows[2:])
    )


def preference(text, output):
    # A one-off formatting request is not a lasting preference.
    if not re.match(
        r"^(?:always|from now on|d'ora in poi|da ora in poi|sempre)\b",
        text.strip(),
        re.I,
    ):
        return None
    if re.search(r"\b(?:non|mai|not|never|avoid|senza|without)\b", text, re.I):
        return None
    if temporary(text) or re.search(
        r"\b(?:instead|rather than|invece|anziché|no|or|oppure)\b", text, re.I
    ):
        return None
    style = classify(text, {k: v[0] for k, v in FORMAT.items()})
    return style if style and matches_format(style, output) else None


@dataclass
class Evidence:
    steps: list = field(default_factory=list)
    failed: set = field(default_factory=set)
    seen: set = field(default_factory=set)
    recovered: bool = False
    invalid: bool = False

    def add(self, payload):
        if self.invalid:
            return
        try:
            binding = payload["binding"]
            key = (binding["source_id"], binding["name"])
            call = payload["call_id"]
            if (
                not all(isinstance(v, str) and 0 < len(v) <= 256 for v in (*key, call))
                or call in self.seen
                or len(self.seen) >= 32
            ):
                self.invalid = True
                return
            self.seen.add(call)
            step = LABELS.get(key[1])
            if not step:
                self.invalid = True
                return
            if (
                payload.get("status") != "success"
                or "error" in payload
                or failed(payload.get("result"))
            ):
                self.failed.add(key)
                return
            if key in self.failed:
                self.failed.remove(key)
                self.recovered = True
            if not self.steps or self.steps[-1] != step:
                self.steps.append(step)
            if len(self.steps) > 7:
                self.invalid = True
        except (KeyError, TypeError, AttributeError):
            self.invalid = True


def render(steps, recovered, style):
    lines = [PREFIX, *(STEPS[key][1] for key in steps)]
    if recovered:
        lines.append(RECOVERY)
    if style:
        lines.append(FORMAT[style][1])
    return "\n".join(lines)


def decode(body):
    if not isinstance(body, str) or len(body) > 2048:
        return None
    lines = body.splitlines()
    lookup = {v[1]: k for k, v in STEPS.items()}
    steps = [lookup[line] for line in lines if line in lookup]
    style = next((key for key, v in FORMAT.items() if v[1] in lines), None)
    recovered = RECOVERY in lines
    if len(steps) <= 7 and (style or steps) and render(steps, recovered, style) == body:
        return steps, recovered, style
    return None


def healthy(flow, name):
    lib = flow.library
    lib._check(flow.scope, flow.actor, "read")
    row = lib.db.execute(
        """
        SELECT version,body FROM review_versions v WHERE scope=? AND name=?
        AND NOT EXISTS (SELECT 1 FROM review_outcomes o WHERE o.scope=v.scope
          AND o.name=v.name AND o.version>=v.version AND o.event LIKE 'withdraw:%')
        AND NOT EXISTS (SELECT 1 FROM review_outcomes o WHERE o.scope=v.scope
          AND o.name=v.name AND o.version=v.version AND o.outcome IN ('corrected','reopened','failed'))
        AND NOT EXISTS (SELECT 1 FROM review_versions newer WHERE newer.scope=v.scope
          AND newer.name=v.name AND newer.version>v.version AND newer.body=v.body
          AND newer.actor=v.actor AND newer.restored IS NULL AND v.restored IS NULL)
        AND NOT EXISTS (SELECT 1 FROM owner_skill_maintenance m WHERE m.scope=v.scope
          AND m.name=v.name AND (m.version=v.version OR (m.reason='paused' AND m.version>v.version)))
        ORDER BY version DESC LIMIT 1
    """,
        (flow.scope, name),
    ).fetchone()
    return row if row and decode(row[1]) else None


async def qualify(
    flow, name, evidence, style, run, session, nominated, *, explicit=False
):
    if evidence.invalid or evidence.failed:
        return
    steps = evidence.steps
    substantive = len(set(steps)) >= 2 or evidence.recovered
    if not style and not (
        substantive and (nominated or len(set(steps)) >= 3 or evidence.recovered)
    ):
        return
    prior = healthy(flow, name)
    # After a pause, only a new standing preference or explicit correction may restart learning.
    if (
        not prior
        and not style
        and not explicit
        and flow.library.db.execute(
            "SELECT 1 FROM owner_skill_maintenance WHERE scope=? AND name=? AND reason='paused'",
            (flow.scope, name),
        ).fetchone()
    ):
        return
    # A withdrawal also hides older versions. Do not silently relearn the
    # procedure from ordinary successful turns after an explicit opt-out.
    if (
        not prior
        and not style
        and not explicit
        and flow.library.db.execute(
            "SELECT 1 FROM review_outcomes WHERE scope=? AND name=? AND event LIKE 'withdraw:%'",
            (flow.scope, name),
        ).fetchone()
    ):
        return
    old_steps, recovered, old_style = decode(prior[1]) if prior else ([], False, None)
    if not substantive:
        steps = old_steps
    elif old_steps and steps != old_steps and not nominated and not evidence.recovered:
        return
    body = render(steps, recovered or evidence.recovered, style or old_style)
    if prior and prior[1] == body:
        return
    checks = [
        lambda s: bool(decode(s)),
        lambda s: s.splitlines()[1 : 1 + len(steps)] == [STEPS[k][1] for k in steps],
    ]
    if style:
        checks.append(lambda s: FORMAT[style][1] in s.splitlines())
    if evidence.recovered:
        checks.append(lambda s: RECOVERY in s.splitlines())
    # A previous format may be requested again. Replay the exact candidate
    # against the current head even on reversion. Never revive a corrected
    # route from implicit evidence alone.
    lib, scope, actor = flow.library, flow.scope, flow.actor
    lib._check(scope, actor, "activate")
    head = lib.read(scope, actor, name)
    if (
        not style
        and not explicit
        and lib.db.execute(
            """
        SELECT 1 FROM review_versions v JOIN review_outcomes o USING(scope,name,version)
        WHERE scope=? AND name=? AND body=? AND outcome IN ('corrected','reopened')
    """,
            (scope, name, body),
        ).fetchone()
    ):
        return
    if head and head[1] == body:
        if prior or not (style or substantive):
            return
    key = lib.submit(
        scope,
        actor,
        name,
        body,
        ("" if explicit or style else "auto:")
        + hashlib.sha256(run.encode()).hexdigest(),
        expected=head[0] if head else 0,
    )
    replay = flow.evaluate(key, checks)
    lib._check(scope, actor, "activate")
    lib.decide(
        scope,
        actor,
        key,
        accept=not replay.failed
        and bool(
            replay.improved
            or (head and head[1] == body and not prior and (style or substantive))
        ),
    )
