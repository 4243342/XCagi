# mypy: disable-error-code="assignment"
"""XC ``packages.json``（Catalog API ``/v1``）与 SQLite ``catalog_items``（市场）的关系与同步。

**市场展示与购买**以 ``catalog_items`` 为准（``api.market_routes``）。**XC 包仓库**使用
``catalog_store`` 的 ``packages.json`` 与 ``catalog_data/files/``。

管理员的历史补录入口按包 ID 插入尚未登记的商品，现有商品和购买关系由 SQL 保持权威。
有多个历史版本时选择唯一最新稳定版，版本或制品身份有歧义时返回错误。新行默认不上架。
"""

from __future__ import annotations

import ast
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from modstore_server.catalog_publication_policy import (
    is_official_public_mod,
    is_private_package,
    stable_version,
)
from modstore_server.catalog_store import files_dir as xc_catalog_files_dir
from modstore_server.catalog_store import load_store
from modstore_server.enterprise_entitlements import ENTERPRISE_ASSIGNABLE_MODS
from modstore_server.models import CatalogItem


def market_catalog_files_dir() -> Path:
    return xc_catalog_files_dir()


def _commerce_price(commerce: Any) -> float:
    if not isinstance(commerce, dict):
        return 0.0
    mode = str(commerce.get("mode") or "free").strip().lower()
    if mode == "free":
        return 0.0
    try:
        return float(commerce.get("price") or commerce.get("amount") or 0)
    except (TypeError, ValueError):
        return 0.0


def normalize_industry(raw: Any) -> str:
    """Keep the varchar(64) market facet bounded without truncating semantics."""
    if isinstance(raw, str) and raw.strip().startswith("{"):
        # Failed early clients persisted str(dict) in packages.json. Parse both
        # JSON and Python literals as data; never evaluate the legacy value.
        candidate = raw.strip()
        try:
            raw = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            try:
                raw = ast.literal_eval(candidate)
            except (ValueError, SyntaxError):
                pass
    if isinstance(raw, dict):
        raw = raw.get("id") or raw.get("name")
    value = str(raw or "通用").strip() or "通用"
    if len(value) > 64:
        raise ValueError("industry must be a string or object id/name of at most 64 characters")
    return value


def _package_fields(r: Dict[str, Any]) -> dict[str, Any]:
    return {
        "version": str(r.get("version") or "").strip(),
        "name": (str(r.get("name") or r["id"]).strip() or r["id"])[:256],
        "description": str(r.get("description") or "")[:8000],
        "price": _commerce_price(r.get("commerce")),
        "artifact": str(r.get("artifact") or "mod").strip() or "mod",
        "industry": normalize_industry(r.get("industry")),
        "stored_filename": str(r.get("stored_filename") or "").strip(),
        "sha256": str(r.get("sha256") or "").strip(),
    }


def upsert_catalog_item_from_xc_package_dict(
    session, r: Dict[str, Any], *, author_id: Optional[int] = None
) -> None:
    """Apply a normal publication to its one-row SQL listing."""
    pkg_id = str(r.get("id") or "").strip()
    if not pkg_id or not str(r.get("version") or "").strip():
        return
    fields = _package_fields(r)
    row = session.query(CatalogItem).filter(CatalogItem.pkg_id == pkg_id).first()
    if not row:
        row = CatalogItem(pkg_id=pkg_id, author_id=author_id, is_public=False)
        if (
            author_id is None
            and pkg_id in ENTERPRISE_ASSIGNABLE_MODS
            and is_official_public_mod(r)
            and not r.get("license_scope")
        ):
            row.license_scope = "enterprise"
        session.add(row)
    elif author_id is not None:
        row.author_id = author_id
    for key, value in fields.items():
        setattr(row, key, value)


def _historical_candidate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [
        row
        for row in rows
        if not is_private_package(row)
        and not str(row["version"]).strip().startswith("draft-")
        and str(row.get("release_channel") or "stable") == "stable"
    ]
    if not rows:
        raise ValueError("缺少可补录的稳定版本")
    if len(rows) == 1:
        return rows[0]
    # Existing single-version legacy identifiers can be preserved. Where
    # versions compete, never elect the order of the JSON file as authority.
    try:
        versions = [stable_version(row["version"]) for row in rows]
    except ValueError as exc:
        raise ValueError("历史版本顺序不明确") from exc
    newest = max(versions)
    matches = [row for row, version in zip(rows, versions) if version == newest]
    if any(row != matches[0] for row in matches[1:]):
        raise ValueError("同版本存在不同商品记录")
    return matches[0]


def sync_packages_json_to_catalog_items(session, *, admin_user_id: int) -> Dict[str, Any]:
    """Backfill missing private SQL rows without rewriting an existing listing."""
    inserted = skipped = 0
    errors: list[str] = []
    candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in load_store().get("packages") or []:
        if isinstance(row, dict) and row.get("version"):
            pkg_id = str(row.get("id") or "").strip()
            if pkg_id:
                candidates[pkg_id].append(row)
    for pkg_id, rows in sorted(candidates.items()):
        existing = session.query(CatalogItem.id).filter_by(pkg_id=pkg_id)
        if existing.first() is not None:
            skipped += 1
            continue
        try:
            candidate = _historical_candidate(rows)
            fields = _package_fields(candidate)
        except ValueError as exc:
            errors.append(f"{pkg_id}: {exc}")
            continue
        # Both supported stores implement this as one insert guarded by the
        # pkg_id unique index. Competing publications retain all their fields.
        factory = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        statement = (
            factory(CatalogItem)
            .values(
                pkg_id=pkg_id,
                author_id=admin_user_id,
                is_public=False,
                **fields,
            )
            .on_conflict_do_nothing(index_elements=["pkg_id"])
            .returning(CatalogItem.id)
        )
        changed = session.execute(statement).scalar_one_or_none() is not None
        if changed:
            inserted += 1
        else:
            skipped += 1
    return {"inserted": inserted, "skipped_existing": skipped, "errors": errors}
