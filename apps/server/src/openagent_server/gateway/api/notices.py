"""The signed-in person's own in-app notices.

GET    /api/notices       → { "notices": [...] }, newest first, not yet dismissed
DELETE /api/notices/{id}  → { "ok": true } | 404

Every change is announced as a ``notice`` resource event without an id: the
event reaches every client, and each one reads only its own notices.
"""
from __future__ import annotations


async def _access(request):
    from aiohttp import web

    service = getattr(request.app["gateway"], "runtime_service", None)
    notices = getattr(service, "notices", None)
    if notices is None:
        raise web.HTTPServiceUnavailable(text="Notices are not ready")
    try:
        context = await service.context(request, "__notices__")
    except PermissionError:
        raise web.HTTPForbidden(text="Notices are private to a signed-in person") from None
    return notices, context.tenant_id, context.initiator.subject_id


async def handle_list(request):
    from aiohttp import web

    notices, tenant, handle = await _access(request)
    return web.json_response({"notices": await notices.pending(tenant, handle)})


async def handle_dismiss(request):
    from aiohttp import web

    notices, tenant, handle = await _access(request)
    if not await notices.dismiss(tenant, handle, request.match_info["id"]):
        return web.json_response({"error": "Notice not found"}, status=404)
    await request.app["gateway"].broadcast_resource("notice", "deleted")
    return web.json_response({"ok": True})
