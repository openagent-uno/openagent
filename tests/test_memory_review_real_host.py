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
PUBKEY = bytes(range(32))
DEVICE = PUBKEY.hex()


class Provider(Model):
    """A scripted model: it answers a turn, and says ``saved`` to a review."""

    requests: list
    hold: asyncio.Event | None = None
    hold_turn: asyncio.Event | None = None
    reviewing: asyncio.Event
    answering: asyncio.Event
    swallows = False            # goes on and finishes after it was cancelled
    lingers = 0.0
    lingered: asyncio.Event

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
            "only": capabilities._only_tools.get(),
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
                try:
                    await self.hold.wait()
                except asyncio.CancelledError:
                    if not self.swallows:
                        raise
                    # It goes on for this long, whatever is cancelled meanwhile.
                    until = asyncio.get_running_loop().time() + self.lingers
                    while asyncio.get_running_loop().time() < until and not self.lingered.is_set():
                        try:
                            await asyncio.sleep(.05)
                        except asyncio.CancelledError:
                            pass
                    self.lingered.set()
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

    def __init__(self, directory, monkeypatch, review, roster=None):
        self.provider = Provider(id="fixture", provider="openai")
        self.provider.requests = []
        self.provider.reviewing, self.provider.answering = asyncio.Event(), asyncio.Event()
        self.provider.lingered = asyncio.Event()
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
        # ``active``, ``inactive`` or ``down``: with one of them the gateway
        # asks the real authorization state of a network, over this roster.
        self.roster = roster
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
        self.auth = None
        if self.roster is not None:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from openagent_identity.auth.middleware import NetworkAuthState

            async def lookup(_key):
                if self.roster == "down":
                    raise ConnectionError("the coordinator cannot be reached")
                return SimpleNamespace(status=self.roster)

            self.auth = NetworkAuthState(coordinator_pubkey=Ed25519PrivateKey.generate().public_key(),
                                         network_id="network", device_lookup=lookup)
        self.gateway = Gateway(self.agent, SimpleNamespace(auth_state=self.auth))
        # What ``Gateway.start`` does: the session rows are written to the agent's store.
        self.gateway.sessions.set_db(self.db)
        if self.auth is None:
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

        self.identity = await self.bind(1 if self.auth is None else self.epoch)
        return self

    @property
    def epoch(self):
        """The epoch the host counts for the device now."""
        return self.auth.device_epoch(PUBKEY)

    async def bind(self, epoch):
        """What the middleware does for a verified request of the device at this epoch."""
        gateway = self.gateway

        class Request(dict):
            app = {"gateway": gateway}

        self.request = Request(
            device_cert=SimpleNamespace(network_id="network", handle="alice", device_pubkey=PUBKEY,
                                        device_pubkey_hex=DEVICE, capabilities=()),
            network_id="network", user_handle="alice", client_id=DEVICE,
            auth_kind="device_cert", device_auth_epoch=epoch)
        return await self.service.authorizer.bind_request(self.request)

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

        if session_id is None:
            # A conversation as the gateway creates one: its row names the owner.
            session_id = self.gateway.sessions.create_session(DEVICE, handle="alice")
            await self.gateway.sessions.ensure_session_persisted(session_id, DEVICE, handle="alice")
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

    async def send(self, session, text, *, epoch=None):
        if epoch is None:
            epoch = 1 if self.auth is None else self.epoch
        await session.push_in(
            TextFinal(session_id=session.session_id, seq=now_ms(), ts_ms=now_ms(), text=text,
                      source="user_typed"),
            ingress_identity=TrustedIngressIdentity(device_id=DEVICE, connection_id="c%d" % epoch,
                                                    auth_epoch=epoch))

    async def say(self, session, text, *, epoch=None):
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

    async def settled(self, count):
        """Wait until the model has seen this many review requests and none is left."""
        async with asyncio.timeout(10):
            while len(self.reviews) < count or self.waiting:
                await asyncio.sleep(.02)

    async def barriers(self):
        return list(await (await self.db._conn.execute(
            "SELECT device, barrier_ms FROM memory_review_barriers")).fetchall())

    def read(self):
        """Everything the reviews were given to read."""
        return "\n".join(review["texts"][-1] for review in self.reviews)


