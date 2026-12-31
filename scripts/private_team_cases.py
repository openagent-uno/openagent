"""Fixed synthetic workloads with hand-checked expectations. Only the scorer reads expected."""

CASES = [
    (
        "filtered",
        "Calculate total units across north.csv, east.tsv and south.json where state=ready. Return only the number.",
        {
            "north.csv": "units,state\n14,ready\n9,late\n2,ready",
            "east.tsv": "units\tstate\n3\tready\n7\tmissing",
            "south.json": '[{"units":5,"state":"ready"},{"units":12,"state":"late"}]',
        },
        "24",
    ),
    (
        "difference",
        "Find the absolute difference of amount between audit.csv and register.csv where kind=posted. Return only the number.",
        {
            "audit.csv": "kind,amount\nposted,15\nposted,-3\nvoid,17",
            "register.csv": "amount,kind\n23,posted\n2,posted\n8,draft",
        },
        "13",
    ),
    (
        "decimal",
        "Somma costo in uno.csv e due.csv e tre.tsv dove tipo=ok. Restituisci solo il numero.",
        {
            "uno.csv": "costo,tipo\n3.75,ok\n5.25,ok",
            "due.csv": "costo,tipo\n12.50,no\n4.5,ok",
            "tre.tsv": "costo\ttipo\n-2.25\tok\n3\tok",
        },
        "14.25",
    ),
    (
        "count",
        "Count rows across a.csv, b.tsv, c.csv and d.json where result=pass. Return only the number.",
        {
            "a.csv": "result\npass\npass\nfail",
            "b.tsv": "result\nfail\nskip",
            "c.csv": "result\npass\npass\npass",
            "d.json": '[{"result":"fail"},{"result":"pass"}]',
        },
        "6",
    ),
    (
        "minimum",
        "Find minimum score across spring.csv, summer.csv and fall.csv where group=green. Return only the number.",
        {
            "spring.csv": "score,group\n14,green\n4,red\n18,green",
            "summer.csv": "score,group\n9,green\n12,green",
            "fall.csv": "score,group\n15,green\n3,red",
        },
        "9",
    ),
    (
        "maximum",
        "Maximum days in former.tsv and current.csv where level=high. Return only the number.",
        {
            "former.tsv": "days\tlevel\n11\thigh\n3\thigh\n97\tlow",
            "current.csv": "days,level\n10,high\n33,low\n19,high",
        },
        "19",
    ),
    (
        "constraints",
        "Compare oak.md, pine.md and lime.md. Choose the cheapest hall with a ramp for 35 guests. Return only the hall name.",
        {
            "oak.md": "Oak seats 40. Ramp available. Price 97.",
            "pine.md": "Pine seats 33. Ramp available. Price 78.",
            "lime.md": "Lime seats 60. Stairs only. Price 80.",
        },
        "Oak",
    ),
    (
        "timeline",
        "Compare base.md, change.md and notes.md. Which day was finally approved for the demo? Return only the weekday.",
        {
            "base.md": "On March 1 the team approved Monday for the demo.",
            "change.md": "On March 8 the chair approved moving the demo to Thursday, replacing Monday.",
            "notes.md": "On March 9 a Tuesday demo was suggested. The suggestion was rejected.",
        },
        "Thursday",
    ),
    (
        "overlap",
        "Compare early.md and late.md. Which code is marked ready in both lists? Return only the code.",
        {
            "early.md": "Ready: C7, D3, J8. Pending: A5.",
            "late.md": "Pending: C7, J8. Ready: A5, D3.",
        },
        "D3",
    ),
    (
        "missing",
        "Compare blue.md, grey.md and red.md. Which plan lacks a confirmed backup and an assigned owner? Return only the color.",
        {
            "blue.md": "Blue has a backup and no owner.",
            "grey.md": "Grey has no owner. The backup has only been proposed.",
            "red.md": "Red has an owner. There is no confirmed backup.",
        },
        "Grey",
    ),
]
