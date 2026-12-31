"""Opt-in real inference through the signed gateway on temporary, synthetic data."""

import argparse
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path

import qualify_personal_learning as base


class WorkroomCases(base.Acceptance):
    request_timeout = 120

    async def test_real_workroom(self):
        path = "/api/me/workroom"

        async def change(op, **body):
            return json.loads(
                await self.request("PATCH", path, json=dict(op=op, **body))
            )

        def ref(row):
            return {"key": row["id"], "revision": row["revision"]}

        result = await self.turn(
            "teach",
            "teach",
            "Learn method Crate audit: Read the crate count | Read the pallet count; Add both counts and return just the number",
        )
        self.assertIn("Draft ready", result["output"])
        self.assertFalse(self.model.calls)
        state = json.loads(await self.request("GET", path))
        (draft,) = state["methods"]
        (row,) = (await change("method", action="approve", **ref(draft)))["methods"]
        example = "Count the packages in the list. Cross check them with the manifest. Then report discrepancies."
        data = await change(
            "distill",
            title="Package audit",
            example=example,
            revision="",
            session="teach",
        )
        extracted = next(i for i in data["methods"] if i["title"] == "Package audit")
        self.assertEqual(extracted["active"], [])
        self.assertGreaterEqual(len(extracted["draft"]), 3)
        self.assertRegex(
            extracted["draft"][-1].lower(),
            r"discrepanc|difference|mismatch|inconsistenc",
        )
        self.assertRegex(extracted["draft"][-1].lower(), r"report|document|note|record")
        print(json.dumps({"draft": extracted["draft"]}), flush=True)
        (plan,) = (
            await change(
                "plan",
                budget=12,
                context="There are 6 crates and 4 pallets.",
                **ref(row),
            )
        )["plans"]
        while plan["state"] in {"ready", "blocked"}:
            (plan,) = (await change("advance", session="teach", **ref(plan)))["plans"]
            print(
                "model outputs",
                [answer[:220] for _, answer in self.model.calls[-4:]],
                flush=True,
            )
            print(
                json.dumps(
                    {
                        "state": plan["state"],
                        "spent": plan["spent"],
                        "tasks": plan["tasks"],
                    }
                ),
                flush=True,
            )
        self.assertEqual(plan["state"], "review")
        self.assertRegex(plan["tasks"][-1]["answer"], r"\b10\b")
        self.assertLessEqual(len(self.model.calls), 13)
        await change("finish", action="accept", **ref(plan))
        actual = await self.turn(
            "query", "new-chat", "Use Crate audit: 6 crates and 4 pallets."
        )
        system, answer = self.model.calls[-1]
        print(json.dumps({"answer": actual["output"]}), flush=True)
        self.assertEqual(actual["output"].strip(), "10")
        events = await self.request("GET", "/api/runtime/runs/query/events")
        self.assertNotIn("6 + 4 =", events)
        self.assertNotIn("Add both counts", events)
        self.assertIn("Add both counts", system)
        self.assertRegex(answer, r"\b10\b")
        await self.request("PATCH", "/api/me/learning", json={"paused": True})
        await self.turn(
            "paused", "pause-chat", "Use Crate audit: 2 crates and 3 pallets."
        )
        self.assertNotIn("Add both counts", self.model.calls[-1][0])

    async def test_real_observations(self):
        path = "/api/me/workroom"

        async def current():
            state = json.loads(await self.request("GET", path))
            (row,) = state["methods"]
            return row, state["inbox"]

        async def decide(action):
            row, _ = await current()
            await self.request(
                "PATCH",
                path,
                json={
                    "op": "method",
                    "action": action,
                    "key": row["id"],
                    "revision": row["revision"],
                },
            )

        example = "Per la verifica casse: Leggi la quantità di casse; Restituisci solo il numero"
        for index in (1, 2):
            await self.turn(f"show-{index}", f"private-{index}", example)
            self.assertEqual(len(self.model.calls), index)
            row, inbox = await current()
            self.assertEqual(row["source"], "conversation")
            self.assertEqual(row["state"], "draft")
            self.assertEqual(row["active"], [])
            self.assertEqual(row["health"]["examples"], index)
            self.assertNotIn(
                "Private procedure for this task only", self.model.calls[-1][0]
            )
        self.assertIn("repeated", {item["kind"] for item in inbox})
        await decide("approve")
        result = await self.turn(
            "recall", "another-chat", "Usa verifica casse: 7 casse."
        )
        self.assertIn("Leggi la quantità di casse", self.model.calls[-1][0])
        print(json.dumps({"observations": 2, "recalled": result["output"]}), flush=True)
        self.assertEqual(result["output"].strip(), "7")
        old, _ = await current()
        await self.turn(
            "fix",
            "correction",
            "Correggi metodo verifica casse: Leggi il peso; Restituisci solo il numero",
        )
        edited, _ = await current()
        self.assertEqual(edited["active"], old["active"])
        self.assertIn("Leggi il peso", edited["draft"])
        await decide("approve")
        await decide("undo")
        restored, _ = await current()
        self.assertEqual(restored["active"], old["active"])
        for _ in range(3):
            await decide("failed")
        paused, _ = await current()
        self.assertEqual(paused["state"], "paused")
        await self.turn("check", "after-pause", "Usa verifica casse: 5 casse.")
        self.assertNotIn("Leggi la quantità di casse", self.model.calls[-1][0])
        print(
            json.dumps(
                {
                    "undo": True,
                    "state": paused["state"],
                    "model_calls": len(self.model.calls),
                }
            ),
            flush=True,
        )

    async def test_real_documents(self):
        path = "/api/me/workroom"

        async def save(name, value, revision=""):
            state = json.loads(await self.request("PATCH", path, json={
                "op": "save", "name": name, "text": value, "revision": revision,
            }))
            return next(item["revision"] for item in state["files"] if item["name"] == name)

        revision = await save("prima.md", "Attivo: B2, F6. Perso: X9.")
        await save("seconda.md", "Attivo: X9, F6. Perso: B2.")
        question = ("Confronta prima.md e seconda.md. Quale codice è attivo in entrambi gli elenchi? "
                    "Restituisci solo il codice.")
        result = await self.turn("letters", "document-session", question)
        self.assertEqual(result["output"], "F6")
        (team,) = json.loads(await self.request("GET", path))["teams"]
        self.assertEqual(team["state"], "review")
        self.assertEqual(team["spent"], len(self.model.calls))
        self.assertLessEqual(team["spent"], team["budget"])
        self.assertNotIn("Attivo: B2", json.dumps(team))

        # Invalidate the evidence, then ask the identical question again.
        await save("prima.md", "Attivo: B2, X9. Perso: F6.", revision)
        (old,) = json.loads(await self.request("GET", path))["teams"]
        self.assertEqual(old["state"], "unavailable")
        self.assertEqual(old["tasks"], [])
        updated = await self.turn("letters-new", "document-session", question)
        self.assertEqual(updated["output"], "X9")
        print(json.dumps({"documents": True, "before": result["output"], "after": updated["output"],
                          "stale_board": old["state"], "calls": len(self.model.calls)}), flush=True)

    async def test_real_automatic(self):
        path = "/api/me/workroom"
        for name, value in (("current.csv", 6), ("pending.csv", 7)):
            await self.request("PATCH", path, json={
                "op": "save", "name": name, "text": f"units,state\n{value},ready\n19,hold",
                "revision": "",
            })
        direct = await self.turn("simple", "e2e-session", "Sum units in current.csv where state=ready")
        self.assertEqual(direct["output"], "6")
        self.assertFalse(self.model.calls)
        answer = await self.turn("automatic", "e2e-session",
            "Somma units in current.csv e pending.csv dove state=ready.")
        self.assertEqual(answer["output"], "13")
        (row,) = json.loads(await self.request("GET", path))["teams"]
        self.assertTrue(row["automatic"])
        self.assertEqual(row["owner"], "automatic")
        self.assertEqual(row["state"], "review")
        self.assertEqual(row["sources"], ["current.csv", "pending.csv"])
        children = await self.service.runtime.services.store.children(row["owner"])
        self.assertGreaterEqual(len({child.session_id for child in children}), 6)
        self.assertEqual(row["spent"], len(self.model.calls))
        if base.options.desktop:
            await self._desktop("Automatic file analysis through private chat")
            (accepted,) = json.loads(await self.request("GET", path))["teams"]
            self.assertEqual(accepted["state"], "accepted")
        print(json.dumps({"automatic":True, "sources":row["sources"], "direct":direct["output"],
                          "answer":answer["output"],"children":len(children),
                          "calls":len(self.model.calls),"desktop":bool(base.options.desktop)}),flush=True)

    async def test_real_team(self):
        await self.turn("before-team", "e2e-session", "Il mio briefing")
        self.assertFalse(self.model.calls)
        path = "/api/me/workroom"
        if base.options.desktop:
            await self._desktop("Automatic agent team through signed gateway")
        else:
            await self.request(
                "PATCH",
                path,
                json={
                    "op": "coordinate",
                    "session": "e2e-session",
                    "budget": 17,
                    "goal": "Calculate the total items across both groups. Return just the number.",
                    "context": "First group has 8 items. Second group has 5 items.",
                },
            )
        row = await self._completed_team(path)
        self.assertEqual(row["state"], "accepted" if base.options.desktop else "review")
        self.assertLessEqual(len(self.model.calls), row["spent"])
        self.assertLessEqual(row["spent"], 17)
        self.assertEqual(row["tasks"][-1]["answer"], "13")
        self.assertGreaterEqual(sum(not t["needs"] for t in row["tasks"]), 2)
        children = await self.service.runtime.services.store.children(row["owner"])
        self.assertGreaterEqual(len({child.session_id for child in children}), 6)
        self.assertTrue(all(c.parent_run_id == row["owner"] for c in children))
        print(
            json.dumps(
                {"children": len(children), "desktop": bool(base.options.desktop)}
            ),
            flush=True,
        )

    async def _completed_team(self, path):
        async with asyncio.timeout(240):
            while True:
                (row,) = json.loads(await self.request("GET", path))["teams"]
                if row["state"] not in {"planning", "running"}:
                    break
                await asyncio.sleep(0.5)
        print(
            json.dumps(
                {
                    "team": row["state"],
                    "spent": row["spent"],
                    "strategy": row["strategy"],
                    "tasks": [
                        {
                            k: t[k]
                            for k in (
                                "instruction",
                                "needs",
                                "state",
                                "answer",
                                "feedback",
                            )
                        }
                        for t in row["tasks"]
                    ],
                    "model_outputs": [answer[:240] for _, answer in self.model.calls],
                }
            ),
            flush=True,
        )
        return row

    async def test_real_selection(self):
        # Run the same decision twice, with a different order and a fresh session.
        places = [
            "Iris has 15 seats and a lift.",
            "Maple has 25 seats but no lift.",
            "Cedar has 22 seats and a lift.",
        ]
        for index, order in enumerate((places, places[::-1])):
            self.model.calls.clear()
            run = await self.turn(
                f"choose-{index}",
                f"selection-{index}",
                "Avvia un team (17): Choose the only venue that fits all guests and has a lift. "
                "Return just its name.\nWe need 20 seats and a lift. "
                + " ".join(order),
            )
            self.assertIn("Team avviato", run["output"])
            row = await self._completed_team("/api/me/workroom")
            self.assertLessEqual(len(self.model.calls), row["spent"])
            self.assertLessEqual(row["spent"], 17)
            self.assertEqual(row["state"], "review")
            self.assertEqual(row["tasks"][-1]["answer"].casefold().rstrip("."), "cedar")
            self.assertGreaterEqual(sum(not t["needs"] for t in row["tasks"]), 2)
            await self.request(
                "PATCH",
                "/api/me/workroom",
                json={
                    "op": "team",
                    "key": row["id"],
                    "revision": row["revision"],
                    "action": "forget",
                },
            )

    async def _desktop(self, scenario):
        # The test device is provided by the desktop fixture. Only the workroom
        # route crosses into this temporary authenticated gateway.
        cli = base.options.desktop.resolve() / "node_modules/.bin/playwright"
        self.assertTrue(cli.is_file(), "Build the disposable desktop test app first")
        origin = str(self.client.make_url("/").origin())
        proc = await asyncio.create_subprocess_exec(
            str(cli),
            "test",
            "e2e/desktop-management-screens.spec.mjs",
            "--workers=1",
            "-g",
            scenario,
            cwd=base.options.desktop.resolve(),
            env={**os.environ, "OPENAGENT_WORKROOM_MLX_ORIGIN": origin},
        )
        try:
            self.assertEqual(await asyncio.wait_for(proc.wait(), 275), 0)
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()

    async def test_real_desktop(self):
        await self.turn("before-ui", "e2e-session", "Il mio briefing")
        self.assertFalse(self.model.calls)
        await self._desktop("Private analysis through MLX")
        state = json.loads(await self.request("GET", "/api/me/workroom"))
        (plan,) = state["plans"]
        self.assertEqual(plan["state"], "accepted")
        self.assertEqual(plan["spent"], 6)
        self.assertEqual(len(self.model.calls), 6)
        self.assertEqual(plan["tasks"][-1]["answer"], "10")
        print(
            json.dumps(
                {"desktop": True, "state": plan["state"], "calls": 6, "answer": "10"}
            ),
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model")
    parser.add_argument(
        "--case",
        choices=["workroom", "observations", "team", "selection", "automatic", "documents", "all"],
        default="all",
    )
    parser.add_argument(
        "--desktop",
        type=Path,
        help="Only test a built Electron test directory against this gateway",
    )
    base.options = parser.parse_args()
    base.options.product_prompts = True
    if base.options.desktop and base.options.case == "documents":
        parser.error("The documents case exercises the HTTP gateway directly")
    if base.options.desktop:
        result = unittest.TextTestRunner(verbosity=2).run(
            WorkroomCases(
                "test_real_" + base.options.case if base.options.case in ("team", "automatic") else "test_real_desktop"
            )
        )
        sys.exit(not result.wasSuccessful())
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite(
            WorkroomCases("test_real_" + name)
            for name in ("workroom", "observations", "team", "selection", "automatic", "documents")
            if base.options.case in ("all", name)
        )
    )
    sys.exit(not result.wasSuccessful())
