"""Certificate-authenticated policy for live collaboration.

An embedding host may install ``gateway.collaboration_authorizer``, an async
callable ``(request, targets, permission) -> {userId, name, allowed}``. This is
an in-process extension, never a client-selected identity or network endpoint.
The native policy checks the same canonical ACL rows as operational REST.
"""

from __future__ import annotations

from dataclasses import replace

from openagent_identity.runtime_access import AccessContext
from openagent_core.memory.legacy_document_history import SessionProjectionGuard

from openagent_core.memory.operational.access import resource_is_visible
from openagent_core.core.on_behalf_context import OnBehalfIdentity


class AuthorizationUnavailable(RuntimeError):
    """Access could not be checked. The operation fails, but nobody refused it."""


async def _require_device(gateway, request, cert):
    if cert is not None and await gateway._request_device_still_authorized(request, cert):
        return
    auth_state = getattr(getattr(gateway, "_network_state", None), "auth_state", None)
    denied_since = getattr(auth_state, "device_denied_since", None)
    epoch = request.get("device_auth_epoch")
    if (
        cert is not None
        and callable(denied_since)
        and isinstance(epoch, int)
        and not denied_since(cert.device_pubkey, epoch)
    ):
        raise AuthorizationUnavailable("Device authorization could not be verified")
    raise PermissionError("Device authorization changed")


async def authorize(request, targets, permission="view"):
    """Return the allowed targets, or raise.

    ``PermissionError`` is a refusal. Any other exception means that access
    could not be checked now: deny the operation without reporting a revocation.
    """
    from .collaboration_hub import target_key

    gateway = request.app["gateway"]
    cert = request.get("device_cert")
    await _require_device(gateway, request, cert)
    if permission not in {"view", "admin"}:
        raise PermissionError("Invalid permission")
    OnBehalfIdentity.from_certificate(
        cert, auth_kind=str(request.get("auth_kind") or "")
    )
    requested = {target_key(target) for target in targets}
    policy = getattr(gateway, "collaboration_authorizer", None)
    if policy is not None:
        result = await policy(request, targets, permission)
    else:
        # Apply source receipts once to the complete allowed set below,
        # including targets selected by a domain policy.
        access = replace(AccessContext.from_request(request), projection=None)
        conn = await gateway.agent.memory_db._ensure_connected()
        allowed = []
        resource_types = {
            "workflow": "workflow_definition",
            "scheduled_task": "scheduled_definition",
            "event": "event_definition",
        }
        resource_tables = {
            "workflow": "workflow_tasks",
            "scheduled_task": "scheduled_tasks",
            "event": "events",
        }
        for target in targets:
            kind, resource_id = target_key(target)
            if kind == "session":
                row = await (
                    await conn.execute(
                        "SELECT id AS resource_id, 'session' AS resource_type, tenant_id, "
                        "owner_principal_id, visibility, acl_version FROM sessions_v2 "
                        "WHERE id=? AND deleted_at_ms IS NULL",
                        (resource_id,),
                    )
                ).fetchone()
            else:
                # Definitions are still stored in the legacy tables. Owner
                # records may outlive deletion for audit/history purposes.
                exists = await (
                    await conn.execute(
                        f"SELECT id FROM {resource_tables[kind]} WHERE id=?",
                        (resource_id,),
                    )
                ).fetchone()
                if exists is None:
                    continue
                row = await (
                    await conn.execute(
                        "SELECT * FROM operational_resource_owners WHERE tenant_id=? "
                        "AND resource_type=? AND resource_id=?",
                        (access.tenant_id, resource_types[kind], resource_id),
                    )
                ).fetchone()
                if row is None:
                    # Same documented read-only default as the operational
                    # automation projector for unclaimed legacy definitions.
                    row = {
                        "tenant_id": access.tenant_id,
                        "resource_type": resource_types[kind],
                        "resource_id": resource_id,
                        "owner_principal_id": None,
                        "visibility": "installation_shared",
                        "acl_version": 1,
                    }
            if row is not None and await resource_is_visible(
                conn, row, access, permission=permission
            ):
                allowed.append(target)
        result = {
            "userId": access.principal_id,
            "name": access.handle,
            "allowed": allowed,
        }
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("userId"), str)
        or not result["userId"]
        or len(result["userId"]) > 1024
        or not isinstance(result.get("name"), str)
        or len(result["name"]) > 1024
        or not isinstance(result.get("allowed"), list)
        or len(result["allowed"]) > len(targets)
        or any(target_key(target) not in requested for target in result["allowed"])
    ):
        raise PermissionError("Invalid collaboration scope")
    # A policy/DB read may yield across a device revocation.
    await _require_device(gateway, request, cert)
    sessions = {t["id"] for t in result["allowed"] if t["kind"] == "session"}
    if sessions:
        guard = request.get("openagent_session_projection") or SessionProjectionGuard()
        conn = await gateway.agent.memory_db._ensure_connected()
        # HTTP responses recheck once more at middleware exit. Each WS frame
        # reauthorizes its own targets without growing a socket-lifetime list.
        allowed = await guard.visible(conn, sessions, remember=request.path != "/ws/collaboration")
        result = {**result, "allowed": [t for t in result["allowed"]
            if t["kind"] != "session" or t["id"] in allowed]}
    return result
