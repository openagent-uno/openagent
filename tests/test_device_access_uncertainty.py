"""A device that cannot be verified is closed out, but not reported as refused."""

from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openagent_identity.auth.middleware import NetworkAuthState
from openagent_server.gateway.collaboration_access import (
    AuthorizationUnavailable,
    authorize,
)
from openagent_server.gateway.server import Gateway

DEVICE = b"\x44" * 32


class Request(dict):
    path = "/ws/collaboration"

    def __init__(self, gateway, auth_state):
        super().__init__(
            auth_kind="device_cert",
            device_cert=SimpleNamespace(
                device_pubkey=DEVICE, device_pubkey_hex=DEVICE.hex(),
                network_id="network", handle="viewer", capabilities=(),
            ),
            device_auth_epoch=auth_state.device_epoch(DEVICE),
        )
        self.app = {"gateway": gateway}


def setup(roster):
    async def lookup(_key):
        if isinstance(roster["row"], Exception):
            raise roster["row"]
        return roster["row"]

    state = NetworkAuthState(
        coordinator_pubkey=Ed25519PrivateKey.generate().public_key(),
        network_id="network", device_lookup=lookup,
    )
    gateway = SimpleNamespace(_network_state=SimpleNamespace(auth_state=state))
    gateway._request_device_still_authorized = (
        Gateway._request_device_still_authorized.__get__(gateway)
    )

    async def policy(_request, targets, _permission):
        return {"userId": "user:viewer", "name": "Viewer", "allowed": targets}

    gateway.collaboration_authorizer = policy
    return state, gateway


ACTIVE = SimpleNamespace(status="active")


async def test_failed_roster_lookup_closes_the_stream_as_unavailable():
    roster = {"row": ACTIVE}
    state, gateway = setup(roster)
    closed = []
    state.add_revocation_listener(closed.append)
    request = Request(gateway, state)
    assert (await authorize(request, []))["userId"] == "user:viewer"

    roster["row"] = TimeoutError("coordinator timed out")
    with pytest.raises(AuthorizationUnavailable):
        await authorize(request, [])
    # Still fail closed: every open transport was told to go away and this
    # request can never become valid again, even after the roster recovers.
    assert closed == [DEVICE]
    roster["row"] = ACTIVE
    with pytest.raises(AuthorizationUnavailable):
        await authorize(request, [])
    assert (await authorize(Request(gateway, state), []))["userId"] == "user:viewer"


async def test_periodic_roster_failure_is_not_a_refusal():
    roster = {"row": ACTIVE}
    state, gateway = setup(roster)
    request = Request(gateway, state)
    await authorize(request, [])
    roster["row"] = TimeoutError("coordinator timed out")
    assert await state.revalidate_observed_devices() == [DEVICE]
    with pytest.raises(AuthorizationUnavailable):
        await authorize(request, [])


@pytest.mark.parametrize("deny", ["revoke", "disconnect", "inactive", "poll"])
async def test_real_denial_stays_a_refusal(deny):
    roster = {"row": ACTIVE}
    state, gateway = setup(roster)
    request = Request(gateway, state)
    await authorize(request, [])
    if deny in {"inactive", "poll"}:
        roster["row"] = SimpleNamespace(status="suspended")
        if deny == "poll":
            assert await state.revalidate_observed_devices() == [DEVICE]
    else:
        getattr(state, deny)(DEVICE)
    with pytest.raises(PermissionError):
        await authorize(request, [])


async def test_denial_after_an_outage_wins():
    roster = {"row": ACTIVE}
    state, gateway = setup(roster)
    request = Request(gateway, state)
    roster["row"] = TimeoutError("coordinator timed out")
    with pytest.raises(AuthorizationUnavailable):
        await authorize(request, [])
    state.revoke(DEVICE)
    with pytest.raises(PermissionError):
        await authorize(request, [])
