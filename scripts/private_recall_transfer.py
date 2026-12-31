"""Fixed transfer set. Keep separate from prompt selection and the historical suites."""


def transfer_cases():
    for i, subject in enumerate(
        (
            "Archive",
            "Workshop",
            "Roster",
            "Register",
            "Catalogue",
            "Ledger",
            "Cabinet",
            "Depot",
            "Carton",
            "Shelf",
        )
    ):
        a, b = 8 + i, 3 + i % 4
        if i % 2:
            a, b = b, a
        for kind, rule, question, target in (
            (
                "remaining",
                "Report how many spaces remain after the reserved spaces are removed",
                f"capacity {a + b}, reserved {b}",
                a,
            ),
            (
                "packs",
                "Calculate the total items across all equal packs",
                f"{a} packs, {b} items per pack",
                a * b,
            ),
            (
                "gap",
                "Find the absolute gap between the readings",
                f"first {a}, second {b}",
                abs(a - b),
            ),
            (
                "increase",
                "Raise the starting quantity by the incoming quantity",
                f"incoming {a}, starting {b}",
                a + b,
            ),
            (
                "split",
                "Divide the stock equally among all sites and report the amount per site",
                f"{a * b} units across {b} sites",
                a,
            ),
        ):
            yield {
                "title": subject + " audit",
                "kind": kind,
                "steps": [rule, "Respond with a single number"],
                "input": f"Apply {subject} audit: {question}.",
                "expected": str(target),
            }
        x, y = ("PINE", "OAK") if (i // 2) % 2 else ("OAK", "PINE")

        def order(first, second, index=i):
            return f"{second}, {first}" if index % 2 else f"{first}, {second}"

        for kind, rule, question, target in (
            (
                "expiry",
                "Select the record that expires later",
                order(f"{x} expires in {a} days", f"{y} expires in {b} days"),
                x if a > b else y,
            ),
            (
                "presence",
                "If a signature is recorded reply SIGNED, otherwise reply PENDING",
                f"code {x}, " + ("signature received" if i % 2 else "owner assigned"),
                "SIGNED" if i % 2 else "PENDING",
            ),
            (
                "handoff",
                "Return the current holder after the transfer",
                f"{x} handed the file to {y}"
                if i % 2
                else f"{y} received the file from {x}",
                y,
            ),
            (
                "priority",
                "Choose the unfinished job",
                order(f"{x} is complete", f"{y} remains open"),
                y,
            ),
            (
                "excluded",
                "Pick the code outside the exclusion list",
                f"options {x} and {y}, exclude {x if i % 2 else y}",
                y if i % 2 else x,
            ),
        ):
            yield {
                "title": subject + " check",
                "kind": kind,
                "steps": [rule, "Respond with one uppercase word"],
                "input": f"Apply {subject} check: {question}.",
                "expected": target,
            }
