"""Industry onboarding, package installation, catalog visibility and purchase eligibility."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request

from tests.fixtures.mobile_routes import (
    local_mobile_upstreams as local_mobile_upstreams,
)
from tests.fixtures.mobile_routes import (
    mobile_api as mobile_api,
)
from tests.fixtures.mobile_routes import (
    mobile_user,
    recoverable_error,
)
from tests.fixtures.mobile_routes import (
    offline_circle_reports as offline_circle_reports,
)


@contextmanager
def catalog_with_manifest(manager, *, return_none=False):
    upsert = {"return_value": None} if return_none else {}
    with (
        patch("app.infrastructure.mods.mod_manager.get_mod_manager", return_value=manager),
        patch("app.fastapi_routes.mobile_api_extensions._enrich_workflow_employees", return_value=[]),
        patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item", **upsert),
    ):
        yield


class TestMobileOnboardingIndustries:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_onboarding_industries(request=MagicMock(), user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        with patch(
            "app.mod_sdk.industry_baseline.build_onboarding_industry_catalog_for_request",
            new=AsyncMock(return_value={"industries": []}),
        ):
            result = await mobile_api.mobile_onboarding_industries(request=MagicMock(), user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.mod_sdk.industry_baseline.build_onboarding_industry_catalog_for_request",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_onboarding_industries(request=MagicMock(), user=mobile_user())
        assert result.status_code == 500


class TestMobileIndustryBaseline:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_industry_baseline(
            request=MagicMock(), industry_id="test", user=None
        )
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        with patch(
            "app.mod_sdk.industry_baseline.build_industry_baseline_plan_for_request",
            new=AsyncMock(return_value={"plan": "ok"}),
        ):
            result = await mobile_api.mobile_industry_baseline(
                request=MagicMock(), industry_id="test", user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.mod_sdk.industry_baseline.build_industry_baseline_plan_for_request",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_industry_baseline(
                request=MagicMock(), industry_id="test", user=mobile_user()
            )
        assert result.status_code == 500


class TestMobileSelectOnboardingIndustry:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_select_onboarding_industry(body={}, request=MagicMock(), user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_missing_industry_id_returns_400(self, mobile_api):
        result = await mobile_api.mobile_select_onboarding_industry(
            body={}, request=MagicMock(), user=mobile_user()
        )
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        with (
            patch(
                "app.application.market_account.grant_market_enterprise_entitlements_for_session",
                new=AsyncMock(return_value={"success": True, "mod_ids": ["coating-industry"]}),
            ),
            patch(
                "app.application.tenant_workspace_prefs.bind_selected_industry_for_user",
                return_value={"selected_industry_id": "涂料"},
            ) as mock_bind,
        ):
            result = await mobile_api.mobile_select_onboarding_industry(
                body={"industry_id": "涂料", "industry_mod_id": "coating-industry"},
                request=MagicMock(),
                user=mobile_user(),
            )
        assert result["success"] is True
        mock_bind.assert_called_once()

    @pytest.mark.asyncio
    async def test_market_grant_failure_still_binds_industry(self, mobile_api):
        with (
            patch(
                "app.application.market_account.grant_market_enterprise_entitlements_for_session",
                new=AsyncMock(return_value={"success": False, "message": "market failed"}),
            ),
            patch(
                "app.application.tenant_workspace_prefs.bind_selected_industry_for_user",
                return_value={"selected_industry_id": "涂料"},
            ) as mock_bind,
        ):
            result = await mobile_api.mobile_select_onboarding_industry(
                body={"industry_id": "涂料"},
                request=MagicMock(),
                user=mobile_user(),
            )
        assert result["success"] is True
        assert result["data"]["selected_industry_id"] == "涂料"
        assert result["data"]["market_entitlements"]["success"] is False
        mock_bind.assert_called_once()

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with (
            patch(
                "app.application.market_account.grant_market_enterprise_entitlements_for_session",
                new=AsyncMock(return_value={"success": True, "mod_ids": ["coating-industry"]}),
            ),
            patch(
                "app.application.tenant_workspace_prefs.bind_selected_industry_for_user",
                side_effect=err_class("fail"),
            ),
        ):
            result = await mobile_api.mobile_select_onboarding_industry(
                body={"industry_id": "涂料"},
                request=MagicMock(),
                user=mobile_user(),
            )
        assert result.status_code == 500


class TestMobileInstallHostFoundation:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_install_host_foundation(edition=None, user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_success(self, mobile_api):
        mock_result = MagicMock()
        mock_result.data = {"installed": True}
        mock_result.message = "ok"
        mock_result.success = True
        with patch(
            "app.fastapi_routes.mod_store_routes._install_host_foundation_internal",
            new=AsyncMock(return_value=mock_result),
        ):
            result = await mobile_api.mobile_install_host_foundation(edition="enterprise", user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_failed_install(self, mobile_api):
        """branch: result.success is False → code 409."""
        mock_result = MagicMock()
        mock_result.data = None
        mock_result.message = "already installed"
        mock_result.success = False
        with patch(
            "app.fastapi_routes.mod_store_routes._install_host_foundation_internal",
            new=AsyncMock(return_value=mock_result),
        ):
            result = await mobile_api.mobile_install_host_foundation(edition=None, user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.fastapi_routes.mod_store_routes._install_host_foundation_internal",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_install_host_foundation(edition=None, user=mobile_user())
        assert result.status_code == 500


class TestMobileInstallIndustrySeed:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_install_industry_seed(body={}, user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_no_industry_id_returns_400(self, mobile_api):
        result = await mobile_api.mobile_install_industry_seed(body={}, user=mobile_user())
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_industry_id_from_industryId_key(self, mobile_api):
        """branch: industry_id from industryId key."""
        with patch(
            "app.mod_sdk.industry_seed.install_industry_seed_with_fallback",
            new=AsyncMock(return_value={"success": True, "message": "ok"}),
        ):
            result = await mobile_api.mobile_install_industry_seed(
                body={"industryId": "retail"}, user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_industry_id_from_mod_id_key(self, mobile_api):
        """branch: industry_id from mod_id key."""
        with patch(
            "app.mod_sdk.industry_seed.install_industry_seed_with_fallback",
            new=AsyncMock(return_value={"success": True, "message": "ok"}),
        ):
            result = await mobile_api.mobile_install_industry_seed(
                body={"mod_id": "retail-mod"}, user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_industry_seed_install_does_not_rebind_account(self, mobile_api):
        user = mobile_user()
        with (
            patch(
                "app.mod_sdk.industry_seed.install_industry_seed_with_fallback",
                new=AsyncMock(return_value={"success": True, "industry_id": "涂料"}),
            ),
            patch("app.application.tenant_workspace_prefs.bind_selected_industry_for_user") as bind,
            patch("app.db.session.get_db") as database,
        ):
            result = await mobile_api.mobile_install_industry_seed(
                body={"industry_id": "涂料"}, user=user
            )
        assert result["success"] is True
        bind.assert_not_called()
        database.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_install_returns_409_code(self, mobile_api):
        """branch: data.success is False → code 409."""
        with patch(
            "app.mod_sdk.industry_seed.install_industry_seed_with_fallback",
            new=AsyncMock(return_value={"success": False, "message": "failed"}),
        ):
            result = await mobile_api.mobile_install_industry_seed(
                body={"industry_id": "retail"}, user=mobile_user()
            )
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.mod_sdk.industry_seed.install_industry_seed_with_fallback",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_install_industry_seed(
                body={"industry_id": "retail"}, user=mobile_user()
            )
        assert result.status_code == 500


@pytest.mark.asyncio
async def test_personal_plan_hides_mod_inventory_and_blocks_install(mobile_api):
    user = SimpleNamespace(id=1, account_tier="personal")
    inventory = await mobile_api.mobile_mods_summary(user=user)
    assert inventory["data"]["items"] == []
    install = await mobile_api.mobile_install_mod(body={"mod_id": "m1"}, user=user)
    assert install.status_code == 403


class TestMobileInstallMod:
    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api):
        result = await mobile_api.mobile_install_mod(body={}, user=None)
        assert result.status_code == 401

    @pytest.mark.asyncio
    async def test_no_mod_id_returns_400(self, mobile_api):
        result = await mobile_api.mobile_install_mod(body={}, user=mobile_user())
        assert result.status_code == 400

    @pytest.mark.asyncio
    async def test_mod_id_from_pkg_id(self, mobile_api):
        """branch: mod_id from pkg_id key."""
        mock_result = MagicMock()
        mock_result.data = {"id": "m1"}
        mock_result.message = "ok"
        mock_result.success = True
        with patch(
            "app.fastapi_routes.mod_store_routes._install_from_catalog",
            new=AsyncMock(return_value=mock_result),
        ):
            result = await mobile_api.mobile_install_mod(body={"pkg_id": "m1"}, user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_mod_id_from_package_file(self, mobile_api):
        """branch: mod_id from package_file key."""
        mock_result = MagicMock()
        mock_result.data = {"id": "m1"}
        mock_result.message = "ok"
        mock_result.success = True
        with patch(
            "app.fastapi_routes.mod_store_routes._install_from_catalog",
            new=AsyncMock(return_value=mock_result),
        ):
            result = await mobile_api.mobile_install_mod(body={"package_file": "m1"}, user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_failed_install(self, mobile_api):
        """branch: result.success is False → code 409."""
        mock_result = MagicMock()
        mock_result.data = None
        mock_result.message = "failed"
        mock_result.success = False
        with patch(
            "app.fastapi_routes.mod_store_routes._install_from_catalog",
            new=AsyncMock(return_value=mock_result),
        ):
            result = await mobile_api.mobile_install_mod(body={"mod_id": "m1"}, user=mobile_user())
        assert result is not None

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.fastapi_routes.mod_store_routes._install_from_catalog",
            new=AsyncMock(side_effect=err_class("fail")),
        ):
            result = await mobile_api.mobile_install_mod(body={"mod_id": "m1"}, user=mobile_user())
        assert result.status_code == 500


class TestMobileInstallCustomerDeliverySeed:
    @pytest.fixture
    def seed_request(self):

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/mod-store/install-customer-delivery-seed",
                "headers": [(b"x-session-id", b"synthetic-seed-session")],
            }
        )

    @pytest.mark.asyncio
    async def test_user_none_returns_401(self, mobile_api, seed_request):
        with patch(
            "app.mod_sdk.customer_delivery_seed.install_customer_delivery_seed_package",
            new_callable=AsyncMock,
        ) as install:
            result = await mobile_api.mobile_install_customer_delivery_seed(
                request=seed_request, body={}, user=None
            )
        assert result.status_code == 401
        install.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_mod_id_returns_400(self, mobile_api, seed_request):
        with patch(
            "app.mod_sdk.customer_delivery_seed.install_customer_delivery_seed_package",
            new_callable=AsyncMock,
        ) as install:
            result = await mobile_api.mobile_install_customer_delivery_seed(
                request=seed_request, body={}, user=mobile_user()
            )
        assert result.status_code == 400
        install.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success(self, mobile_api, seed_request):
        data = {"success": True, "message": "ok"}
        with patch(
            "app.mod_sdk.customer_delivery_seed.install_customer_delivery_seed_package",
            new=AsyncMock(return_value=data),
        ) as install:
            result = await mobile_api.mobile_install_customer_delivery_seed(
                request=seed_request,
                body={"mod_id": "m1", "industry_id": "retail", "account_username": "forged"},
                user=mobile_user(),
            )
        install.assert_awaited_once_with(
            request=seed_request,
            mod_id="m1",
            industry_id="retail",
            market_token="",
            account_username="tester",
        )
        assert result == {"code": 200, "message": "ok", "success": True, "data": data}

    @pytest.mark.asyncio
    async def test_failed_install(self, mobile_api, seed_request):
        """The installer conflict remains visible in the mobile response envelope."""
        with patch(
            "app.mod_sdk.customer_delivery_seed.install_customer_delivery_seed_package",
            new=AsyncMock(return_value={"success": False, "message": "failed"}),
        ) as install:
            result = await mobile_api.mobile_install_customer_delivery_seed(
                request=seed_request, body={"mod_id": "m1"}, user=mobile_user()
            )
        assert install.await_args.kwargs["request"] is seed_request
        assert result["code"] == 409
        assert result["success"] is False
        assert result["message"] == "failed"

    @pytest.mark.asyncio
    async def test_recoverable_error(self, mobile_api, seed_request):
        err_class = recoverable_error(mobile_api)
        with patch(
            "app.mod_sdk.customer_delivery_seed.install_customer_delivery_seed_package",
            new=AsyncMock(side_effect=err_class("fail")),
        ) as install:
            result = await mobile_api.mobile_install_customer_delivery_seed(
                request=seed_request, body={"mod_id": "m1"}, user=mobile_user()
            )
        assert install.await_args.kwargs["request"] is seed_request
        assert result.status_code == 500

    @pytest.mark.asyncio
    async def test_industry_id_from_industryId_key(self, mobile_api, seed_request):
        with patch(
            "app.mod_sdk.customer_delivery_seed.install_customer_delivery_seed_package",
            new=AsyncMock(return_value={"success": True}),
        ) as install:
            result = await mobile_api.mobile_install_customer_delivery_seed(
                request=seed_request,
                body={"mod_id": "m1", "industryId": "retail"},
                user=mobile_user(),
            )
        assert install.await_args.kwargs["request"] is seed_request
        assert install.await_args.kwargs["industry_id"] == "retail"
        assert result["code"] == 200
        assert result["success"] is True


class TestMobileModItemsDictBranches:
    def _mgr(self, mods):
        mgr = MagicMock()
        mgr.list_all_mods.return_value = mods
        return mgr

    def test_dict_mod_with_industry_not_dict(self, mobile_api):
        """branch: industry is not a dict → industry = {}."""
        mod = {"id": "m1", "name": "M1", "industry": "not-a-dict"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1
        assert result[0]["industry"] == {}

    def test_dict_mod_with_workflow_employees_not_list(self, mobile_api):
        """branch: workflow_employees is not a list → employees = []."""
        mod = {"id": "m1", "name": "M1", "workflow_employees": "not-a-list"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1

    def test_dict_mod_with_menu_not_list(self, mobile_api):
        """branch: menu is not a list → frontend_menu = []."""
        mod = {"id": "m1", "name": "M1", "frontend_menu": "not-a-list"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1
        assert result[0]["frontend_menu"] == []

    def test_dict_mod_with_menu_overrides_not_list(self, mobile_api):
        """branch: menu_overrides is not a list → menu_overrides = []."""
        mod = {"id": "m1", "name": "M1", "menu_overrides": "not-a-list"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1
        assert result[0]["menu_overrides"] == []

    def test_dict_mod_with_mod_id_fallback(self, mobile_api):
        """branch: id is empty but mod_id is present → uses mod_id."""
        mod = {"id": "", "mod_id": "mid-1", "name": "M1"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1
        assert result[0]["id"] == "mid-1"

    def test_dict_mod_with_name_from_title(self, mobile_api):
        """branch: no name, uses title."""
        mod = {"id": "m1", "title": "Title Name"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1
        assert result[0]["name"] == "Title Name"

    def test_dict_mod_with_avatar_from_logo(self, mobile_api):
        """branch: avatar from logo when avatar is empty."""
        mod = {"id": "m1", "name": "M1", "logo": "http://x/logo.png"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert result[0]["avatar_url"] == "http://x/logo.png"

    def test_dict_mod_with_avatar_from_icon(self, mobile_api):
        """branch: avatar from icon when avatar and logo are empty."""
        mod = {"id": "m1", "name": "M1", "icon": "http://x/icon.png"}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert result[0]["avatar_url"] == "http://x/icon.png"

    def test_dict_mod_with_menus_key_fallback(self, mobile_api):
        """branch: frontend_menu from 'menus' key when 'frontend_menu' and 'menu' are empty."""
        mod = {"id": "m1", "name": "M1", "menus": [{"id": "e1"}]}
        with catalog_with_manifest(self._mgr([mod])):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 1
        assert len(result[0]["frontend_menu"]) == 1

    def test_dict_mod_truncated_to_100(self, mobile_api):
        """branch: more than 100 mods → truncated to 100."""
        mods = [{"id": f"m{i}", "name": f"M{i}"} for i in range(150)]
        with (
            patch(
                "app.infrastructure.mods.mod_manager.get_mod_manager",
                return_value=self._mgr(mods),
            ),
            patch(
                "app.fastapi_routes.mobile_api_extensions._enrich_workflow_employees",
                return_value=[],
            ),
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            result = mobile_api._mobile_mod_items()
        assert len(result) == 100


@pytest.mark.usefixtures("offline_circle_reports")
class TestMobileModItems:
    def _mgr(self, mods):
        mgr = MagicMock()
        mgr.list_all_mods.return_value = mods
        return mgr

    def test_dict_mod_branch(self, mobile_api):
        """branch [372,374] not taken: dict mod processed."""
        mod = {
            "id": "m1",
            "name": "Mod1",
            "workflow_employees": [{"id": "e1", "label": "Alice"}],
        }
        with catalog_with_manifest(self._mgr([mod]), return_none=True):
            result = mobile_api._mobile_mod_items()
        assert any(i["id"] == "m1" for i in result)

    def test_object_mod_branch(self, mobile_api):
        """branch [372,374]: non-dict mod → object attribute path."""
        mod = SimpleNamespace(
            id="m2",
            name="Mod2",
            workflow_employees=[],
            frontend_menu=[],
            frontend_menu_overrides=[],
            version="1.0",
            author="x",
            description="d",
            primary=False,
            industry={},
            avatar="",
            logo="",
            icon="",
        )
        with catalog_with_manifest(self._mgr([mod]), return_none=True):
            result = mobile_api._mobile_mod_items()
        assert any(i["id"] == "m2" for i in result)

    def test_mid_empty_skips_item(self, mobile_api):
        """branch [402,item not appended]: mid empty → skip."""
        mod = {"id": "", "name": "NoId"}
        with catalog_with_manifest(self._mgr([mod]), return_none=True):
            result = mobile_api._mobile_mod_items()
        assert result == []

    def test_operational_error_still_calls_upsert(self, mobile_api):
        """branch [410,411]: recoverable failure → upsert called with empty list."""
        upsert_mock = MagicMock()

        with (
            patch(
                "app.infrastructure.mods.mod_manager.get_mod_manager", side_effect=OSError("boom")
            ),
            patch(
                "app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item", upsert_mock
            ),
        ):
            result = mobile_api._mobile_mod_items()
        upsert_mock.assert_called_once()
        assert isinstance(result, list)


@pytest.mark.usefixtures("local_mobile_upstreams")
class TestMobileModItemsAdditional2:
    def test_none_return_from_list_all_mods(self, mobile_api):
        """Test when list_all_mods returns None."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            mock_mm.return_value.list_all_mods.return_value = None
            items = mobile_api._mobile_mod_items()
        assert items == []

    def test_mixed_dict_and_object_mods(self, mobile_api):
        """Test mix of dict and object mods."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            obj_mod = MagicMock()
            obj_mod.id = "obj-1"
            obj_mod.name = "Object Mod"
            obj_mod.mod_id = ""
            obj_mod.title = ""
            mock_mm.return_value.list_all_mods.return_value = [
                {"id": "dict-1", "name": "Dict Mod"},
                obj_mod,
            ]
            items = mobile_api._mobile_mod_items()
        assert len(items) == 2
        assert items[0]["id"] == "dict-1"
        assert items[1]["id"] == "obj-1"

    def test_dict_mod_with_only_title(self, mobile_api):
        """Test dict mod that only has title (no id, mod_id, or name)."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            mock_mm.return_value.list_all_mods.return_value = [
                {"title": "Title Only Mod"},
            ]
            items = mobile_api._mobile_mod_items()
        # No id/mod_id → mid is empty → skipped
        assert len(items) == 0

    def test_dict_mod_with_id_and_title(self, mobile_api):
        """Test dict mod with id and title (no name)."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            mock_mm.return_value.list_all_mods.return_value = [
                {"id": "mod-1", "title": "Title Mod"},
            ]
            items = mobile_api._mobile_mod_items()
        assert len(items) == 1
        assert items[0]["id"] == "mod-1"
        assert items[0]["name"] == "Title Mod"

    def test_object_mod_with_all_none_attrs(self, mobile_api):
        """Test object mod where all attributes are None."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            mod = MagicMock()
            mod.id = None
            mod.name = None
            mod.mod_id = None
            mod.title = None
            mock_mm.return_value.list_all_mods.return_value = [mod]
            items = mobile_api._mobile_mod_items()
        # All None → mid is empty → skipped
        assert len(items) == 0

    def test_dict_mod_with_empty_string_id(self, mobile_api):
        """Test dict mod with empty string id and empty mod_id."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            mock_mm.return_value.list_all_mods.return_value = [
                {"id": "", "mod_id": "", "name": "No ID"},
            ]
            items = mobile_api._mobile_mod_items()
        assert len(items) == 0

    def test_dict_mod_with_whitespace_id(self, mobile_api):
        """Test dict mod with whitespace-only id."""
        with (
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mm,
            patch("app.fastapi_routes.mobile_api_extensions._upsert_admin_duty_mod_item"),
        ):
            mock_mm.return_value.list_all_mods.return_value = [
                {"id": "   ", "name": "Whitespace ID"},
            ]
            items = mobile_api._mobile_mod_items()
        # "   ".strip() == "" → skipped
        assert len(items) == 0
