"""Private learning controls. Identity and publication scope come from the live ingress."""
from uuid import uuid4

from aiohttp import web
from openagent_core.learning.personal_procedures import PersonalProcedures
from openagent_core.learning.preferences import PreferenceStore, preference_resource


def _view(row):
    return {
        "task": row.task, "revision": row.revision, "state": row.state,
        "origin": row.origin, "steps": row.procedure.render(),
        "before": row.before.render() if row.before else None,
        "suggest_schedule": row.suggest_schedule,
        "health": row.health, "previous_health": row.previous_health,
    }


async def handle_learning(request):
    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None or service.runtime is None:
        raise web.HTTPServiceUnavailable()
    try:
        ctx = await service.context(request, "learning-settings-" + uuid4().hex)
        resource = preference_resource(ctx)

        async def permit(action):
            await service.runtime.authorize(ctx, action, resource, audience=ctx.audience)

        await permit("memory.read")
        await permit("memory.publish")
        library = PersonalProcedures(service.agent, service.runtime)
        preferences = PreferenceStore(service.agent.memory_db)
        if request.method == "PATCH":
            body = await request.json()
            if not isinstance(body, dict):
                raise web.HTTPBadRequest()
            await permit("memory.write")
            if set(body) == {"paused"} and type(body["paused"]) is bool:
                await preferences.set_paused(ctx, body["paused"])
            elif set(body) == {"clear_procedures"} and body["clear_procedures"] is True:
                # A revoked source hides its draft but must not prevent erasure.
                await library.clear(ctx)
            elif set(body) == {"document"} and type(body["document"]) is str:
                vault = getattr(service, "document_vault", None)
                if (vault is None or service.agent.extensions.procedure_document != vault.procedure_document
                        or await preferences.paused(ctx)):
                    raise web.HTTPForbidden(text="Document learning unavailable")
                handle = await vault.procedure_reference(ctx, body["document"])
                if not await library.propose_document(ctx, handle):
                    raise web.HTTPConflict(text="No new procedure")
            elif set(body) == {"profile"}:
                profile = body["profile"]
                if (not isinstance(profile, dict) or type(profile.get("task")) is not str
                        or not isinstance(profile.get("steps"), list)
                        or any(type(step) is not str for step in profile["steps"])):
                    raise web.HTTPBadRequest(text="Invalid procedure profile")
                if not await library.propose_profile(ctx, profile):
                    raise web.HTTPConflict(text="No new procedure")
            elif (set(body) == {"action", "task", "revision"}
                  and all(type(value) is str and 0 < len(value) <= 128 for value in body.values())):
                if body["action"] == "export_profile":
                    profile = await library.export_profile(ctx, body["task"], expected=body["revision"])
                    return web.json_response(profile, headers={"Cache-Control": "private, no-store"})
                if body["action"] == "undo_default":
                    await preferences.undo(ctx, body["task"], expected=body["revision"])
                elif body["action"] in {"approve", "reject", "undo", "forget", "pinned", "paused", "active", "dismiss_schedule"}:
                    await library.change(ctx, body["task"], body["action"], expected=body["revision"])
                else:
                    raise web.HTTPBadRequest()
            else:
                raise web.HTTPBadRequest()
        data = {
            "paused": await preferences.paused(ctx),
            "defaults": await preferences.revisions(ctx),
            "procedures": [_view(row) for proposals in (True, False)
                           for row in await library.list(ctx, proposals=proposals)],
        }
        await permit("memory.publish")
        return web.json_response(data, headers={"Cache-Control": "private, no-store"})
    except PermissionError:
        raise web.HTTPForbidden(text="Personal learning unavailable") from None
    except LookupError:
        raise web.HTTPNotFound(text="Source unavailable") from None
    except ValueError:
        raise web.HTTPConflict(text="Reload personal learning before making changes") from None


async def handle_workroom(request):
    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None or service.runtime is None:
        raise web.HTTPServiceUnavailable()
    if not getattr(
        getattr(service.agent, "extensions", None), "personal_workroom", False
    ):
        raise web.HTTPNotFound()
    from openagent_core.workroom import Conflict, Workroom, briefing, commands

    try:
        sid = "workroom-" + uuid4().hex
        body = await request.json() if request.method == "PATCH" else None
        if isinstance(body, dict) and (
            body.get("op") in ("advance", "distill", "coordinate")
            or (body.get("op") == "team" and body.get("action") in ("pause", "resume"))
        ):
            sid = body.pop("session", None)
            if not isinstance(sid, str) or not 1 <= len(sid) <= 256:
                raise web.HTTPBadRequest(text="An existing private session is required")
        ctx = await service.context(request, sid)
        room = Workroom(service.agent, service.runtime, ctx)
        if request.method == "PATCH":
            await room.require(write=True)
            data = await commands.execute(room, body)
        else:
            data = await briefing.snapshot(room)
            if request.query.get("inbox") == "1":
                data = {"count": len(data["inbox"])}
        await room.require()
        return web.json_response(data, headers={"Cache-Control": "private, no-store"})
    except PermissionError:
        raise web.HTTPForbidden(text="Private workspace unavailable") from None
    except LookupError:
        raise web.HTTPNotFound(text="Source unavailable") from None
    except Conflict:
        raise web.HTTPConflict(text="Reload and review the current revision") from None
    except ValueError:
        raise web.HTTPBadRequest(
            text="Invalid request or unsupported content"
        ) from None
