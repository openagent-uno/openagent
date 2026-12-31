"""Supplementary questions that require reading without a structured calculation."""

CASES = [
    (
        "text-role",
        "Confronta turni.md e registro.md. Quale persona sarà responsabile del laboratorio nel turno di venerdì? Restituisci solo il nome.",
        {
            "registro.md": "Nina gestisce il laboratorio, Vito il magazzino. In caso di assenza la responsabilità passa alla persona di turno nello stesso reparto.",
            "turni.md": "Venerdì Nina è in ferie. Eva è di turno al magazzino e Gino in laboratorio. Vito rientra sabato.",
        },
        "Gino",
    ),
    (
        "text-price",
        "Compare catalog.md and changes.md. Which supplier is cheapest after the extra delivery charges? Return only the name.",
        {
            "catalog.md": "For the complete order Nestor asks 120 pounds, Rhea asks 105 pounds, and Helios asks 130 pounds. All prices exclude delivery.",
            "changes.md": "Nestor waives the delivery fee. Rhea adds 20 pounds for delivery. Helios adds 4 pounds.",
        },
        "Nestor",
    ),
    (
        "text-version",
        "Compare tickets.md, events.md and inventory.md. Which asset was returned to service after inspection? Return only the code.",
        {
            "tickets.md": "One ticket covers two printers: Z4 and K7. Both came in offline. A different ticket covers the router Q2.",
            "events.md": "The technician cleared the printer in the west room after inspection. The east printer remains offline and the router is awaiting parts.",
            "inventory.md": "The router Q2 and printer K7 are in the west room. Z4 is in the east room.",
        },
        "K7",
    ),
    (
        "text-date",
        "Confronta partenza.md e conferma.md. In quale città si terrà la cena del secondo giorno? Restituisci solo la città.",
        {
            "partenza.md": "Il viaggio inizia martedì. La prima cena si tiene a Napoli. Per la sera successiva era prevista una cena a Salerno.",
            "conferma.md": "Per lavori a Salerno, la cena di mercoledì è stata spostata definitivamente ad Amalfi. Giovedì è prevista una visita a Ravello.",
        },
        "Amalfi",
    ),
    (
        "text-priority",
        "Compare queue.md and policy.md. Which request is next in line? Return only the ID.",
        {
            "queue.md": "Case P3 arrived at 08:02 and is routine. Case G9 arrived at 08:31 and is urgent. Case B2 arrived at 07:51 and is urgent but awaiting consent. Case K1 arrived at 09:11 and is urgent.",
            "policy.md": "Handle urgent cases before routine ones. Within a category the earliest arrival goes first. Cases awaiting consent are excluded until cleared.",
        },
        "G9",
    ),
    (
        "text-authority",
        "Compare roles.md, draft.md and memo.md. Which venue has been formally selected? Return only the name or UNKNOWN if unconfirmed.",
        {
            "roles.md": "Only the chair can select the venue. Sam is the chair. Kai prepares the shortlist.",
            "draft.md": "Kai describes the Palm as confirmed, with Elm as an alternative. Both rooms are available.",
            "memo.md": "Sam thanks Kai and will decide next week after a site visit. The catering menu is already approved.",
        },
        "UNKNOWN",
    ),
    (
        "text-translation",
        "Confronta listino.md e dieta.md. Quale piatto è adatto al cliente? Restituisci solo il nome.",
        {
            "listino.md": "The Amber plate contains peas and butter. The Cloud plate has lentils and olive oil. The Sun plate contains peas and olive oil. These are the only ingredients.",
            "dieta.md": "Il cliente evita tutti i latticini e ha chiesto di escludere anche i piselli.",
        },
        "Cloud",
    ),
    (
        "text-four",
        "Compare duties.md, matrix.md, roster.md and substitutions.md. Who is handling returns for the outlet? Return only the name.",
        {
            "duties.md": "Returns go to the aftercare desk. Purchases go to the sales desk.",
            "matrix.md": "The outlet uses team Lake for aftercare and team Hill for sales. The main store does the reverse.",
            "roster.md": "At team Lake the desk is normally staffed by Al. At team Hill the desk is staffed by Mia.",
            "substitutions.md": "Ben is covering Al at the outlet for this shift. Cora is covering Mia at the main store.",
        },
        "Ben",
    ),
]
