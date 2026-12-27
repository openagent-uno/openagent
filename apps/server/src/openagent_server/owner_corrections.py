"""Recognize complete private follow-ups. Never treat quoted content as instructions."""

from dataclasses import dataclass
import re
from openagent_server.semantic_corrections import interpret
from openagent_server.procedure_learning import FORMAT, matches_format


@dataclass(frozen=True)
class Correction:
    style: str | None = None
    steps: tuple[str, ...] = ()
    withdraw: bool = False
    semantic: bool = False
    excluded: str | None = None

    def confirmed(self, output, evidence):
        if self.withdraw:
            return not evidence.seen
        if self.steps:
            return (
                tuple(evidence.steps) == self.steps
                and not evidence.recovered
                and not re.search(
                    r"\b(?:error|failed|unable|cannot|sorry|errore|impossibile|non posso|non riesco|mi dispiace)\b",
                    output,
                    re.I,
                )
            )
        if self.excluded in ("table", "list") and re.search(
            FORMAT[self.excluded][2], output
        ):
            return False
        return matches_format(self.style, output)


STYLES = {
    "table": r"(?:in |as )?(?:una |a )?(?:tabella|table|formato tabellare)",
    "list": r"(?:in |as |a |per )?(?:un |una |a )?(?:elenco(?: puntato)?|punti|lista|bullets|bullet points|bullet list)",
    "brief": r"(?:più breve|piu breve|più conciso|breve|conciso|shorter|brief|concise|keep it short|just the answer|solo la risposta)",
}
STEPS = {
    "search": "search cerca",
    "list": "list elenca",
    "read": "read leggi",
    "filter": "filter filtra",
    "compare": "compare confronta",
    "compute": "calculate calcola",
    "verify": "verify check verifica controlla",
}
VERBS = {v: k for k, verbs in STEPS.items() for v in verbs.split()}
PREFIX = r"(?:no[,:]|invece|correzione|correction|actually|next time|la prossima volta|d'ora in poi|da ora in poi|from now on|sempre|always|preferisco|i prefer)"


def parse(request):
    rule = exact(request)
    if rule or request.attachments or request.steer_run_id:
        return rule
    meaning = interpret(request.input)
    if meaning:
        return Correction(
            style=meaning.style,
            steps=meaning.steps,
            semantic=True,
            excluded=meaning.excluded,
        )
    return None


def exact(request):
    if request.attachments or request.steer_run_id or len(request.input) > 180:
        return None
    text = request.input.strip().casefold().replace("’", "'")
    if not text or not re.fullmatch(r"[a-zàèéìòù ',:]+[.!]?", text):
        return None
    text = " ".join(text.rstrip(".!").split())
    if text in (
        "non usare più questa procedura",
        "non usare più questa skill",
        "smetti di usare questa procedura",
        "stop using this procedure",
        "stop using this skill",
        "don't use this procedure again",
    ):
        return Correction(withdraw=True)
    if text in (
        "troppo lungo",
        "troppo prolisso",
        "sei troppo prolisso",
        "too long",
        "too verbose",
        "that's too verbose",
        "this is too verbose",
    ):
        return Correction(style="brief")
    m = re.fullmatch(rf"{PREFIX}[,:]? (?:{PREFIX}[,:]? )?(.+)", text)
    if not m:
        return None
    body = m[1]
    if text.startswith(("no,", "no:")) and re.match(
        r"(?:table|bullets|bullet points|bullet list|tabella|elenco|lista)\b", body
    ):
        return None
    for key, form in STYLES.items():
        if re.fullmatch(
            rf"(?:(?:usa|use|fallo|falla|fai|fammi|voglio|rispondi|be|sii|make it|give me|mettilo|mettila|scrivi) )?(?:(?:sempre|always) )?{form}(?: per favore| please)?",
            body,
        ):
            return Correction(style=key)
    steps = re.fullmatch(
        r"(?:prima|first) ([a-z]+),? (?:poi|then) ([a-z]+)(?:,? (?:poi|then|infine|finally) ([a-z]+))?",
        body,
    )
    if steps:
        keys = tuple(VERBS.get(word) for word in steps.groups() if word)
        if None not in keys and len(set(keys)) == len(keys):
            return Correction(steps=keys)
    return None
