from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from openagent_cli import main


class _Client:
    target_handle = "agent"

    def __init__(self, reply=None, delay=0.0):
        self.reply = reply or {"type": "response", "text": "done", "model": "m", "attachments": []}
        self.delay = delay
        self.sent = []
        self.request_ids = []
        self.cancelled = []
        self.disconnected = False

    async def send_message(self, text, session_id, *, request_id=None):
        self.sent.append((text, session_id))
        self.request_ids.append(request_id)
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.reply

    async def runtime_run(self, request_id, *, cancel=False):
        if cancel:
            self.cancelled.append(request_id)
        return {"run_id": request_id, "session_id": self.sent[-1][1],
                "status": "cancelled" if cancel else "running"}

    async def disconnect(self, *, exiting=False):
        self.disconnected = True
        self.exiting = exiting

    async def rest_request(self, method, path, data=None):
        self.requests = getattr(self, "requests", []) + [(method, path, data)]
        if path == "/api/providers":
            return 201, {"ok": True, "provider": {"id": 7}}
        if path == "/api/fail":
            return 400, {"error": "bad"}
        return 200, {"ok": True}


def _opener(client):
    async def open_gateway(network, password, agent, *, principal_handle=None, quiet):
        client.opened = (network, password, agent, principal_handle)
        client.opens = getattr(client, "opens", 0) + 1
        return client, object()
    return open_gateway


JOB = {"message": "Summarize the report", "setup": [
    {"method": "POST", "path": "/api/providers", "body": {"name": "local", "api_key": "sk-not-a-key"}},
    {"method": "POST", "path": "/api/models", "body": {"provider_id": "${0.provider.id}", "model": "m"}},
]}


class CLIAskTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()

    def _many(self, client, messages, *args):
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            return self.runner.invoke(main.cli, ["ask", "--messages-file", "-", *args],
                                      input=json.dumps(messages))

    def test_many_one_connection_fresh_ids(self):
        for opts in ([], ["--session", "continued"]):
            client = _Client(reply={"text": "first\nsecond"})
            result = self._many(client, ["one", "two"], *opts)
            self.assertEqual(result.exit_code, 0, result.output)
            lines = list(map(json.loads, result.output.splitlines()))
            self.assertEqual([x["text"] for x in lines], ["first\nsecond"] * 2)
            self.assertEqual([x["request_id"] for x in lines], client.request_ids)
            self.assertEqual(len(set(client.request_ids)), 2)
            self.assertEqual([x["session_id"] for x in lines], [s for _, s in client.sent])
            self.assertEqual(len({s for _, s in client.sent}), 1 if opts else 2)
            self.assertEqual(client.opens, 1)
            self.assertTrue(client.disconnected)

    def test_many_reject_invalid_before_first_send(self):
        for data, opts in (([], []), (["ok", " "], []), (["ok", 4], []),
                           (["ok"], ["--request-id", "01234567-89ab-cdef-0123-456789abcdef"]),
                           (["ok"], ["--message", "another"])):
            client = _Client()
            self.assertEqual(self._many(client, data, *opts).exit_code, 2)
            self.assertFalse(hasattr(client, "opens"))

    def test_many_stops_at_error(self):
        client = _Client(reply={"type": "error", "text": "failed"})
        result = self._many(client, ["one", "two"])
        self.assertEqual(result.exit_code, main.EXIT_SERVER)
        self.assertEqual(json.loads(result.output)["status"], "error")
        self.assertEqual(len(client.sent), 1)
        self.assertTrue(client.disconnected)

    def test_many_reconciles_exact_timeout_once(self):
        client = _Client(delay=3)
        result = self._many(client, ["one", "two"], "--timeout", "1")
        self.assertEqual(result.exit_code, main.EXIT_UNAVAILABLE)
        self.assertEqual(json.loads(result.output)["status"], "cancelled")
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.cancelled, client.request_ids)
        self.assertTrue(client.disconnected)

    def test_one_turn_json_from_stdin(self):
        client = _Client()
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(
                main.cli,
                ["ask", "--message-file", "-", "--session", "s-1", "--json"],
                input="Summarize the report",
                env={"OPENAGENT_CLI_PASSWORD": "from-env"},
            )
        self.assertEqual(result.exit_code, 0, result.output)
        payload = json.loads(result.output)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["text"], "done")
        self.assertEqual(payload["session_id"], "s-1")
        self.assertEqual(client.sent, [("Summarize the report", "s-1")])
        self.assertEqual(client.request_ids, [payload["request_id"]])
        self.assertEqual(client.opened[1], "from-env")
        self.assertTrue(client.disconnected)
        # The process ends after one turn: it does not wait for its node to drain.
        self.assertTrue(client.exiting)

    def test_error_reply_has_server_exit_code(self):
        client = _Client(reply={"type": "error", "text": "provider failed"})
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(main.cli, ["ask", "--message", "hi", "--json"])
        self.assertEqual(result.exit_code, main.EXIT_SERVER, result.output)
        self.assertEqual(json.loads(result.output)["status"], "error")

    def test_timeout_cancels_only_its_own_turn(self):
        client = _Client(delay=5)
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(
                main.cli, ["ask", "--message", "hi", "--session", "s-2", "--timeout", "1", "--json"],
            )
        self.assertEqual(result.exit_code, main.EXIT_UNAVAILABLE, result.output)
        payload = json.loads(result.output)
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(client.request_ids, [payload["request_id"]])
        self.assertEqual(client.cancelled, [payload["request_id"]])
        self.assertTrue(client.disconnected)

    def test_a_job_applies_its_setup_and_sends_the_turn_over_one_connection(self):
        client = _Client()
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(main.cli, ["ask", "--job-file", "-", "--session", "s-3", "--json"],
                                        input=json.dumps(JOB))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(client.opens, 1)
        self.assertEqual([(m, p) for m, p, _ in client.requests],
                         [("POST", "/api/providers"), ("POST", "/api/models")])
        self.assertEqual(client.requests[1][2], {"provider_id": 7, "model": "m"})
        self.assertEqual(client.sent, [("Summarize the report", "s-3")])
        self.assertEqual(json.loads(result.output)["status"], "completed")
        self.assertTrue(client.disconnected)

    def test_a_refused_setup_sends_no_message_and_reports_no_body(self):
        client = _Client()
        job = {"message": "hi", "setup": [
            {"method": "GET", "path": "/api/fail", "body": {"api_key": "sk-not-a-key"}},
            {"method": "GET", "path": "/api/models"}]}
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(main.cli, ["ask", "--job-file", "-", "--json"], input=json.dumps(job))
        self.assertEqual(result.exit_code, main.EXIT_INVALID_REQUEST, result.output)
        payload = json.loads(result.output)
        self.assertEqual(payload["status"], "setup_failed")
        self.assertEqual(payload["setup"], [{"method": "GET", "path": "/api/fail", "status": 400, "error": "bad"}])
        self.assertNotIn("sk-not-a-key", result.output)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(client.sent, [])
        self.assertTrue(client.disconnected)

    def test_a_job_that_did_not_reach_the_gateway_says_nothing_was_sent(self):
        async def unreachable(*_args, **_kwargs):
            raise ConnectionError("not listening yet")

        class Dropped(_Client):
            async def rest_request(self, method, path, data=None):
                raise ConnectionError("dropped")

        for opener, sent in ((unreachable, 0), (_opener(Dropped()), 1)):
            with patch.object(main, "_open_gateway_for_rest", new=opener):
                result = self.runner.invoke(main.cli, ["ask", "--job-file", "-", "--json"], input=json.dumps(JOB))
            self.assertEqual(result.exit_code, main.EXIT_NETWORK)
            error = json.loads(result.stderr)["error"]
            self.assertEqual((error["retryable"], error["requests_sent"]), (True, sent))

    def test_wait_gateway_reaches_the_connection_only_when_asked(self):
        client = _Client()
        seen = {}

        async def open_gateway(network, password, agent, *, principal_handle=None, quiet, **extra):
            seen.update(extra)
            return client, object()

        with patch.object(main, "_open_gateway_for_rest", new=open_gateway):
            self.runner.invoke(main.cli, ["ask", "--message", "hi", "--json"])
            self.assertEqual(seen, {})
            result = self.runner.invoke(main.cli, ["ask", "--message", "hi", "--wait-gateway", "30", "--json"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(seen, {"wait_seconds": 30.0})

    def test_the_wait_reaches_the_dial_of_the_gateway(self):
        waits = []

        class Dialing(_Client):
            async def connect(self, *, wait_seconds=0.0):
                waits.append(wait_seconds)

        async def from_network(**_kwargs):
            return Dialing()

        membership = type("Net", (), {"handle": "owner"})()
        store = type("Store", (), {"active_network": "home"})()
        with patch("openagent_cli.network.user_store.load", return_value=store), \
                patch("openagent_cli.network.user_store.find", return_value=membership), \
                patch("openagent_cli.client.GatewayClient.from_network", new=from_network):
            for args in (["ask", "--message", "hi", "--json"],
                         ["ask", "--message", "hi", "--wait-gateway", "12", "--json"]):
                result = self.runner.invoke(main.cli, args)
                self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(waits, [0.0, 12.0])

    def test_a_refused_setup_without_json_names_the_step(self):
        client = _Client()
        job = {"message": "hi", "setup": [{"method": "GET", "path": "/api/fail"}]}
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(main.cli, ["ask", "--job-file", "-"], input=json.dumps(job))
        self.assertEqual(result.exit_code, main.EXIT_INVALID_REQUEST)
        self.assertIn("GET /api/fail answered 400", result.output)
        self.assertEqual(client.sent, [])

    def test_a_malformed_job_is_refused_before_anything_is_opened(self):
        async def never(*_args, **_kwargs):
            raise AssertionError("the gateway must not be opened")

        bad = ("not json", json.dumps(["hi"]), json.dumps({"setup": []}), json.dumps({"message": " "}),
               json.dumps({"message": "hi", "setup": [{"method": "GET", "path": "/etc/passwd"}]}),
               json.dumps({"message": "hi", "setup": [{"method": "TRACE", "path": "/api/models"}]}),
               json.dumps({"message": "hi", "setup": {"method": "GET"}}),
               json.dumps({"message": "hi", "setup": {}}), json.dumps({"message": "hi", "setup": ""}),
               json.dumps({"message": "hi", "set-up": []}))
        with patch.object(main, "_open_gateway_for_rest", new=never):
            for text in bad:
                result = self.runner.invoke(main.cli, ["ask", "--job-file", "-"], input=text)
                self.assertEqual(result.exit_code, 2, text)
            result = self.runner.invoke(main.cli, ["ask", "--job-file", "-", "--message", "hi"], input=json.dumps(JOB))
            self.assertEqual(result.exit_code, 2)

    def test_requires_exactly_one_message_source(self):
        result = self.runner.invoke(main.cli, ["ask"])
        self.assertEqual(result.exit_code, 2)
        result = self.runner.invoke(main.cli, ["ask", "--message", "  "])
        self.assertEqual(result.exit_code, 2)

    def test_connect_without_repl_reports_join_failure(self):
        async def failed(**kwargs):
            self.assertFalse(kwargs["interactive"])
            return False
        with patch.object(main, "_run_connect", new=failed):
            result = self.runner.invoke(
                main.cli, ["connect", "oa1invalid", "--no-interactive"],
                env={"OPENAGENT_CLI_PASSWORD": "secret"},
            )
        self.assertEqual(result.exit_code, main.EXIT_AUTH, result.output)

    def test_request_batch_reuses_previous_response(self):
        client = _Client()
        steps = [
            {"method": "POST", "path": "/api/providers", "body": {"name": "local"}},
            {"method": "post", "path": "/api/models", "body": {"provider_id": "${0.provider.id}", "model": "m"}},
        ]
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(main.cli, ["request", "--batch-file", "-"], input=json.dumps(steps))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(client.requests[1], ("post", "/api/models", {"provider_id": 7, "model": "m"}))
        self.assertEqual([r["status"] for r in json.loads(result.output)["results"]], [201, 200])

    def test_request_stops_at_first_http_error(self):
        client = _Client()
        steps = [{"method": "GET", "path": "/api/fail"}, {"method": "GET", "path": "/api/models"}]
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = self.runner.invoke(main.cli, ["request", "--batch-file", "-"], input=json.dumps(steps))
        self.assertEqual(result.exit_code, main.EXIT_INVALID_REQUEST, result.output)
        self.assertEqual(len(client.requests), 1)

    def test_a_lost_connection_reports_how_many_requests_were_sent(self):
        async def unreachable(*_args, **_kwargs):
            raise ConnectionError("not listening yet")

        class Dropped(_Client):
            async def rest_request(self, method, path, data=None):
                raise ConnectionError("dropped")

        steps = json.dumps([{"method": "POST", "path": "/api/providers"}])
        for opener, sent in ((unreachable, 0), (_opener(Dropped()), 1)):
            with patch.object(main, "_open_gateway_for_rest", new=opener):
                result = self.runner.invoke(main.cli, ["request", "--batch-file", "-"], input=steps)
            self.assertEqual(result.exit_code, main.EXIT_NETWORK)
            self.assertEqual(json.loads(result.stderr)["error"]["requests_sent"], sent)

    def test_a_refusal_is_not_reported_as_worth_trying_again(self):
        async def not_joined(*_args, **_kwargs):
            return None, None

        async def refused(*_args, **_kwargs):
            raise PermissionError("Gateway authentication failed")

        steps = json.dumps([{"method": "POST", "path": "/api/providers"}])
        for opener, code in ((not_joined, main.EXIT_NETWORK), (refused, main.EXIT_AUTH)):
            with patch.object(main, "_open_gateway_for_rest", new=opener):
                result = self.runner.invoke(main.cli, ["request", "--batch-file", "-"], input=steps)
            self.assertEqual(result.exit_code, code)
            error = json.loads(result.stderr)["error"]
            self.assertEqual((error["retryable"], error["requests_sent"]), (False, 0))

    def test_request_rejects_paths_outside_the_api(self):
        result = self.runner.invoke(main.cli, ["request", "GET", "/etc/passwd"])
        self.assertEqual(result.exit_code, 2)


class InteractiveBatchTests(unittest.TestCase):
    def test_streaming_and_invalid_input(self):
        for opts in ([], ["--session", "continued"]):
            client = _Client(reply={"text": "a\nb"})
            with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
                result = CliRunner().invoke(main.cli, ["ask", "--messages-jsonl", *opts],
                                            input='"one"\n"two"\n')
            self.assertEqual(result.exit_code, 0, result.output)
            lines = list(map(json.loads, result.output.splitlines()))
            self.assertEqual([x["text"] for x in lines], ["a\nb"] * 2)
            self.assertEqual(len(set(client.request_ids)), 2)
            self.assertEqual(len({s for _, s in client.sent}), 1 if opts else 2)
            self.assertEqual(client.opens, 1)
            self.assertTrue(client.disconnected)

    def test_bad_line_stops_without_replay(self):
        client = _Client(reply={"text": "ok"})
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = CliRunner().invoke(main.cli, ["ask", "--messages-jsonl"],
                                        input='"one"\nprivate-invalid\n"two"\n')
        self.assertEqual(result.exit_code, 2)
        self.assertNotIn("private-invalid", result.output)
        self.assertEqual(len(client.sent), 1)
        self.assertTrue(client.disconnected)

    def test_bad_first_line_never_opens_connection(self):
        for text in ('{}', 'null', '""', '"  "', '"x"' + ' ' * 1048574, '"\\ud800"'):
            with patch.object(main, "_open_gateway_for_rest") as dial:
                result = CliRunner().invoke(main.cli, ["ask", "--messages-jsonl"], input=text)
                self.assertEqual(result.exit_code, 2)
                dial.assert_not_called()

    def test_failure_does_not_send_next_line(self):
        client = _Client(reply={"type": "error", "text": "failed"})
        with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
            result = CliRunner().invoke(main.cli, ["ask", "--messages-jsonl"], input='"a"\n"b"\n')
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(len(client.sent), 1)
        self.assertTrue(client.disconnected)


if __name__ == "__main__":
    unittest.main()


class PreconnectedAskTests(unittest.TestCase):
    def test_ready_before_first_message_and_clean_eof(self):
        for text, count in (("", 0), ('"first"\n"second"\n', 2)):
            client = _Client()
            with patch.object(main, "_open_gateway_for_rest", new=_opener(client)):
                result = CliRunner().invoke(main.cli, ["ask", "--messages-jsonl", "--preconnect"], input=text)
            self.assertEqual(result.exit_code, 0, result.output)
            rows = list(map(json.loads, result.output.splitlines()))
            self.assertEqual(rows[0], {"type": "ready"})
            self.assertEqual(len(rows), count + 1)
            self.assertEqual(len(set(client.request_ids)), count)
            self.assertTrue(client.disconnected)

    def test_only_streams_preconnect(self):
        result = CliRunner().invoke(main.cli, ["ask", "--preconnect", "--message", "ignored"])
        self.assertEqual(result.exit_code, 2)
