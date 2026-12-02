import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from openagent_core.contracts import PrincipalRef, ResourceRef
from openagent_server.provider_management import NativeAdminAuthorizer


class Request(dict):
    method = 'GET'
    path = '/api/accounts'


class AccountUsagePermissions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.request = Request(device_cert=object())
        self.service = SimpleNamespace(
            agent=SimpleNamespace(name='agent', product_environment={'OPENAGENT_ACCOUNT_USAGE_READERS': 'operator, finance'}),
            directory=SimpleNamespace(principal_active=AsyncMock(return_value=True), owner_handle=AsyncMock(return_value='owner')),
            gateway=SimpleNamespace(_request_device_still_authorized=AsyncMock(return_value=True)),
        )
        self.resource = ResourceRef('agent', 'test-tenant', 'agent')

    async def allowed(self, handle='operator', action='provider.read', *, scoped=True, kind='user', resource=None):
        principal = PrincipalRef('openagent', 'test-tenant', handle, kind)
        context = SimpleNamespace(authority=principal)
        return await NativeAdminAuthorizer(self.service, self.request, principal, usage_only=scoped).authorize(
            context, action, resource or self.resource)

    async def test_only_exact_usage_read_is_granted(self):
        self.assertTrue(await self.allowed())
        self.assertFalse(await self.allowed(scoped=False))
        self.assertFalse(await self.allowed(action='provider.write'))
        self.assertFalse(await self.allowed(handle='other'))
        self.assertTrue(await self.allowed(handle='owner', action='provider.write', scoped=False))
        self.request.path = '/api/providers'
        self.assertFalse(await self.allowed())
        self.request.path = '/api/accounts'
        self.request.method = 'POST'
        self.assertFalse(await self.allowed())

    async def test_certificate_principal_and_tenant_are_rechecked(self):
        self.assertFalse(await self.allowed(kind='agent'))
        self.assertFalse(await self.allowed(resource=ResourceRef('agent', 'other-tenant', 'agent')))
        self.service.directory.principal_active.return_value = False
        self.assertFalse(await self.allowed())
        self.service.directory.principal_active.return_value = True
        self.service.gateway._request_device_still_authorized.return_value = False
        self.assertFalse(await self.allowed())
        self.request.clear()
        self.assertFalse(await self.allowed())


if __name__ == '__main__':
    unittest.main()
