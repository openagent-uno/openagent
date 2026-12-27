"""Local bilingual semantic frames for private corrections.

Map phrases to concepts first. Resolve polarity and temporal roles separately.
Every word must be accounted for. A result is data, never a prompt or code.
"""

from dataclasses import dataclass
import re

# The same operation may be requested as a verb, a nominalization, or the
# completed prerequisite of another operation.
LEXICON = {
    "standing": "da ora in poi|d'ora in avanti|d'ora in poi|in futuro|per le prossime volte|la prossima volta|tutte le volte|ogni volta|sempre|in generale|from now on|going forward|next time|in future|in the future|always|for future replies|as a rule",
    "prefer": "preferisco che tu|preferirei che tu|preferisco|preferirei|per me è meglio|mi è più utile|trovo più utile|mi trovo meglio con|mi sarebbe più utile|i prefer you to|i prefer|i would prefer|i'd prefer|i'd rather have|i'd rather see|i find it easier to read|it would be better to|what works best for me is",
    "wish": "vorrei|mi piacerebbe|i want|i'd like",
    "request": "vada|andassi|mostrassi|mostrassi sempre|mettessi|mostri|mostrami|presenta|presentami|metti|mettili|organizza|organizzali|disponi|disponili|riporta|usa|usare|dammi|scrivi|voglio|rispondi|vai|arriva|limitati|show me|show|present|display|organize|organise|put|use|give me|write|keep it|keep|go|stick to|stick|get|be|sii",
    "focus": "i dati|i risultati|le cose|questi dati|le informazioni|le opzioni|la risposta|il risultato|il riepilogo|le risposte|i numeri|le alternative|le cifre|i valori|the results|the data|the information|the numbers|the figures|the options|the answer|your answers|your replies|the alternatives|the values|them|it",
    "connector": "in|as|to|con|come|sotto forma di|nel formato|using|in the form of|sotto forma di una|in formato",
    "table": "una tabella|tabella|una griglia|griglia|una matrice|righe e colonne|colonne e righe|colonne affiancate|colonne separate|colonne|formato tabellare|a table|a grid|a matrix|a spreadsheet|rows and columns|columns and rows|side by side columns|separate columns|columns|tabular form|a tabular layout|a tabular format|table format",
    "list": "una lista|un elenco|un elenco puntato|un elenco di punti|una lista puntata|punti elenco|punti separati|un punto per riga|un punto alla volta|una voce per riga|punti|un elenco a punti|a list|a bulleted list|a bullet list|bullet points|bullets|separate bullet points|one bullet per item|one item per line|one point per line",
    "brief": "il succo|il succo del discorso|l'essenziale|lo stretto necessario|il minimo indispensabile|il punto|al punto|dritto al punto|direttamente al punto|una versione sintetica|subito al punto|poche parole|poche righe|una sintesi|una risposta sintetica|una risposta concisa|più sintetico|più conciso|più breve|più corto|meno dettagli|risposte più brevi|breve|conciso|a summary|the essentials|the bare minimum|the bottom line|the gist|the key takeaways|to the point|straight to the point|a concise answer|shorter answers|short and sweet|shorter|more concise|short|brief|concise|a few words|a few lines|less detail",
    "prose": "paragrafi|prosa|testo continuo|un paragrafo|un lungo paragrafo|un muro di testo|papiri|un papiro|spiegazioni lunghe|un testo lungo|un testo discorsivo|un lungo testo|paragraphs|a paragraph|a long paragraph|prose|a wall of text|long explanations|a lengthy explanation|a long explanation",
    "replace": "invece di|instead of|al posto di|anziché|anziche|piuttosto che|invece del|rather than",
    "over": "over",
    "neg": "non|not",
    "but": "ma|but",
    "before": "prima di|prima della|prima del|prima di fare|before|prior to",
    "after": "dopo|solo dopo|dopo aver|solo dopo aver|dopo la|dopo il|after|only after|after you|only after you|once you|after having",
    "first": "prima|per prima cosa|come prima cosa|inizia con|first|start with|start by",
    "then": "poi|e poi|e solo dopo|solo dopo passa a|successivamente|infine|quindi|then|and then|and only then|finally|next",
    "search": "cerca|cercare|cercato|trova|trovare|trovato|individua|individuare|ricerca|search|searching|find|finding|locate|locating|look up|looking up",
    "read": "leggi|leggere|letto|lettura|consulta|consultare|consultato|esamina|esaminare|esaminato|read|reading|consult|consulting|inspect|inspecting|review|reviewing",
    "verify": "verifica|verificare|verificato|controlla|controllare|controllato|validazione|convalida|controllo|check|checking|verify|verifying|validate|validating|cross check|cross checking|validation",
    "compare": "confronta|confrontale|confrontali|confrontarle|confrontarli|confrontare|confronto|paragona|paragonare|compare|comparing|comparison|compare them|comparing them",
    "compute": "calcola|calcolare|calcolo|somma|sommare|calculate|calculating|compute|computing|aggregate|aggregating",
    "filter": "filtra|filtrare|filtrato|filter|filtering",
    "source": "le fonti|le fonti originali|i documenti|i dati originali|i record|le prove|le evidenze|le fonti primarie|the sources|the original sources|the documents|the records|the underlying records|the evidence|the raw data|the primary sources",
    "polite": "per favore|grazie|please|thanks",
    "only": "solo|soltanto|just|only",
}
PHRASES = {}
for concept, synonyms in LEXICON.items():
    for phrase in synonyms.split("|"):
        key = tuple(phrase.split())
        if key in PHRASES:
            raise ValueError("Ambiguous semantic lexicon")
        PHRASES[key] = concept
