"""The server pays the first turn's one-time costs after start, before the voice downloads."""
import asyncio
import sys
import types
import unittest
from unittest.mock import patch

from openagent_server.bootstrap import start_turn_warmup, start_voice_warmups


class FirstTurnWarmupTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_engine_warm_up_runs_once_for_the_agent(self):
        seen = []

        async def warm(agent):
            seen.append(agent)
            return {}

        engine = types.ModuleType("openagent_core.warmup")
        engine.warm_first_turn = warm
        with patch.dict(sys.modules, {"openagent_core.warmup": engine}):
            tasks = start_turn_warmup("agent", {})
            await asyncio.gather(*tasks)
        self.assertEqual(seen, ["agent"])
        self.assertEqual([task.get_name() for task in tasks], ["product-first-turn-warmup"])

    async def test_configuration_and_the_disposable_fixture_turn_it_off(self):
        self.assertEqual(start_turn_warmup("agent", {"warmup": {"first_turn": False}}), set())
        self.assertEqual(start_turn_warmup("agent", {"_local_e2e": True}), set())

    async def test_an_engine_without_the_warm_up_and_a_failing_one_are_left_alone(self):
        with patch.dict(sys.modules, {"openagent_core.warmup": None}):
            await asyncio.gather(*start_turn_warmup("agent", {}))

        async def broken(_agent):
            raise RuntimeError("tokenizer cache unreadable")

        engine = types.ModuleType("openagent_core.warmup")
        engine.warm_first_turn = broken
        with patch.dict(sys.modules, {"openagent_core.warmup": engine}):
            await asyncio.gather(*start_turn_warmup("agent", {}))

    async def test_voice_models_load_after_the_first_turn_warm_up(self):
        order, release = [], asyncio.Event()

        async def earlier():
            await release.wait()
            order.append("turn")

        def imported(name):
            if name == "faster_whisper":
                raise ImportError(name)
            order.append(name)
            return types.SimpleNamespace(_load_local_model=loaded, is_available=lambda: False)

        async def loaded():
            return None

        turn = {asyncio.create_task(earlier())}
        with patch("openagent_server.bootstrap.importlib.import_module", imported):
            voice = start_voice_warmups({}, after=turn)
            await asyncio.sleep(0.05)
            self.assertEqual(order, [])
            release.set()
            await asyncio.gather(*turn, *voice)
        self.assertEqual(order[0], "turn")
        self.assertIn("openagent_core.voice.voice", order)


if __name__ == "__main__":
    unittest.main()
