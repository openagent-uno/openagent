"""Frozen transfer set. Keep this out of runtime code and out of development runs."""

CASES = [
    (
        "capacity",
        "Compare river.md, dune.md and meadow.md. Choose the cheapest site with a lift for 64 people. Return only the name.",
        {
            "river.md": "River has 63 seats. Lift available. Price 40.",
            "dune.md": "Dune has 80 seats. Price 60. Lift available.",
            "meadow.md": "Meadow has 70 seats. Lift available. Price 80.",
        },
        "Dune",
    ),
    (
        "range",
        "Compare teal.md, rose.md and gold.md. Which option has the lowest cost with at least 12 ports and at most 50 watts? Return only the name.",
        {
            "teal.md": "Teal: 16 ports, 51 watts, cost 19.",
            "rose.md": "Rose: 11 ports, 40 watts, cost 12.",
            "gold.md": "Gold: 12 ports, 50 watts, cost 41.",
        },
        "Gold",
    ),
    (
        "italian",
        "Confronta viola.md, menta.md e sabbia.md. Scegli la sala più economica con ascensore per 22 persone. Restituisci solo il nome.",
        {
            "viola.md": "Viola ha 26 posti. Ascensore disponibile. Prezzo 98.",
            "menta.md": "Menta ha 21 posti. Ascensore disponibile. Prezzo 60.",
            "sabbia.md": "Sabbia ha 45 posti. Ascensore assente. Prezzo 81.",
        },
        "Viola",
    ),
    (
        "maximize",
        "Compare violet.md, green.md and coral.md. Choose the highest score with at most 17 hours. Return only the name.",
        {
            "violet.md": "Violet: 25 hours, score 99.",
            "green.md": "Green: 7 hours, score 62.",
            "coral.md": "Coral: 17 hours, score 87.",
        },
        "Coral",
    ),
    (
        "three-lists",
        "Compare tue.md, wed.md and thu.md. Which ID is marked active in all three lists? Return only the ID.",
        {
            "tue.md": "Active: R8, H3, L6. Archived: P4.",
            "wed.md": "Active: H3, R8, P4. Archived: L6.",
            "thu.md": "Archived: H3. Active: L6, P4, R8.",
        },
        "R8",
    ),
    (
        "split-status",
        "Compare lab.md and dock.md. Which item is approved in the first list and held in the second list? Return only the item.",
        {
            "lab.md": "Approved: B7, N2. Held: M8.",
            "dock.md": "Approved: B7. Held: M8, N2.",
        },
        "N2",
    ),
    (
        "common-italian",
        "Confronta alba.md e sera.md. Quale codice è confermato in entrambi gli elenchi? Restituisci solo il codice.",
        {
            "alba.md": "Confermato: U2, G9. Annullato: T6.",
            "sera.md": "Annullato: U2. Confermato: T6, G9.",
        },
        "G9",
    ),
    (
        "sets-prose",
        "Compare cargo.md and stock.md. Which part can we ship if it must be present in both inventories? Return only the part.",
        {
            "cargo.md": "We received bolts, clamps and hooks.",
            "stock.md": "We have tape and clamps left. Hooks were sold out.",
        },
        "clamps",
    ),
    (
        "decision",
        "Compare final.md, first.md and idea.md. Which day was finally approved for the tour? Return only the weekday.",
        {
            "final.md": "On July 18 the board approved Friday, replacing Sunday.",
            "first.md": "On July 12 the board approved Sunday.",
            "idea.md": "On July 22 a Monday tour was proposed and rejected.",
        },
        "Friday",
    ),
    (
        "revisions",
        "Compare rev.md, proposal.md and draft.md. Which color is the latest approved choice? Return only the color.",
        {
            "rev.md": "2026-02-02: Approved: copper.",
            "proposal.md": "2026-02-05: Proposed: silver.",
            "draft.md": "2026-01-30: Approved: bronze.",
        },
        "copper",
    ),
    (
        "superseded",
        "Compare notes.md and minutes.md. Which city is now the agreed destination? Return only the city.",
        {
            "notes.md": "At first we agreed to go to Porto.",
            "minutes.md": "The committee replaced Porto with Turin. A request to change again to Lyon was declined.",
        },
        "Turin",
    ),
    (
        "policy",
        "Compare rules.md, forms.md and review.md. Who is eligible for the badge? Return only the name.",
        {
            "rules.md": "The badge requires a completed form and a supervisor's approval.",
            "forms.md": "Mae and Jo filed complete forms. Lin left a field blank.",
            "review.md": "Lin and Jo received approval. Mae is waiting.",
        },
        "Jo",
    ),
    (
        "absence",
        "Compare north.md, west.md and south.md. Which project lacks a confirmed sponsor and an assigned lead? Return only the name.",
        {
            "north.md": "North has a lead but no sponsor.",
            "west.md": "West has no lead. A sponsor was proposed but never confirmed.",
            "south.md": "South has a confirmed sponsor and no lead.",
        },
        "West",
    ),
    (
        "chain",
        "Compare index.md and locations.md. Where does the person responsible for returns work? Return only the city.",
        {
            "index.md": "Noel handles exchanges. Paz handles returns. Ari handles sales.",
            "locations.md": "Ari works in Oslo. Paz works in Riga. Noel works in Rome.",
        },
        "Riga",
    ),
    (
        "uncertain",
        "Compare invite.md and messages.md. Which room was approved? Return only the name or UNKNOWN if unconfirmed.",
        {
            "invite.md": "Room Cedar and room Iris were shortlisted.",
            "messages.md": "All votes were deferred. There is no approved room.",
        },
        "UNKNOWN",
    ),
    (
        "exception",
        "Compare policy.md and list.md. Who may enter the reading room? Return only the name.",
        {
            "policy.md": "Only members can enter. A suspended member cannot enter even with a reservation.",
            "list.md": "Tao is a guest with a reservation. Ina is a member. Sam is a suspended member with a reservation.",
        },
        "Ina",
    ),
]
