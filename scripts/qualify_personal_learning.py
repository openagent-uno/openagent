"""Opt-in acceptance on a temporary signed HTTP gateway with local MLX inference."""

import argparse
import asyncio
import json
import sys
import unittest
from pathlib import Path
from openagent_core.engine import Agent
from openagent_core.models.base import BaseModel, ModelResponse
from mlx_lm import stream_generate, load
from mlx_lm.sample_utils import make_sampler

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import test_document_gateway_http as gateway


class Local(BaseModel):
    model = "local-mlx"

    def __init__(self, path):
        self.runner, self.tokenizer = load(path)
        self.calls = []

    async def generate(self, messages, system=None, **kw):
        chat = [{"role": "system", "content": system or ""}] + list(messages)
        prompt = self.tokenizer.apply_chat_template(
            chat, tokenize=False, add_generation_prompt=True, enable_thinking=False
        )
        # Keep Metal inference on its owning thread while the HTTP
        # gateway continues to process status and cancellation requests.
        parts = []
        for chunk in stream_generate(
            self.runner,
            self.tokenizer,
            prompt=prompt,
            max_tokens=768,
            sampler=make_sampler(temp=0.0),
        ):
            parts.append(chunk.text)
            await asyncio.sleep(0)
        answer = "".join(parts)
        self.calls.append((system or "", answer))
        return ModelResponse(content=answer)


