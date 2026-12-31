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

    async def test_real_desktop(self):
        # The test device is provided by the desktop fixture. Only the workroom
        # route crosses into this temporary authenticated gateway.
        cli = base.options.desktop.resolve() / "node_modules/.bin/playwright"
        self.assertTrue(cli.is_file(), "Build the disposable desktop test app first")
        await self.turn("before-ui", "e2e-session", "Il mio briefing")
        self.assertFalse(self.model.calls)
        origin = str(self.client.make_url("/").origin())
        proc = await asyncio.create_subprocess_exec(
            str(cli),
            "test",
            "e2e/desktop-management-screens.spec.mjs",
            "--workers=1",
            "-g",
            "Private analysis through MLX",
            cwd=base.options.desktop.resolve(),
            env={**os.environ, "OPENAGENT_WORKROOM_MLX_ORIGIN": origin},
        )
        try:
            self.assertEqual(await asyncio.wait_for(proc.wait(), 275), 0)
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()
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
        "--case", choices=["workroom", "observations", "all"], default="all"
    )
    parser.add_argument(
        "--desktop",
        type=Path,
        help="Only test a built Electron test directory against this gateway",
    )
    base.options = parser.parse_args()
    base.options.product_prompts = True
    if base.options.desktop:
        result = unittest.TextTestRunner(verbosity=2).run(
            WorkroomCases("test_real_desktop")
        )
        sys.exit(not result.wasSuccessful())
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite(
            WorkroomCases("test_real_" + name)
            for name in ("workroom", "observations")
            if base.options.case in ("all", name)
        )
    )
    sys.exit(not result.wasSuccessful())
