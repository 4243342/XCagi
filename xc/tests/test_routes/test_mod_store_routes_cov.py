"""Local and remote package metadata, search filters and catalog mappings."""

from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

from tests.fixtures.mod_store_routes import load_store_routes

store_routes = load_store_routes(market_session=True)


class TestIsExtensionRow:
    def test_empty_id_returns_false(self):
        assert store_routes._is_extension_row({}) is False

    def test_all_id_returns_false(self):
        assert store_routes._is_extension_row({"id": "all"}) is False

    def test_ALL_upper_returns_false(self):
        assert store_routes._is_extension_row({"id": "ALL"}) is False

    def test_category_type_returns_false(self):
        assert store_routes._is_extension_row({"id": "x", "type": "category"}) is False

    def test_template_type_returns_false(self):
        assert store_routes._is_extension_row({"id": "x", "type": "template"}) is False

    def test_shell_seed_type_returns_false(self):
        assert store_routes._is_extension_row({"id": "x", "type": "shell_seed"}) is False

    def test_valid_mod_returns_true(self):
        assert store_routes._is_extension_row({"id": "my-mod", "type": "mod"}) is True

    def test_no_type_defaults_to_mod_true(self):
        assert store_routes._is_extension_row({"id": "my-mod"}) is True


class TestItemToModInfo:
    def test_installed_employee_uses_installed_manifest_fields(self, tmp_path, monkeypatch):
        pack_id = "lan-gate-ai-employee"
        manifest = {
            "id": pack_id,
            "name": "Custom installed name",
            "version": "7.3",
            "dependencies": {"xcagi": ">=7.0", "extra": "1.5"},
        }
        package = tmp_path / "employees" / pack_id
        package.mkdir(parents=True)
        (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        legacy = tmp_path / "catalog.json"
        legacy.write_text(
            json.dumps([{"id": "old-module", "name": "Old", "dependencies": ["old-format"]}]),
            encoding="utf-8",
        )
        monkeypatch.setenv("XCAGI_MODS_DIR", str(tmp_path))
        monkeypatch.setenv("FHD_SHELL_MODS_JSON", str(legacy))
        installed = store_routes._installed_by_id()
        row = installed[pack_id]
        assert (row.get("artifact"), row.get("store_collection")) == (
            "employee_pack",
            "workflow_employee",
        )
        assert row["dependencies"] == manifest["dependencies"]
        assert (row["name"], row["version"], row["is_installed"], row["package_file"]) == (
            manifest["name"],
            manifest["version"],
            True,
            None,
        )
        assert installed["old-module"]["dependencies"] == {}
        assert installed["old-module"].get("artifact") != "employee_pack"

    def test_empty_fields_get_defaults(self):
        result = store_routes._item_to_mod_info({})
        assert result["name"] == "未命名"
        assert result["version"] == "1.0.0"
        assert result["author"] == "—"
        assert result["description"] == ""
        assert result["source"] == "local"

    def test_populated_fields_pass_through(self):
        d = {
            "id": "foo",
            "name": "Foo Mod",
            "version": "2.3",
            "author": "Alice",
            "description": "Cool",
        }
        result = store_routes._item_to_mod_info(d)
        assert result["id"] == "foo"
        assert result["name"] == "Foo Mod"
        assert result["version"] == "2.3"
        assert result["author"] == "Alice"
        assert result["description"] == "Cool"


class TestAllRows:
    def test_returns_empty_list_on_recoverable_error(self):
        # list_mod_items is imported directly into _mod at module level
        with patch.object(store_routes, "list_mod_items", MagicMock(side_effect=OSError("disk error"))):
            result = store_routes._all_rows()
        assert result == []

    def test_returns_rows_on_success(self):
        fake_item = MagicMock()
        fake_item.model_dump.return_value = {"id": "mod-a", "name": "Mod A"}
        with patch.object(store_routes, "list_mod_items", MagicMock(return_value=[fake_item])):
            result = store_routes._all_rows()
        assert len(result) == 1
        assert result[0]["id"] == "mod-a"


class TestInstalledById:
    def test_filters_to_installed_only(self):
        rows = [
            {"id": "a", "is_installed": True},
            {"id": "b", "is_installed": False},
            {"id": "c", "is_installed": True},
        ]
        with patch.object(store_routes, "_all_rows", return_value=rows):
            result = store_routes._installed_by_id()
        assert set(result.keys()) == {"a", "c"}
        assert "b" not in result


class TestRemoteToModInfo:
    def _call(self, d, installed_ids=None):
        return store_routes._remote_to_mod_info(d, installed_ids or set())

    def test_no_commerce_dict_gets_empty(self):
        info = self._call({"id": "m1", "commerce": "not-a-dict"})
        assert info["commerce"] == {}

    def test_commerce_dict_passed_through(self):
        info = self._call({"id": "m1", "commerce": {"seller": "Bob", "collection": "premium"}})
        assert info["commerce"]["seller"] == "Bob"

    def test_store_collection_from_commerce(self):
        old = sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection
        sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = MagicMock(
            return_value=""
        )
        try:
            info = self._call({"id": "m1", "commerce": {"collection": "premium"}})
        finally:
            sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = old
        assert info["store_collection"] == "premium"

    def test_store_collection_from_top_level(self):
        old = sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection
        sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = MagicMock(
            return_value=""
        )
        try:
            info = self._call({"id": "m1", "store_collection": "basic"})
        finally:
            sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = old
        assert info["store_collection"] == "basic"

    def test_dependencies_dict_passed_through(self):
        info = self._call({"id": "m1", "dependencies": {"dep-a": "1.0"}})
        assert info["dependencies"] == {"dep-a": "1.0"}

    def test_dependencies_non_dict_becomes_empty(self):
        info = self._call({"id": "m1", "dependencies": ["dep-a"]})
        assert info["dependencies"] == {}

    def test_is_installed_true_when_in_installed_ids(self):
        info = self._call({"id": "m1"}, installed_ids={"m1"})
        assert info["is_installed"] is True

    def test_is_installed_false_when_not_in_installed_ids(self):
        info = self._call({"id": "m1"}, installed_ids=set())
        assert info["is_installed"] is False

    def test_store_collection_falls_back_to_catalog_store_collection(self):
        """Branch where store_collection empty → calls catalog_store_collection."""
        old = sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection
        sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = MagicMock(
            return_value="inferred"
        )
        try:
            info = self._call({"id": "m1"})
        finally:
            sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = old
        assert info["store_collection"] == "inferred"


class TestFilterRows:
    _ROWS = [
        {
            "id": "a",
            "name": "Alpha",
            "description": "First",
            "author": "Alice",
            "is_installed": True,
        },
        {
            "id": "b",
            "name": "Beta",
            "description": "Second",
            "author": "Bob",
            "is_installed": False,
        },
        {
            "id": "c",
            "name": "Gamma",
            "description": "Third",
            "author": "Alice",
            "is_installed": True,
        },
    ]

    def test_no_filters_returns_all(self):
        out = store_routes._filter_rows(self._ROWS)
        assert len(out) == 3

    def test_q_filter_by_name(self):
        out = store_routes._filter_rows(self._ROWS, q="alpha")
        assert len(out) == 1 and out[0]["id"] == "a"

    def test_q_filter_by_id(self):
        out = store_routes._filter_rows(self._ROWS, q="b")
        assert any(r["id"] == "b" for r in out)

    def test_q_filter_by_description(self):
        out = store_routes._filter_rows(self._ROWS, q="third")
        assert len(out) == 1 and out[0]["id"] == "c"

    def test_author_filter(self):
        out = store_routes._filter_rows(self._ROWS, author="Alice")
        assert all(r["author"] == "Alice" for r in out)
        assert len(out) == 2

    def test_installed_true(self):
        out = store_routes._filter_rows(self._ROWS, installed=True)
        assert all(r["is_installed"] for r in out)
        assert len(out) == 2

    def test_installed_false(self):
        out = store_routes._filter_rows(self._ROWS, installed=False)
        assert all(not r["is_installed"] for r in out)
        assert len(out) == 1

    def test_q_empty_string_ignored(self):
        out = store_routes._filter_rows(self._ROWS, q="  ")
        assert len(out) == 3

    def test_author_empty_string_ignored(self):
        out = store_routes._filter_rows(self._ROWS, author="  ")
        assert len(out) == 3


class TestSafeText:
    def test_none_returns_empty(self):
        assert store_routes._safe_text(None) == ""

    def test_empty_string_returns_empty(self):
        assert store_routes._safe_text("") == ""

    def test_actual_string(self):
        assert store_routes._safe_text("  hello  ") == "hello"

    def test_number(self):
        assert store_routes._safe_text(42) == "42"


class TestSplitPackageFile:
    def test_with_colon(self):
        mid, ver = store_routes._split_package_file("my-mod:1.2.3")
        assert mid == "my-mod"
        assert ver == "1.2.3"

    def test_without_colon(self):
        mid, ver = store_routes._split_package_file("my-mod")
        assert mid == "my-mod"
        assert ver == ""

    def test_empty(self):
        mid, ver = store_routes._split_package_file("")
        assert mid == ""
        assert ver == ""


class TestBodyValue:
    def test_json_body_returns_key(self):
        req = MagicMock()
        req.headers = {"content-type": "application/json"}
        req.json = AsyncMock(return_value={"mod_id": " abc "})
        result = asyncio.run(store_routes._body_value(req, "mod_id"))
        assert result == "abc"

    def test_json_body_non_dict_returns_default(self):
        req = MagicMock()
        req.headers = {"content-type": "application/json"}
        req.json = AsyncMock(return_value="not a dict")
        result = asyncio.run(store_routes._body_value(req, "mod_id"))
        assert result == ""

    def test_form_body_returns_key(self):
        req = MagicMock()
        req.headers = {"content-type": "application/x-www-form-urlencoded"}
        req.form = AsyncMock(return_value={"mod_id": "xyz"})
        result = asyncio.run(store_routes._body_value(req, "mod_id"))
        assert result == "xyz"

    def test_recoverable_exception_returns_default(self):
        req = MagicMock()
        req.headers = {"content-type": "application/json"}
        req.json = AsyncMock(side_effect=ValueError("bad json"))
        result = asyncio.run(store_routes._body_value(req, "mod_id", default="fallback"))
        assert result == "fallback"


class TestRequestPayload:
    def test_json_dict_body(self):
        req = MagicMock()
        req.headers = {"content-type": "application/json"}
        req.json = AsyncMock(return_value={"key": "value"})
        result = asyncio.run(store_routes._request_payload(req))
        assert result == {"key": "value"}

    def test_json_non_dict_body_returns_empty(self):
        req = MagicMock()
        req.headers = {"content-type": "application/json"}
        req.json = AsyncMock(return_value=["list"])
        result = asyncio.run(store_routes._request_payload(req))
        assert result == {}

    def test_form_body(self):
        req = MagicMock()
        req.headers = {"content-type": "application/x-www-form-urlencoded"}
        req.form = AsyncMock(return_value={"a": "1", "b": "2"})
        result = asyncio.run(store_routes._request_payload(req))
        assert result["a"] == "1"
        assert result["b"] == "2"

    def test_exception_returns_empty(self):
        req = MagicMock()
        req.headers = {"content-type": "application/json"}
        req.json = AsyncMock(side_effect=ValueError("oops"))
        result = asyncio.run(store_routes._request_payload(req))
        assert result == {}


class TestMapMarketCatalogPage:
    def _setup(self, *, public=True, row_out=None):
        sys.modules["app.application.mod_store_catalog_app"].is_public_catalog_row = MagicMock(
            return_value=public
        )
        sys.modules["app.application.mod_store_catalog_app"].market_item_to_package_row = MagicMock(
            return_value=row_out or {"id": "p1", "commerce": {"collection": "coll"}}
        )
        sys.modules["app.mod_sdk.host_foundation"].catalog_store_collection = MagicMock(
            return_value=""
        )

    def test_non_list_items_returns_empty(self):
        self._setup()
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(
                store_routes._map_market_catalog_page({"items": "not-a-list", "total": 0})
            )
        assert items == []

    def test_non_dict_row_skipped(self):
        self._setup()
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(
                store_routes._map_market_catalog_page({"items": ["string-item"], "total": 1})
            )
        assert items == []

    def test_total_as_int(self):
        self._setup()
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(store_routes._map_market_catalog_page({"items": [], "total": 42}))
        assert total == 42

    def test_total_bad_type_falls_back_to_len(self):
        self._setup()
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(store_routes._map_market_catalog_page({"items": [], "total": "bad"}))
        assert total == 0

    def test_is_public_catalog_row_false_branch(self):
        """Branch: row returned by market_item_to_package_row but is_public_catalog_row=False."""
        self._setup(public=False)
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(
                store_routes._map_market_catalog_page({"items": [{"id": "p1"}], "total": 1})
            )
        assert items == []

    def test_collection_hint_overrides_commerce(self):
        self._setup(row_out={"id": "p1", "commerce": {"collection": "from_commerce"}})
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(
                store_routes._map_market_catalog_page(
                    {"items": [{"id": "p1"}], "total": 1},
                    collection_hint="forced_hint",
                )
            )
        assert len(items) == 1
        assert items[0]["store_collection"] == "forced_hint"

    def test_hint_from_commerce_when_no_collection_hint(self):
        self._setup(row_out={"id": "p1", "commerce": {"collection": "from_commerce"}})
        with patch.object(store_routes, "_installed_by_id", return_value={}):
            items, total = asyncio.run(
                store_routes._map_market_catalog_page(
                    {"items": [{"id": "p1"}], "total": 1},
                    collection_hint="",
                )
            )
        assert len(items) == 1
        assert items[0]["store_collection"] == "from_commerce"


class TestInstalledEmployeePackProjection:
    def test_shell_catalog_merges_installed_employee_packs(self, monkeypatch):
        from types import SimpleNamespace

        from app.shell import mods_catalog

        class Registry:
            def list_for_mods_api(self):
                return [
                    {
                        "id": "office-pack",
                        "name": "Office",
                        "type": "employee_pack",
                        "version": "1.0",
                        "author": "XCAGI",
                        "primary": False,
                        "menu": [],
                        "workflow_employees": [],
                    }
                ]

        monkeypatch.setattr(mods_catalog, "read_manifest_dicts", lambda: [])
        monkeypatch.setattr(mods_catalog, "_load_json_rows", lambda: [])
        monkeypatch.setattr(
            "app.infrastructure.mods.mod_manager.get_mod_manager",
            lambda: SimpleNamespace(mods_root="/tmp/xcagi-employee-pack-test"),
        )
        monkeypatch.setattr(
            "app.infrastructure.mods.employee_registry.get_employee_registry",
            lambda root: Registry(),
        )
        rows = mods_catalog.list_mod_items()
        assert [(row.id, row.type) for row in rows] == [("office-pack", "employee_pack")]

    def test_installed_employee_pack_marks_market_row_installed(self, monkeypatch):
        from app.shell.mods_schemas import ModItem

        item = ModItem(
            id="office-pack",
            name="Office",
            type="employee_pack",
            version="1.0",
            author="XCAGI",
        )
        monkeypatch.setattr(store_routes, "list_mod_items", lambda: [item])
        installed = store_routes._installed_by_id()
        assert "office-pack" in installed
        info = store_routes._remote_to_mod_info(
            {"id": "office-pack", "name": "Office", "version": "1.0"},
            set(installed),
        )
        assert info["is_installed"] is True
