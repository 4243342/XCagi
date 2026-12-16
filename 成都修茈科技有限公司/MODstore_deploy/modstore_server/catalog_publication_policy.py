"""Explicit public classification and ordered stable catalog versions."""

from __future__ import annotations

import json
import re
from typing import Any


def stable_version(value: Any) -> tuple[int, ...]:
    text = str(value or "").strip()
    parts_text = text.split(".")
    if len(parts_text) not in (3, 4):
        raise ValueError("自动发布须使用三段或四段数字稳定版本；源码变更须提升 manifest.version")
    parts: list[int] = []
    for part in parts_text:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
            raise ValueError(
                "自动发布须使用三段或四段数字稳定版本；源码变更须提升 manifest.version"
            )
        parts.append(int(part))
    return tuple(parts) + (0,) * (4 - len(parts))


def is_private_package(record: dict[str, Any]) -> bool:
    return (
        record.get("artifact") == "customer_delivery_seed"
        or str(record.get("visibility") or "").lower() in {"private", "customer", "internal"}
        or record.get("public_listing") is False
        or any(
            record.get(key)
            for key in (
                "customer_account",
                "account_mod_id",
                "owner_id",
                "owner_user_id",
                "customer_id",
                "tenant_id",
            )
        )
    )


def is_official_public_mod(record: dict[str, Any]) -> bool:
    """Match a public module to the official release, never to a display name alone."""
    source = record.get("automation_provenance")
    return (
        record.get("public_listing") is True
        and record.get("artifact", "mod") == "mod"
        and not is_private_package(record)
        and record.get("author") in ("成都修茈科技有限公司", "XCAGI")
        and isinstance(source, dict)
        and source.get("source_repository") == "xcagi/XCagi"
        and bool(record.get("sha256"))
        and source.get("package_sha256") == record["sha256"]
    )


MARKET_PRODUCT_ARTIFACTS = frozenset({"mod", "bundle", "employee_pack"})


def is_market_product_artifact(artifact: Any) -> bool:
    """Legacy bundle is a packaging format, never a third market category."""
    return str(artifact or "").strip().lower() in MARKET_PRODUCT_ARTIFACTS


def require_public_manifest(manifest: dict[str, Any]) -> None:
    if not is_market_product_artifact(manifest.get("artifact") or "mod"):
        raise ValueError("市场仅支持模块和 AI 员工商品；工作流与页面等能力须归入模块或员工")
    if is_private_package(manifest) or manifest.get("public_listing") is not True:
        raise ValueError(
            "通用发布仅接受显式 public_listing=true 的公开包；客户私包须走已绑定 owner 的工单生产中心"
        )


def require_public_commerce_alignment(manifest: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Bind explicitly declared commercial metadata to the signed archive."""
    if "commerce" not in manifest:
        return
    declared = manifest["commerce"]
    submitted = metadata.get("commerce")
    if not isinstance(declared, dict) or not isinstance(submitted, dict):
        raise ValueError("metadata.commerce 与包内 manifest.commerce 不一致")
    try:
        matches = json.dumps(declared, sort_keys=True, allow_nan=False) == json.dumps(
            submitted, sort_keys=True, allow_nan=False
        )
    except (TypeError, ValueError):
        matches = False
    if not matches:
        raise ValueError("metadata.commerce 与包内 manifest.commerce 不一致")
