import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.middleware.tenant import get_optional_tenant_context, get_tenant_context
from app.routers.agents import list_agents
from app.routers.ai_models import list_ai_models
from app.routers.broadcasts import list_broadcasts
from app.routers.categories import list_categories, list_tags
from app.routers.chatbots import list_chatbots
from app.routers.contact_fields import list_contact_fields
from app.routers.dashboard import get_connected_wa_numbers, get_dashboard
from app.routers.media_library import list_media
from app.routers.messages import get_numbers
from app.routers.pipelines import list_pipelines
from app.routers.templates import list_templates
from app.routers.users import list_team_members
from app.routers.whatsapp_accounts import list_accounts


def _fake_request():
    return SimpleNamespace(
        headers={},
        cookies={},
        query_params={},
        state=SimpleNamespace(),
    )


class TestEmptyOrgGracefulReads(unittest.IsolatedAsyncioTestCase):
    async def test_optional_tenant_context_allows_super_admin_without_org(self):
        req = _fake_request()
        with patch("app.middleware.tenant.db.fetch", new=AsyncMock(return_value=[])):
            ctx = await get_optional_tenant_context(req, user={"id": 1, "role": "admin"})

        self.assertIsNone(ctx.org_id)
        self.assertEqual(ctx.org_role, "owner")
        self.assertIsNone(req.state.org_id)

    async def test_optional_tenant_context_forbids_non_admin_without_org(self):
        req = _fake_request()
        with patch("app.middleware.tenant.db.fetch", new=AsyncMock(return_value=[])):
            with self.assertRaises(HTTPException) as exc:
                await get_optional_tenant_context(req, user={"id": 2, "role": "bda_sales"})

        self.assertEqual(exc.exception.status_code, 403)

    async def test_required_tenant_context_returns_400_without_org(self):
        req = _fake_request()
        with patch("app.middleware.tenant.db.fetch", new=AsyncMock(return_value=[])):
            with self.assertRaises(HTTPException) as exc:
                await get_tenant_context(req, user={"id": 1, "role": "admin"})

        self.assertEqual(exc.exception.status_code, 400)

    async def test_get_connected_wa_numbers_returns_empty_for_none_org(self):
        mock_fetch = AsyncMock()
        with patch("app.routers.dashboard.db.fetch", mock_fetch):
            res = await get_connected_wa_numbers(None)

        self.assertEqual(res, [])
        mock_fetch.assert_not_called()

    async def test_get_dashboard_returns_empty_stats_without_org(self):
        ctx = {"org_id": None, "org_role": "owner", "org": {}, "user": {"id": 1, "role": "admin"}}
        res = await get_dashboard(range="7d", tenant_ctx=ctx)

        self.assertEqual(res["range"], "7d")
        self.assertEqual(res["scope"], "admin")
        self.assertEqual(res["funnel"], {"categories": [], "stages": [], "total": 0})
        self.assertEqual(res["broadcasts"], {"campaigns": 0, "recent": []})
        self.assertEqual(res["automations"]["active"], 0)
        self.assertTrue(all(k["value"] == 0 for k in res["kpis"]))

    async def test_read_list_endpoints_return_empty_without_org(self):
        ctx = {"org_id": None, "org_role": "owner", "org": {}, "user": {"id": 1, "role": "admin"}}
        self.assertEqual(await list_accounts(tenant_ctx=ctx), [])
        self.assertEqual(await list_chatbots(tenant_ctx=ctx), [])
        self.assertEqual(await get_numbers(tenant_ctx=ctx), [])
        self.assertEqual(await list_agents(tenant_ctx=ctx), [])
        self.assertEqual(await list_templates(tenant_ctx=ctx), [])
        self.assertEqual(await list_broadcasts(tenant_ctx=ctx), [])
        self.assertEqual(await list_pipelines(tenant_ctx=ctx), [])
        self.assertEqual(await list_categories(tenant_ctx=ctx), [])
        self.assertEqual(await list_tags(tenant_ctx=ctx), [])
        self.assertEqual(await list_contact_fields(tenant_ctx=ctx), [])
        self.assertEqual(await list_ai_models(tenant_ctx=ctx), [])
        self.assertEqual(await list_team_members(tenant_ctx=ctx), [])

        with patch("app.routers.media_library.mark_expired", new=AsyncMock()):
            self.assertEqual(await list_media(tenant_ctx=ctx, user={"id": 1, "role": "admin"}), {"media": []})


if __name__ == "__main__":
    unittest.main()
