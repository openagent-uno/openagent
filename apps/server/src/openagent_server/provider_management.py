"""Certificate-authorized standalone adapter for public model administration."""

import os

from aiohttp import web
from openagent_core.administration import ManagementContext, ProviderModelAdmin
from openagent_core.contracts import PrincipalRef


class NativeAdminAuthorizer:
    def __init__(self, service, request, principal, *, usage_only=False):
        self.service, self.request, self.principal = service, request, principal
        self.usage_only = usage_only

    async def authorize(self, context, action, resource, *, audience=()):
        if (
            context.authority != self.principal
            or resource.tenant_id != self.principal.tenant_id
            or resource.resource_id != self.service.agent.name
        ):
            return False
        certificate = self.request.get("device_cert")
        if (
            certificate is None
            or not await self.service.gateway._request_device_still_authorized(
                self.request, certificate
            )
        ):
            return False
        if not await self.service.directory.principal_active(self.principal):
            return False
        if action == "model.read":
            return True
        if self.principal.kind != "user":
            return False
        if self.principal.subject_id == await self.service.directory.owner_handle():
            return True
        if not (self.usage_only and action == "provider.read"
                and self.request.method == "GET" and self.request.path == "/api/accounts"):
            return False
        environment = getattr(self.service.agent, "product_environment", os.environ)
        readers = {handle.strip() for handle in environment.get("OPENAGENT_ACCOUNT_USAGE_READERS", "").split(",")}
        return self.principal.subject_id in readers


async def for_request(request, *, usage_only=False):
    service = getattr(request.app["gateway"], "runtime_service", None)
    if service is None:
        raise web.HTTPServiceUnavailable(text="Model administration is not ready")
    try:
        identity = await service.authorizer.bind_request(request)
    except PermissionError:
        raise web.HTTPForbidden(text="Verified certificate required") from None
    principal = PrincipalRef(
        "openagent", identity.tenant_id, identity.handle, identity.principal_type
    )
    context = ManagementContext(principal, service.agent.name)
    admin = ProviderModelAdmin(
        service.agent.memory_db,
        NativeAdminAuthorizer(service, request, principal, usage_only=usage_only),
        reload_catalog=service.agent.load_model_catalog,
        runtime=service.runtime,
    )
    return admin, context


async def authorize_request(request):
    admin, context = await for_request(request)
    domain = "provider" if request.path.startswith("/api/providers") else "model"
    action = domain + (".read" if request.method == "GET" else ".write")
    try:
        await admin.authorize(context, action)
    except PermissionError:
        if request.method == "GET" and request.path == "/api/providers":
            from openagent_server.management_access import MEMBER_OVERVIEW
            service = request.app["gateway"].runtime_service
            execution = await service.context(request, "__provider_overview__")
            if await service.management_access.can_browse(execution):
                request[MEMBER_OVERVIEW] = True
                return
        raise web.HTTPForbidden(text="Model administration is not authorized") from None
