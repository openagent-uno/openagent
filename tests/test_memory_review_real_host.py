"""A memory review on the real agent, behind the real facade, runtime, gateway and server stop."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from openagent_core import capabilities
from openagent_core import runtime as rt
from openagent_core.core import review_run
from openagent_core.core.agent import Agent
from openagent_core.core.execution_origin import TrustedIngressIdentity
from openagent_core.core.on_behalf_context import current_on_behalf_identity
from openagent_core.core.tool_scope import current_tool_allowlist
from openagent_core.learning import memory_review
from openagent_core.memory.db import MemoryDB
from openagent_core.models import catalog, dispatcher
from openagent_core.models.native_provider import NativeProvider
from openagent_core.models.providers.base import Model
from openagent_core.models.providers.response import ModelResponse as ProviderResponse
from openagent_core.stream.events import TextFinal, TurnComplete, now_ms
from openagent_core.stream.session import StreamSession
from openagent_server.gateway.server import Gateway, _StreamHolder
from openagent_server.runtime_service import NativeRuntimeService, RuntimeAgentFacade
from openagent_server.server import AgentServer

CATALOG = [{"name": "openai", "framework": "api-based", "enabled": True,
            "models": [{"model": "fixture", "enabled": True}]}]
MISSION = "You are the memory review of a conversation."
DEVICE = "device-alice"


class Provider(Model):
    """A scripted model: it answers a turn, and says ``saved`` to a review."""

    requests: list
    hold: asyncio.Event | None = None
    hold_turn: asyncio.Event | None = None
    reviewing: asyncio.Event
    answering: asyncio.Event

    def invoke(self, *args, **kwargs):
        raise AssertionError("Unexpected synchronous inference")

    def invoke_stream(self, *args, **kwargs):
        raise AssertionError("Unexpected synchronous stream")

    async def ainvoke(self, *args, **kwargs):
        texts = [str(m.content) for m in kwargs["messages"]]
        review = any(MISSION in text for text in texts)
        run = review_run.current.get()
        context = rt.current_execution_context()
        self.requests.append({
            "texts": texts, "review": review, "tools": current_tool_allowlist(),
            "denied": capabilities._denied_tools.get(),
            "caps": (run.max_requests, run.max_output_tokens) if run else None,
            "identity": getattr(current_on_behalf_identity(), "handle", None),
            "initiator": getattr(context, "initiator", None),
            "authority": getattr(context, "authority", None),
            "parent_run": getattr(context, "parent_run_id", None),
            "hosted": rt.current_runtime() is not None,
        })
        if review:
            self.reviewing.set()
            if self.hold is not None:
                await self.hold.wait()
            return ProviderResponse(role="assistant", content="saved")
        self.answering.set()
        if self.hold_turn is not None:
            await self.hold_turn.wait()
        return ProviderResponse(role="assistant", content="The answer.")

    async def ainvoke_stream(self, *args, **kwargs):
        yield await self.ainvoke(*args, **kwargs)

    def _parse_provider_response(self, response, **kwargs):
        return response

    def _parse_provider_response_delta(self, response):
        return response


class Host:
    """What a server process holds: the agent, the runtime in front of it, the gateway and the server."""

    def __init__(self, directory, monkeypatch, review):
        self.provider = Provider(id="fixture", provider="openai")
        self.provider.requests = []
        self.provider.reviewing, self.provider.answering = asyncio.Event(), asyncio.Event()
        monkeypatch.setattr(catalog, "_maybe_prime_openrouter_cache", lambda: None)
        monkeypatch.setattr(NativeProvider, "_build_runtime_model", lambda _self: self.provider)
        monkeypatch.setattr(Agent, "_active_module_ids", lambda _self: frozenset(("vault",)))
        self.events = []
        monkeypatch.setattr(memory_review, "elog",
                            lambda name, **fields: self.events.append((name, fields)))
        self.path = str(directory / "state.sqlite")
        self.config = {"_local_e2e": True, "memory": {"vault_reminder": {
            "review_idle_seconds": 0, **review}}}
        self.authorized = True
        self.seen, self.readers, self.sessions = [], [], []

    async def start(self):
        self.db = MemoryDB(self.path)
        await self.db.connect()
        # As on a server: the store knows the network its device certificates name.
        await self.db._conn.execute(
            "INSERT OR REPLACE INTO network (singleton, role, network_id, created_at) "
            "VALUES (1, 'coordinator', 'network', 0)")
        await self.db._conn.commit()
        model = dispatcher.ModelDispatcher(CATALOG)
        model.set_db(self.db)
        self.agent = Agent(name="test-agent", model=model, memory=self.db, config=self.config,
                           owns_memory=False)
        self.gateway = Gateway(self.agent, SimpleNamespace(auth_state=None))

        async def still_authorized(_request, _certificate):
            return self.authorized

        self.gateway._request_device_still_authorized = still_authorized
        self.service = self.gateway.runtime_service = NativeRuntimeService(self.gateway, self.agent)
        await self.service.start()
        # The runtime gave the agent its tool pool; no tool server is connected here.
        self.agent._initialized = True
        # What ``Gateway.start`` does: every session reasons through the facade.
        self.gateway.agent = self.facade = self.service.facade
        assert type(self.facade) is RuntimeAgentFacade and self.facade is not self.agent
        self.server = AgentServer(self.agent, self.config)
        self.server._gateway = self.gateway
        self.server._stop_event = asyncio.Event()

        class Request(dict):
            app = {"gateway": self.gateway}

        self.identity = await self.service.authorizer.bind_request(Request(
            device_cert=SimpleNamespace(network_id="network", handle="alice",
                                        device_pubkey_hex=DEVICE, capabilities=()),
            network_id="network", user_handle="alice", client_id=DEVICE,
            auth_kind="device_cert", device_auth_epoch=1))
        return self

    async def close(self):
        for reader in self.readers:
            reader.cancel()
        for session in self.sessions:
            await session.close()
        await memory_review.drain(self.db, 0)
        service = getattr(self, "service", None)
        if service is not None:
            await service.close()
        await self.db.close()

    async def open(self, session_id="session"):
        async def none(_db):
            return None

        session = StreamSession(self.facade, client_id=DEVICE, session_id=session_id, handle="alice",
                                on_behalf_identity=self.identity, coalesce_window_ms=0)
        await session.start(stt_factory=none, tts_factory=none)

        async def read():
            while True:
                self.seen.append(await session.outbound.get())

        self.readers.append(asyncio.create_task(read()))
        self.sessions.append(session)
        # The gateway holds its open sessions like this; the channel closes the session.
        self.gateway._stream_sessions[(DEVICE, session_id)] = _StreamHolder(
            session=session, channel=SimpleNamespace(close=session.close))
        return session

    async def send(self, session, text, *, epoch=1):
        await session.push_in(
            TextFinal(session_id=session.session_id, seq=now_ms(), ts_ms=now_ms(), text=text,
                      source="user_typed"),
            ingress_identity=TrustedIngressIdentity(device_id=DEVICE, connection_id="c%d" % epoch,
                                                    auth_epoch=epoch))

    async def say(self, session, text, *, epoch=1):
        done = sum(isinstance(e, TurnComplete) for e in self.seen) + 1
        await self.send(session, text, epoch=epoch)
        await self.turn_over(session, done)

    async def turn_over(self, session, done):
        async with asyncio.timeout(10):
            while sum(isinstance(e, TurnComplete) for e in self.seen) < done:
                await asyncio.sleep(.01)
            while session._current_turn is not None and not session._current_turn.done():
                await asyncio.sleep(.01)

    @property
    def waiting(self):
        return memory_review.pending_reviews(self.db)

    @property
    def reviews(self):
        return [r for r in self.provider.requests if r["review"]]

    def logged(self, name):
        return [fields for event, fields in self.events if event == name]

    async def ends(self, session_id="session"):
        events = await self.db.list_session_events(session_id, limit=100)
        return [e["data"] for e in events if e["type"] == "turn/end"]

    async def position(self, session_id="session"):
        key = (await self.ends(session_id))[0]["memory_review"]
        return await memory_review.reviewed_seq(self.db, session_id, key) or 0


@asynccontextmanager
async def host(tmp_path, monkeypatch, **review):
    h = Host(tmp_path, monkeypatch, review)
    try:
        await h.start()
        yield h
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_the_host_admits_a_review_as_a_bounded_run_of_the_same_principal(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch) as h:
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        async with asyncio.timeout(10):
            while h.waiting or not h.reviews:
                await asyncio.sleep(.02)
        turn, review = [r for r in h.provider.requests if not r["review"]][0], h.reviews[0]
        # The review went through the host's admission, as a run of its own of the same user.
        assert review["hosted"] and review["identity"] == "alice"
        assert review["initiator"] == turn["initiator"] == review["authority"]
        assert review["parent_run"] is None
        # What bounds it travelled with it: the tool families, the caps, the refused tools.
        assert review["tools"] == frozenset({"vault", "vault_gate"})
        assert review["caps"] == (memory_review.REVIEW_MAX_REQUESTS, memory_review.REVIEW_MAX_OUTPUT_TOKENS)
        assert set(memory_review.REVIEW_DENIED_TOOLS) <= set(review["denied"])
        assert turn["tools"] is None and turn["caps"] is None and not turn["denied"]
        assert "My dog is called Otto" in review["texts"][-1]
        assert await h.position() > 0
        # Its session is no conversation of its own, and is gone when it ends.
        assert await h.db.list_descendant_sessions("session") == []


@pytest.mark.asyncio
async def test_a_review_of_a_device_that_lost_its_authorization_is_refused_by_the_host(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_idle_seconds=0.4) as h:
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        assert h.waiting
        # After the answer, before the review starts.
        h.authorized = False
        async with asyncio.timeout(10):
            while not h.logged("memory_review.failed"):
                await asyncio.sleep(.02)
        assert not h.reviews and await h.position() == 0
        await memory_review.drain(h.db, 0)


@pytest.mark.asyncio
async def test_a_stop_lets_the_review_of_a_session_behind_the_facade_finish_saving(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_stop_grace_seconds=3.0) as h:
        h.provider.hold = asyncio.Event()
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        loop = asyncio.get_running_loop()
        loop.call_later(.4, h.provider.hold.set)
        started = loop.time()
        await h.server._finish_conversations()
        waited = loop.time() - started
        # The stop waited for the save, and no longer than it took.
        assert .3 < waited < 2.5
        assert session._closed and not h.gateway._stream_sessions
        assert h.logged("memory_review.drain") == [
            {"reviews": 1, "grace_seconds": 3.0, "start_waiting": False}]
        assert not h.waiting and await h.position() > 0
        assert h.logged("memory_review.done")[-1]["outcome"] == "reviewed"


@pytest.mark.asyncio
async def test_a_whole_server_stop_drains_the_review_once_before_anything_it_uses_closes(tmp_path, monkeypatch):
    closing = []
    real = Agent._shutdown_connections

    async def connections(self):
        closing.append((len(memory_review.pending_reviews(self._db)), await h.position()))
        await real(self)

    monkeypatch.setattr(Agent, "_shutdown_connections", connections)
    async with host(tmp_path, monkeypatch, review_stop_grace_seconds=3.0) as h:
        h.provider.hold = asyncio.Event()
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        asyncio.get_running_loop().call_later(.4, h.provider.hold.set)
        await asyncio.wait_for(h.server.stop(), 30)
        # The review had saved and was gone before the agent closed its connections.
        assert len(closing) == 1 and closing[0][0] == 0 and closing[0][1] > 0
        assert [e["reviews"] for e in h.logged("memory_review.drain")] == [1]


@pytest.mark.asyncio
async def test_a_stop_cancels_the_review_that_outlasts_its_grace_and_none_starts_after(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_stop_grace_seconds=0.3) as h:
        h.provider.hold = asyncio.Event()
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        running = next(iter(h.waiting.values())).task
        loop = asyncio.get_running_loop()
        started = loop.time()
        await h.server._finish_conversations()
        waited = loop.time() - started
        assert .25 < waited < 2.5
        assert running.done() and not h.waiting
        assert h.logged("memory_review.drain")[0]["reviews"] == 1 and h.logged("memory_review.stopped")
        # The turn stays open in the journal.
        assert await h.position() == 0
        # The gateway is still up: a turn that ends now schedules no review.
        h.provider.hold = None
        late = await h.open("late")
        await h.say(late, "And the cat is called Mia")
        await asyncio.sleep(.2)
        assert not h.waiting and len(h.reviews) == 1
        assert h.logged("memory_review.not_scheduled")[-1]["error_type"] == "stopping"
        assert (await h.ends("late"))[-1].get("memory_review")


@pytest.mark.asyncio
async def test_closing_the_agent_alone_also_ends_the_review_of_a_facade_session(tmp_path, monkeypatch):
    closed = []

    async def connections(self):
        closed.append(len(memory_review.pending_reviews(self._db)))

    monkeypatch.setattr(Agent, "_shutdown_connections", connections)
    async with host(tmp_path, monkeypatch, review_stop_grace_seconds=0.3) as h:
        h.provider.hold = asyncio.Event()
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        running = next(iter(h.waiting.values())).task
        await h.agent.shutdown()
        assert closed == [0] and running.done()


@pytest.mark.asyncio
async def test_a_revoked_device_loses_the_review_of_a_conversation_whose_session_is_closed(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_idle_seconds=600) as h:
        session = await h.open()
        await h.say(session, "The safe code is 4411")
        await h.gateway.close_stream_sessions()
        assert session._closed and len(h.waiting) == 1
        # No session of the gateway holds that conversation any more.
        await h.gateway._close_device_connections(DEVICE, revocation_epoch=2)
        assert not h.waiting and h.logged("memory_review.revoked")
        # A turn under the old authorization is left to no review on a new session either.
        again = await h.open("again")
        await h.say(again, "And the alarm code is 9922")
        assert not h.waiting and not h.reviews
        assert not (await h.ends("again"))[-1].get("memory_review")
        # The device authorized again is reviewed as before.
        renewed = await h.open("renewed")
        await h.say(renewed, "The office is in Turin", epoch=2)
        assert [slot[0] for slot in h.waiting] == ["renewed"]


@pytest.mark.asyncio
async def test_a_device_revoked_while_its_turn_runs_is_reviewed_for_no_turn(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_idle_seconds=600) as h:
        session = await h.open()
        await h.say(session, "The safe code is 4411")
        assert len(h.waiting) == 1
        h.provider.hold_turn = asyncio.Event()
        h.provider.answering.clear()
        await h.send(session, "And the alarm code is 9922")
        await asyncio.wait_for(h.provider.answering.wait(), 10)
        await h.gateway._close_device_connections(DEVICE, revocation_epoch=2)
        h.provider.hold_turn.set()
        async with asyncio.timeout(10):
            while len(await h.ends()) < 2:
                await asyncio.sleep(.02)
        await asyncio.sleep(.1)
        assert [bool(end.get("memory_review")) for end in await h.ends()] == [True, False]
        assert not h.waiting and not h.reviews