@asynccontextmanager
async def host(tmp_path, monkeypatch, roster=None, **review):
    h = Host(tmp_path, monkeypatch, review, roster)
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
        # What bounds it travelled with it: the tool families, the caps, the tools it may call.
        assert review["tools"] == frozenset({"vault", "vault_gate"})
        assert review["caps"] == (memory_review.REVIEW_MAX_REQUESTS, memory_review.REVIEW_MAX_OUTPUT_TOKENS)
        assert review["only"] == memory_review.REVIEW_TOOLS
        assert turn["tools"] is None and turn["caps"] is None and turn["only"] is None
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


# ── a device that went away, and one whose access was withdrawn ─────


async def closed_for(h):
    """Wait until the gateway has closed what the device had open."""
    async with asyncio.timeout(10):
        while h.gateway.capabilities.device_block_epoch(DEVICE) < h.epoch:
            await asyncio.sleep(.01)
    await asyncio.sleep(.05)


@pytest.mark.asyncio
async def test_a_roster_that_cannot_be_read_closes_the_device_and_keeps_its_review(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, roster="active", review_idle_seconds=0.6) as h:
        session = await h.open()
        await h.say(session, "My dentist is Dr. Rossi")
        key, = h.waiting
        # The coordinator cannot be reached when the device's next request is checked.
        h.roster = "down"
        assert await h.gateway._request_device_still_authorized(h.request, h.request["device_cert"]) is False
        await closed_for(h)
        assert h.epoch == 1 and not h.auth.device_denied_since(PUBKEY, 0)
        # Its transports are closed; its review is not dropped, and nothing was withdrawn.
        assert list(h.waiting) == [key] and not h.logged("memory_review.revoked")
        assert await h.barriers() == []
        # The review starts while the device is away: the host admits no run
        # for an authorization that is not current, and the turn stays open.
        async with asyncio.timeout(10):
            while not h.logged("memory_review.failed"):
                await asyncio.sleep(.02)
        assert not h.reviews and await h.position() == 0
        # The coordinator is back and the device connects again, at the next epoch.
        h.roster = "active"
        h.identity = await h.bind(h.epoch)
        again = await h.open()
        await h.say(again, "And my doctor is Dr. Bianchi")
        await h.settled(1)
        assert "Dr. Rossi" in h.read() and "Dr. Bianchi" in h.read()
        assert {end["memory_review"] for end in await h.ends()} == {key[1]}
        assert await h.position() == [e["seq"] for e in await h.db.list_session_events("session", limit=100)
                                      if e["type"] == "turn/end"][-1]


@pytest.mark.asyncio
async def test_a_turn_left_open_is_found_after_a_restart_whatever_epoch_the_device_has(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, roster="active") as h:
        # The device had been disconnected once in this process: its epoch is 1.
        h.auth.disconnect(PUBKEY, denied=False)
        await closed_for(h)
        h.identity = await h.bind(h.epoch)
        h.provider.hold = asyncio.Event()
        session = await h.open()
        await h.say(session, "My dentist is Dr. Rossi")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        assert h.epoch == 1 and await h.position() == 0
        # The process stops with the review in the middle.
    async with host(tmp_path, monkeypatch, roster="active") as h:
        assert h.epoch == 0 and not h.waiting
        session = await h.open()
        await h.say(session, "And my doctor is Dr. Bianchi")
        await h.settled(1)
        assert "Dr. Rossi" in h.read() and "Dr. Bianchi" in h.read()
        assert len({end["memory_review"] for end in await h.ends()}) == 1