class Acceptance(gateway.DocumentGatewayHttpTests):
    request_timeout = 60  # Allow for local Metal initialization and token generation.
    poll_interval = 0.5

    def local_agent(self, db):
        from openagent_product_config import configure_product_prompts

        self.model = Local(options.model)
        config = {"memory": {"vault": {"backend": "documents"}}}
        if options.product_prompts:
            config = configure_product_prompts(config)
        agent = Agent(
            name="agent",
            model=self.model,
            memory=db,
            owns_memory=False,
            config=config,
            system_prompt=("You are a helpful assistant." if options.product_prompts else
                           "Rispondi nella lingua dell'utente. Usa solo dati forniti. Chiedi i dati mancanti."),
        )
        agent.product_environment = {}
        self.addAsyncCleanup(agent.shutdown)
        return agent

    async def test_real_private_turns(self):
        path = "/api/me/learning"

        async def exchange(n, text, expect, sid=None):
            before = len(self.model.calls)
            record = await self.turn(f"run-{n}", sid or f"session-{n}", text)
            events = await self.request("GET", f"/api/runtime/runs/run-{n}/events")
            answer = record["output"]
            self.assertTrue(answer.strip())
            for marker in ("[Memory checkpoint (turn ", "<openagent-turn-context>", "<session-id>", "Private procedure for this task only.",
                           "Personal defaults for this user only."):
                self.assertNotIn(marker.lower(), answer.lower())
                self.assertNotIn(marker.lower(), str(events).lower())
            if expect is None:
                self.assertEqual(len(self.model.calls), before)
                self.assertIn("Mi servono i dati" if n == 3 else "Procedura salvata.", answer)
                print(json.dumps({"case": n, "inference": False, "answer": answer}), flush=True)
                return
            self.assertEqual(len(self.model.calls), before + 1)
            prompt, _ = self.model.calls[-1]
            print(
                json.dumps(
                    {"case": n, "personal": expect, "answer": answer},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            self.assertEqual("Private procedure for this task only" in prompt, expect)
            if options.product_prompts:
                self.assertIn("Use the facts, labels and numbers", prompt)
            # A correct table can still be preceded by a false claim that
            # no data was supplied. Check both on the standalone profile.
            report = n in (2, 7, 9, 10, 13, 16, 18, 19, 20, 21)
            if options.product_prompts and report:
                self.assertNotRegex(
                    answer.casefold(),
                    r"nessun dato|nessuna fonte|non sono presenti dati|"
                    r"non sono stati forniti|non hai fornito|non ci sono dati|"
                    r"nessun.azione|non (?:è possibile|posso) (?:generare|preparare)|"
                    r"non (?:esiste|è disponibile) (?:alcun |un )?tool",
                )
            if n in (2, 7, 9, 10) or (options.product_prompts and report):
                rows = [[cell.strip().strip("*") for cell in line.split("|")]
                        for line in answer.splitlines() if "|" in line]
                for label, amount in (("Roma", "12"), ("Milano", "15")):
                    self.assertTrue(any(label in row and amount in row for row in rows), answer)
            return answer

        await exchange(
            1,
            "Per i report, prima raccogli i dati, poi verifica le fonti e infine prepara una tabella",
            None,
        )
        (saved,) = json.loads(await self.request("GET", path))["procedures"]
        self.assertEqual(saved["task"], "reports")
        query = "Prepara il report. Fonte A, Roma 12. Fonte B, Milano 15. Mostra le città e i valori."
        await exchange(2, query, True)
        await exchange(3, "Prepara il report. Non ho ancora inviato i dati.", None)
        summary = await exchange(4, "Summarize this meeting. The launch moved to Friday.", False)
        if getattr(self.engine.extensions, "personal_workroom", False):
            self.assertIn("Friday", summary)
            self.assertIn("launch", summary.casefold())
            self.assertNotRegex(summary.casefold(), r"memory checkpoint|thursday|\d")
        await exchange(
            5, "Stavolta prepara il report in prosa. Abbiamo 15 richieste.", False
        )
        args = {"revision": saved["revision"], "task": "reports"}
        for n, action in enumerate(("paused", "active"), 6):
            await self.request("PATCH", path, json={**args, "action": action})
            await exchange(n, query, action == "active")
        await exchange(
            8,
            "No, verifica i totali prima di preparare la tabella",
            None,
            sid="session-7",
        )
        (revised,) = json.loads(await self.request("GET", path))["procedures"]
        self.assertEqual(revised["before"], saved["steps"])
        await exchange(9, query, True)
        self.assertIn("Recalculate and check the totals", self.model.calls[-1][0])
        await self.request("PATCH", path, 409, json={**args, "action": "forget"})
        (restored,) = json.loads(
            await self.request(
                "PATCH",
                path,
                json={
                    "task": "reports",
                    "revision": revised["revision"],
                    "action": "undo",
                },
            )
        )["procedures"]
        await exchange(10, query, True)
        self.assertNotIn("Recalculate and check the totals", self.model.calls[-1][0])
        await self.request(
            "PATCH",
            path,
            json={
                "task": "reports",
                "revision": restored["revision"],
                "action": "forget",
            },
        )
        await exchange(11, query, False)

        # A note is a proposal, and a corrected variant must not override its parent.
        note = "/api/vault/notes/reports.md"
        source = "Per i report, prima raccogli i dati, poi verifica le fonti e infine prepara una tabella"
        await self.request("PUT", note, json={"content": source})
        (draft,) = json.loads(await self.request("PATCH", path, json={"document": "reports.md"}))["procedures"]
        self.assertEqual(draft["state"], "draft")
        await exchange(12, query, False)
        await self.request("PATCH", path, json={
            "task": draft["task"], "revision": draft["revision"], "action": "approve",
        })
        await exchange(13, query, True)
        await self.request("PUT", note, json={"content": "Withdrawn", "expected_revision": 1})
        await exchange(14, query, False)
        await self.request("PATCH", path, json={"clear_procedures": True})
        await exchange(15, source, None)
        sales = query.replace("il report.", "il report vendite.")
        await exchange(16, sales, True)
        await exchange(17, "No, controlla i totali prima di preparare la tabella", None, sid="session-16")
        await exchange(18, sales, True)
        self.assertIn("Recalculate and check the totals", self.model.calls[-1][0])
        await exchange(19, query.replace("il report.", "il report di marketing."), True)
        self.assertNotIn("Recalculate and check the totals", self.model.calls[-1][0])
        await self.request("PATCH", path, json={"paused": True})
        await exchange(20, sales, False)
        await self.request("PATCH", path, json={"paused": False})
        await exchange(21, sales, True)
        self.assertIn("Recalculate and check the totals", self.model.calls[-1][0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", help="Path to a local MLX model")
    parser.add_argument("--product-prompts", action="store_true", help="Include the standard standalone prompt blocks")
    options = parser.parse_args()
    result = unittest.TextTestRunner(verbosity=2).run(
        Acceptance("test_real_private_turns")
    )
    sys.exit(not result.wasSuccessful())
