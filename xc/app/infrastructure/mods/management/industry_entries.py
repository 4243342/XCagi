"""Resolve an installed industry manifest to a host-owned business API."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

ENTRY = "industry_business"
_TECH_CONTRACT = "config/business.json"
_RECORDS = frozenset({"construction_business", "service_business", "public_service_workspace"})
_HOST_ENGINES = _RECORDS | {"quantity_handover", "manufacturing_handover", "business_contract"}


@dataclass(frozen=True)
class IndustryBusinessEntry:
    mod_id: str
    manifest_path: Path
    engine: str

    def register_fastapi_routes(self, app, mod_id: str) -> None:
        if mod_id != self.mod_id:
            raise ValueError("Industry backend identity mismatch")
        if self.engine in _RECORDS:
            from app.mod_sdk.construction_business import register_workspace_routes

            register_workspace_routes(app, mod_id, self.manifest_path, config_key=self.engine)
        elif self.engine == "business_contract":
            from app.mod_sdk.technology_workspace import register_workspace_routes

            register_workspace_routes(app, mod_id, _technology_contract(self.manifest_path.parent))
        elif self.engine in {"quantity_handover", "manufacturing_handover"}:
            from app.mod_sdk.industry_handover import register_handover

            register_handover(app, mod_id, self.manifest_path)
            if mod_id == "ecommerce-retail-industry":
                from app.mod_sdk.ecommerce_fulfillment import register_ecommerce_fulfillment

                register_ecommerce_fulfillment(app, mod_id)
            if self.engine == "manufacturing_handover":
                from app.mod_sdk.manufacturing_industry import (
                    register_industry_manufacturing_routes,
                )

                register_industry_manufacturing_routes(app, mod_id)
        else:
            raise ValueError("Unknown host industry backend")


def _technology_contract(root: Path) -> Path:
    from .paths import trusted_child_path, trusted_relative_file

    location = trusted_relative_file(str(root), _TECH_CONTRACT, trusted_child_path)
    if location is None:
        raise ValueError("Technology business contract missing")
    return Path(location)


def load_industry_business_entry(mod_path: str, mod_id: str) -> IndustryBusinessEntry:
    """Select only the engine assigned to this industry and package by the host catalogue."""
    from app.mod_sdk.industry_baseline import load_industry_baseline_document

    from .paths import trusted_child_path

    root = Path(mod_path)
    raw_path = trusted_child_path(str(root), "manifest.json", directory=False)
    if root.is_symlink() or raw_path is None:
        raise ValueError("Industry business manifest missing")
    path = Path(raw_path)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict) or manifest.get("id") != mod_id
        or manifest.get("backend") != {"entry": ENTRY} or manifest.get("hooks")
        or not isinstance(manifest.get("industry"), dict)
    ):
        raise ValueError("Invalid declarative industry backend")
    packages = load_industry_baseline_document().get("industry_packages", {})
    industry_id = manifest["industry"].get("id")
    if not isinstance(industry_id, str):
        raise ValueError("Invalid industry identifier")
    policy = packages.get(industry_id, {})
    engine = policy.get("business_backend")
    if policy.get("mod_id") != mod_id or engine not in _HOST_ENGINES:
        raise ValueError("Industry and package are not assigned a host business backend")
    required = "quantity_handover" if engine == "manufacturing_handover" else engine
    if engine == "business_contract":
        if manifest.get(required) != _TECH_CONTRACT:
            raise ValueError("Unexpected technology contract path")
        contract = json.loads(_technology_contract(root).read_text(encoding="utf-8"))
        if (
            not isinstance(contract, dict) or contract.get("schema_version") != 1
            or contract.get("mod_id") != mod_id or contract.get("industry_id") != industry_id
        ):
            raise ValueError("Invalid technology contract identity")
    elif not isinstance(manifest.get(required), dict):
        raise ValueError("Industry business configuration missing")
    return IndustryBusinessEntry(mod_id, path, engine)