@pytest.mark.asyncio
async def test_what_a_refused_device_wrote_is_read_by_no_review_also_after_a_restart(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, roster="active", review_idle_seconds=600) as h:
        session = await h.open()
        await h.say(session, "The safe code is 4411")
        assert len(h.waiting) == 1
        # The roster answers, and the device is no longer an active member.
        h.roster = "inactive"
        assert await h.gateway._request_device_still_authorized(h.request, h.request["device_cert"]) is False
        await closed_for(h)
        assert h.auth.device_denied_since(PUBKEY, 0)
        async with asyncio.timeout(10):
            while h.waiting:
                await asyncio.sleep(.02)
        assert h.logged("memory_review.revoked") and len(await h.barriers()) >= 1
        assert all(DEVICE not in tag and "alice" not in tag for tag, _ in await h.barriers())
    # The member is active again, and the process was restarted in between.
    async with host(tmp_path, monkeypatch, roster="active") as h:
        session = await h.open()
        await h.say(session, "The office is in Turin")
        await h.settled(1)
        assert "office is in Turin" in h.read() and "4411" not in h.read()
        later = await h.open(None)
        await h.say(later, "And the car is a Panda")
        await h.settled(2)
        assert "4411" not in h.read()


@pytest.mark.asyncio
async def test_a_hard_revocation_reaches_the_reviews_through_the_gateways_listener(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, roster="active", review_idle_seconds=600) as h:
        session = await h.open()
        await h.say(session, "The safe code is 4411")
        await h.gateway.close_stream_sessions()
        assert len(h.waiting) == 1
        h.auth.revoke(PUBKEY)
        async with asyncio.timeout(10):
            while h.waiting:
                await asyncio.sleep(.02)
        assert h.logged("memory_review.revoked") and await h.barriers()


@pytest.mark.asyncio
async def test_the_core_in_use_is_asked_to_keep_reviews_only_when_it_can(tmp_path, monkeypatch):
    calls = []

    class Old:
        """A session of a Core that knows no memory review."""

        async def revoke_ingress_device(self, device_id, *, revocation_epoch=None):
            calls.append(("old", revocation_epoch))

    class New:
        async def revoke_ingress_device(self, device_id, *, revocation_epoch=None, withdrawn=True):
            calls.append(("new", revocation_epoch, withdrawn))

    async with host(tmp_path, monkeypatch, review_idle_seconds=600) as h:
        reviews = []

        async def revoke_memory_reviews(device_id, revocation_epoch=None):
            reviews.append((device_id, revocation_epoch))

        monkeypatch.setattr(h.agent, "revoke_memory_reviews", revoke_memory_reviews, raising=False)
        for name, session in (("old", Old()), ("new", New())):
            h.gateway._stream_sessions[(DEVICE, name)] = _StreamHolder(
                session=session, channel=SimpleNamespace(close=None))
        await h.gateway._close_device_connections(DEVICE, revocation_epoch=3, denied=False)
        assert sorted(calls) == [("new", 3, False), ("old", 3)] and not reviews
        calls.clear()
        await h.gateway._close_device_connections(DEVICE, revocation_epoch=4)
        assert sorted(calls) == [("new", 4, True), ("old", 4)] and reviews == [(DEVICE, 4)]
        for name in ("old", "new"):
            del h.gateway._stream_sessions[(DEVICE, name)]


# ── the look for open turns, on conversations the gateway created ───


@pytest.mark.asyncio
async def test_the_next_turn_finds_the_open_turns_of_conversations_the_gateway_created(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_idle_seconds=600) as h:
        first, second = await h.open(None), await h.open(None)
        await h.say(first, "My dentist is Dr. Rossi")
        await h.say(second, "My doctor is Dr. Bianchi")
        assert len(h.waiting) == 2
        rows = await h.db.list_all_sessions("alice", limit=10)
        assert {row["session_id"] for row in rows} == {first.session_id, second.session_id}
        # The process stops: neither review ran.
    async with host(tmp_path, monkeypatch) as h:
        assert not h.waiting
        third = await h.open(None)
        await h.say(third, "My car is a Panda")
        await h.settled(3)
        assert h.logged("memory_review.sweep") == [{"session_id": third.session_id, "found": 2}]
        for text in ("Dr. Rossi", "Dr. Bianchi", "a Panda"):
            assert h.read().count(text) == 1