WIDTH = max(map(len, PHRASES))
OPERATIONS = {"search", "read", "verify", "compare", "compute", "filter"}
STYLES = {"list", "table", "brief"}


@dataclass(frozen=True)
class Meaning:
    style: str | None = None
    steps: tuple[str, ...] = ()
    excluded: str | None = None


def concepts(text):
    if not isinstance(text, str) or len(text) > 260:
        return []
    text = text.strip().casefold().replace("’", "'")
    if not re.fullmatch(
        r"[a-zàèìéòù]+(?:'[a-z]+)?(?:[,:]? +[a-zàèìéòù]+(?:'[a-z]+)?)*[.!]?", text
    ):
        return []
    words = tuple(re.findall(r"[a-zàèìéòù]+(?:'[a-z]+)?", text))
    tokens = []
    i = 0
    while i < len(words):
        for size in range(min(WIDTH, len(words) - i), 0, -1):
            concept = PHRASES.get(words[i : i + size])
            if concept:
                tokens.append(concept)
                i += size
                break
        else:
            return []
    return tokens


def take(tokens, *options):
    if tokens and tokens[0] in options:
        return tokens.pop(0)
    return None


def style(tokens):
    take(tokens, "request")
    take(tokens, "focus")
    take(tokens, "connector")
    take(tokens, "only")
    return take(tokens, *STYLES, "prose")


def operation(tokens):
    op = take(tokens, *OPERATIONS)
    if op:
        take(tokens, "focus", "source")
    return op


def interpret(text):
    tokens = concepts(text)
    take(tokens, "polite")
    standing = take(tokens, "standing")
    take(tokens, "polite")
    pref = take(tokens, "prefer", "wish")
    standing = take(tokens, "standing") or standing
    if not standing and pref != "prefer":
        return None
    if tokens and tokens[-1] == "polite":
        tokens.pop()
    if not tokens:
        return None
    if tokens[0] in OPERATIONS | {"first", "before", "after"}:
        # Bind prerequisite -> dependent regardless of surface order.
        prefix = take(tokens, "first", "before", "after")
        left = operation(tokens)
        if prefix in ("before", "after"):
            relation = "after" if prefix == "before" else "before"
        else:
            relation = take(tokens, "before", "after", "then")
        right = operation(tokens)
        if not (left and right and relation) or left == right or tokens:
            return None
        if prefix == "first" and relation == "after":
            return None
        return Meaning(steps=(right, left) if relation == "after" else (left, right))
    # Resolve which format is preferred, and reject contradictory choices.
    reverse = take(tokens, "replace", "neg")
    left = style(tokens)
    right = None
    if reverse == "neg":
        if not take(tokens, "but"):
            return None
    elif not reverse and tokens:
        if not take(tokens, "replace", "neg", "over") or not tokens:
            return None
    if reverse or tokens:
        right = style(tokens)
        if not right or not left or right == left:
            return None
    if reverse:
        left, right = right, left
    if tokens or left not in STYLES or right == "brief":
        return None
    return Meaning(style=left, excluded=right)