@pytest.mark.asyncio
async def test_a_conversation_whose_row_names_no_owner_is_reached_by_its_own_next_turn_only(
        tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_idle_seconds=600) as h:
        # A session the harness opened without the gateway's session store.
        await h.say(await h.open("bare"), "My dentist is Dr. Rossi")
        assert len(h.waiting) == 1
    async with host(tmp_path, monkeypatch) as h:
        await h.say(await h.open(None), "My car is a Panda")
        await h.settled(1)
        assert h.logged("memory_review.sweep")[-1]["found"] == 0 and "Dr. Rossi" not in h.read()
        await h.say(await h.open("bare"), "And my doctor is Dr. Bianchi")
        await h.settled(2)
        assert "Dr. Rossi" in h.read() and "Dr. Bianchi" in h.read()


# ── a review that goes on after it was told to stop ─────────────────


@pytest.mark.asyncio
async def test_a_stop_is_bounded_and_stores_nothing_for_a_review_that_ignores_its_cancellation(
        tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch, review_stop_grace_seconds=0.3) as h:
        h.provider.hold, h.provider.swallows = asyncio.Event(), True
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        running = next(iter(h.waiting.values())).task
        loop = asyncio.get_running_loop()
        started = loop.time()
        await h.server._finish_conversations()
        waited = loop.time() - started
        # The grace, and at most the two seconds a cancelled review is waited for.
        assert .25 < waited < .3 + 2.0 + .5
        assert not h.waiting
        await asyncio.wait({running}, timeout=10)
        await asyncio.sleep(.2)
        # Whatever the run still did, the review stored nothing: the turn is open.
        assert running.done() and await h.position() == 0
        assert not [d for d in h.logged("memory_review.done") if d["outcome"] == "reviewed"]
        h.provider.hold, h.provider.swallows = None, False


@pytest.mark.asyncio
async def test_a_withdrawal_stores_nothing_for_a_review_that_ignores_its_cancellation(tmp_path, monkeypatch):
    async with host(tmp_path, monkeypatch) as h:
        h.provider.hold, h.provider.swallows = asyncio.Event(), True
        session = await h.open()
        await h.say(session, "The safe code is 4411")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        running = next(iter(h.waiting.values())).task
        loop = asyncio.get_running_loop()
        started = loop.time()
        await h.gateway._close_device_connections(DEVICE, revocation_epoch=2)
        assert loop.time() - started < 2.5 and not h.waiting
        await asyncio.wait({running}, timeout=10)
        await asyncio.sleep(.2)
        assert running.done() and await h.position() == 0
        assert not [d for d in h.logged("memory_review.done") if d["outcome"] == "reviewed"]
        h.provider.hold, h.provider.swallows = None, False


@pytest.mark.asyncio
async def test_a_whole_stop_goes_on_without_a_review_run_that_ignores_its_cancellation(tmp_path, monkeypatch):
    from openagent_server import server as server_module

    monkeypatch.setattr(server_module, "_GATEWAY_STOP_SECONDS", 1.0)
    reached = []

    async def connections(self):
        # The agent's own close waits for a model call in flight, for as long
        # as the server lets it (15 seconds): not what is measured here.
        reached.append(asyncio.get_running_loop().time())

    monkeypatch.setattr(Agent, "_shutdown_connections", connections)
    async with host(tmp_path, monkeypatch, review_stop_grace_seconds=0.3) as h:
        # The model call of the review swallows every cancellation for a minute.
        h.provider.hold, h.provider.swallows, h.provider.lingers = asyncio.Event(), True, 60.0
        session = await h.open()
        await h.say(session, "My dog is called Otto")
        await asyncio.wait_for(h.provider.reviewing.wait(), 10)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await h.server._finish_conversations()
        # The review is told to stop at the end of its grace and is gone from the agent.
        assert loop.time() - started < .3 + 2.0 + .5 and not h.waiting
        await asyncio.wait_for(h.server.stop(), 30)
        whole = loop.time() - started
        # Its run goes on in the execution service. The gateway is given its
        # bound and a second to settle, and the stop goes on without it.
        assert not h.provider.lingered.is_set() and whole < 5 and len(reached) == 1
        assert await h.position() == 0
        assert not [d for d in h.logged("memory_review.done") if d["outcome"] == "reviewed"]
        h.provider.lingered.set()
        await asyncio.sleep(.3)
