#!/usr/bin/env python3
"""Mod SSOT 统一派发入口（唯一源 = xc/mods）。

SSOT: xc/mods（唯一编辑源）
旧安装平铺目录: xc/XCAGI/mods，由本脚本从编辑源单向生成。

历史双副本 mods-admin-runtime 已移除（前端统一只读 mods/，见
frontend/src/constants/mod{Route,PhysicalView}Glob.*、router/registerModRoutes.ts、
router/modViews.ts）；冲突渠道 sync-admin-mod-runtime.sh /
sync-enterprise-mod-seeds.sh 已删除。

用法:
  python scripts/dev/mods_ssot.py sync              # 全量同步 SSOT → XCAGI/mods
  python scripts/dev/mods_ssot.py sync --dry-run
  python scripts/dev/mods_ssot.py sync --mod attendance-industry
  python scripts/dev/mods_ssot.py check             # 检查漂移（CI / 发版前）
"""

from __future__ import annotations

import argparse
import filecmp
import hashlib
import json
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SSOT_ROOT = ROOT / "mods"
EXPORT_ROOT = ROOT / "XCAGI" / "mods"

SKIP_DIR_NAMES = frozenset({"__pycache__", "node_modules", ".git", "docs"})
SKIP_FILE_NAMES = frozenset({".DS_Store"})
# Binary data files ignored by XCAGI/.gitignore (*.xlsx, etc.) — skip in diff check
SKIP_SUFFIXES = frozenset({".xlsx", ".xls", ".csv.gz"})

# Legacy flat installations can request these projections with sync. The host,
# Vite, and the desktop packager all read the editing sources directly.
ON_DEMAND_EXPORT_MODS = frozenset(
    {
        "attendance-industry",
        "kellai",
        "x-live-studio",
        "xcagi-workflow-employee-label-print",
        "xcagi-workflow-employee-real-phone",
        "xcagi-workflow-employee-receipt-confirm",
        "xcagi-workflow-employee-shipment-mgmt",
    }
)


def _store_employee_ids() -> frozenset[str]:
    # Legacy script-only workspaces lack the roster. Reserve the storefront
    # namespace only within its employee source directory in those workspaces.
    roster = ROOT / "config" / "duty_roster.json"
    if roster.is_file():
        doc = json.loads(roster.read_text(encoding="utf-8"))
        owners = doc.get("management_skill_owners")
        if owners is not None:
            if not isinstance(owners, dict):
                raise ValueError("management_skill_owners must map retired roles to active employees")
            return frozenset(f"store-{skill}" for skill in owners)
    return frozenset(
        path.parent.name for path in (SSOT_ROOT / "employees").glob("store-*/manifest.json")
    )


# These packages reach the customer through the signed Mod installer.
SOURCE_ONLY_MODS = frozenset(
    {
        "sunbird-attendance-custom",
        "xcagi-oa",
        "xcagi-hrm",
        "xcagi-bi",
        "xcagi-qms",
        "xcagi-crm",
        "xcagi-pms",
        "xcagi-crm-after-sales",
        "xcagi-crm-sales-planning",
        "xcagi-wms",
        "xcagi-fms",
        "xcagi-tms",
        "xcagi-data-key-audit",
        "xcagi-scm",
        "xcagi-mes",
        "xcagi-long-recorder",
    }
) | _store_employee_ids()

# debt19 (#2631): XCAGI dual-tree shrink — SSOT remains xc/mods; these mods intentionally
# have no xc/XCAGI/mods export (avoids blueprints.py / dual-copy growth).
NO_XCAGI_EXPORT_MODS = frozenset(
    {
        "accessories-packaging-industry",
        "software-information-industry",
        "ai-data-industry",
        "internet-platform-industry",
        "telecom-infrastructure-industry",
        "culture-media-industry",
        "advertising-creative-industry",
        "research-technology-industry",
        "general-manufacturing-industry",
        "machinery-equipment-industry",
        "electronics-appliance-industry",
        "automotive-components-industry",
        "new-energy-equipment-industry",
        "wholesale-distribution-industry",
        "ecommerce-retail-industry",
        "chain-retail-industry",
        "import-export-industry",
        "supply-chain-trade-industry",
        "automotive-sales-service-industry",
        "agricultural-products-distribution-industry",
        "logistics-transport-industry",
        "warehousing-distribution-industry",
        "agriculture-planting-industry",
        "forestry-livestock-fisheries-industry",
        "energy-power-industry",
        "environment-water-industry",
        "mining-resources-industry",
        "restaurant-dining-industry",
        "hotel-accommodation-industry",
        "tourism-sports-venue-industry",
        "resident-repair-industry",
        "beauty-wellness-industry",
        "housekeeping-community-industry",
        "construction-engineering-industry",
        "installation-maintenance-industry",
        "real-estate-development-industry",
        "property-management-industry",
        "interior-design-renovation-industry",
        "building-materials-distribution-industry",
        "healthcare-service-industry",
        "education-training-industry",
        "eldercare-nursing-industry",
        "social-work-service-industry",
        "government-public-service-industry",
        "association-social-organization-industry",
        "industrial-park-services-industry",
        "public-facility-operations-industry",
        "business-services-industry",
        "management-consulting-industry",
        "accounting-tax-services-industry",
        "legal-services-industry",
        "human-resources-services-industry",
        "financial-insurance-services-industry",
        "asset-rental-services-industry",
        "event-convention-services-industry",
        "coating-industry",
        "chemical-materials-industry",
        "food-beverage-industry",
        "textile-apparel-industry",
        "pharma-medical-industry",
        "packaging-printing-industry",
        "home-furniture-industry",
        "lan-gate-ai-employee",
        "sz-qsm-pro",
        "taiyangniao-pro",
        "xcagi-approval-bridge",
        "xcagi-core-workflow-employees",
        "xcagi-customer-service-bridge",
        "xcagi-erp-domain-bridge",
        "xcagi-lan-license-bridge",
        "xcagi-model-payment-bridge",
        "xcagi-neuro-bus-bridge",
        "xcagi-office-employee-pack-bridge",
        "xcagi-planner-bridge",
        "xcagi-planner-excel-tools",
        "xcagi-workflow-visualization-bridge",
    }
)


def _skip_path(rel: Path) -> bool:
    if rel.name in SKIP_FILE_NAMES:
        return True
    if rel.suffix in (".pyc", *SKIP_SUFFIXES):
        return True
    return any(part in SKIP_DIR_NAMES for part in rel.parts)


def _mod_directories(root: Path) -> Iterator[Path]:
    """Enumerate editable packages or flat projections, excluding employee packs."""
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(("_", ".")):
            continue
        if (entry / "manifest.json").is_file():
            yield entry
        else:
            for child in sorted(entry.iterdir()):
                if not child.name.startswith(("_", ".")) and (child / "manifest.json").is_file():
                    yield child


def list_mod_ids(root: Path) -> list[str]:
    return [path.name for path in _mod_directories(root)]


def _source_index() -> dict[str, Path]:
    sources: dict[str, Path] = {}
    for path in _mod_directories(SSOT_ROOT):
        mod_id = path.name
        if mod_id in sources:
            raise ValueError(f"Mod {mod_id} 有多个编辑源: {sources[mod_id]}、{path}")
        manifest = path / "manifest.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise ValueError(f"无法读取 Mod 清单: {manifest}") from exc
        if not isinstance(data, dict) or data.get("id") != mod_id:
            raise ValueError(f"Mod 清单 ID 与源码目录不符: {manifest}")
        sources[mod_id] = path
    return sources


def find_source_dir(mod_id: str) -> Path | None:
    return _source_index().get(mod_id)


def iter_relative_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if not root.is_dir():
        return files
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if _skip_path(rel):
            continue
        files[rel.as_posix()] = path
    return files


def file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def compare_mod(
    mod_id: str, *, export_root: Path = EXPORT_ROOT, sources: dict[str, Path] | None = None
) -> list[str]:
    src = (sources if sources is not None else _source_index()).get(mod_id)
    dst = export_root / mod_id
    issues: list[str] = []
    if src is None or not src.is_dir():
        issues.append(f"{mod_id}: SSOT 目录不存在")
        return issues
    if mod_id in SOURCE_ONLY_MODS:
        if dst.exists():
            issues.append(f"{mod_id}: 独立安装包源码不得导出到 XCAGI/mods")
        return issues
    if mod_id in NO_XCAGI_EXPORT_MODS:
        if dst.exists():
            issues.append(
                f"{mod_id}: debt19 禁止导出到 XCAGI/mods（请删除导出副本，SSOT 仅 xc/mods）"
            )
        return issues
    if not dst.is_dir():
        issues.append(f"{mod_id}: 导出副本缺失（请运行 sync）")
        return issues

    src_files = iter_relative_files(src)
    dst_files = iter_relative_files(dst)

    for rel in sorted(set(src_files) - set(dst_files)):
        issues.append(f"{mod_id}: 导出副本缺少 {rel}")
    for rel in sorted(set(dst_files) - set(src_files)):
        issues.append(f"{mod_id}: 导出副本多余 {rel}")
    for rel in sorted(set(src_files) & set(dst_files)):
        if file_digest(src_files[rel]) != file_digest(dst_files[rel]):
            issues.append(f"{mod_id}: 内容不一致 {rel}")
    return issues


def sync_mod(
    mod_id: str,
    *,
    dry_run: bool,
    prune: bool,
    export_root: Path = EXPORT_ROOT,
    sources: dict[str, Path] | None = None,
) -> None:
    if mod_id in SOURCE_ONLY_MODS:
        raise SystemExit(f"独立安装的 Mod 不允许导出到 XCAGI/mods: {mod_id}")
    if mod_id in NO_XCAGI_EXPORT_MODS:
        raise SystemExit(f"debt19: Mod 不允许导出到 XCAGI/mods: {mod_id}")
    src = (sources if sources is not None else _source_index()).get(mod_id)
    dst = export_root / mod_id
    if src is None or not src.is_dir():
        raise SystemExit(f"SSOT 中无 Mod 目录: {mod_id}")
    if not (src / "manifest.json").is_file():
        raise SystemExit(f"缺少 manifest.json: {src / 'manifest.json'}")

    if dry_run:
        print(f"[dry-run] sync {src} -> {dst}")
    else:
        dst.mkdir(parents=True, exist_ok=True)

    src_files = iter_relative_files(src)
    dst_files = iter_relative_files(dst) if dst.is_dir() else {}

    for rel, src_path in sorted(src_files.items()):
        target = dst / rel
        if dry_run:
            if rel not in dst_files:
                print(f"[dry-run] + {mod_id}/{rel}")
            elif file_digest(src_path) != file_digest(dst_files[rel]):
                print(f"[dry-run] ~ {mod_id}/{rel}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or not filecmp.cmp(src_path, target, shallow=False):
            shutil.copy2(src_path, target)

    if prune:
        for rel in sorted(set(dst_files) - set(src_files)):
            extra = dst / rel
            if dry_run:
                print(f"[dry-run] - {mod_id}/{rel}")
            elif extra.is_file():
                extra.unlink()


def employee_projections() -> Iterator[tuple[Path, bytes]]:
    """Standalone containers and independently pinned Mods cannot import host code."""
    adapter = ROOT / "app/application/employee_runtime/config_v2_adapter.py"
    store = ROOT.parent / "成都修茈科技有限公司/MODstore_deploy/modstore_server"
    if store.is_dir():
        yield store / "employee_config_v2_adapter.py", (
            b"# Standalone copy of app/application/employee_runtime/config_v2_adapter.py.\n"
            b"# Refresh with: python scripts/dev/mods_ssot.py project-employees\n"
            + adapter.read_bytes()
        )

    # Keep published bytes and all per-package hash checks intact. The reference
    # blueprint owns the implementation, each manifest owns its identity.
    prefix = "xcagi-workflow-employee-"
    root = SSOT_ROOT / "employees"
    reference = root / (prefix + "label-print") / "backend/blueprints.py"
    if not reference.is_file():
        return
    template = reference.read_text(encoding="utf-8").splitlines(keepends=True)
    for slug in ("real-phone", "receipt-confirm", "shipment-mgmt"):
        package = root / (prefix + slug)
        manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
        values = {
            "MOD_ID": manifest["id"],
            "EMPLOYEE_ID": slug.replace("-", "_"),
            "EMPLOYEE_STEM": slug.replace("-", "_"),
            "EMPLOYEE_LABEL": manifest["name"],
        }
        lines = []
        for line in template:
            key = line.partition(" = ")[0]
            if key in values:
                line = f"{key} = {json.dumps(values[key], ensure_ascii=False)}\n"
            lines.append(line)
        yield package / "backend/blueprints.py", "".join(lines).encode("utf-8")


def _employee_changes() -> Iterator[tuple[Path, bytes]]:
    for path, expected in employee_projections():
        if not path.is_file() or path.read_bytes() != expected:
            yield path, expected


def cmd_check(mod_ids: list[str], sources: dict[str, Path]) -> int:
    if not SSOT_ROOT.is_dir():
        print(f"SSOT 根目录不存在: {SSOT_ROOT}", file=sys.stderr)
        return 2
    targets = mod_ids or sorted(sources.keys() | ON_DEMAND_EXPORT_MODS)
    issues: list[str] = []
    if not mod_ids and (count := sum(1 for _ in _employee_changes())):
        issues.append(f"{count} 份员工包副本漂移，请运行 mods_ssot.py project-employees")
    with tempfile.TemporaryDirectory() as temporary:
        for mod_id in targets:
            root = EXPORT_ROOT
            destination = root / mod_id
            if mod_id in ON_DEMAND_EXPORT_MODS and (
                not destination.exists()
                or (destination.is_dir() and not iter_relative_files(destination))
            ):
                # Git can leave bytecode behind when updating an old checkout.
                # Any actual package files still require in-place verification.
                root = Path(temporary)
                if mod_id in sources:
                    sync_mod(mod_id, dry_run=False, prune=False, export_root=root, sources=sources)
            issues.extend(compare_mod(mod_id, export_root=root, sources=sources))

    export_only = sorted(set(list_mod_ids(EXPORT_ROOT)) - sources.keys())
    for mod_id in export_only:
        issues.append(f"{mod_id}: 仅存在于 XCAGI/mods（SSOT 中无此 Mod，应删除或移回 mods/）")

    if issues:
        print("Mod SSOT 漂移（请改 xc/mods 后运行 mods_ssot.py sync）：", file=sys.stderr)
        for line in issues:
            print(f"  - {line}", file=sys.stderr)
        return 1

    print(
        f"Mod SSOT 一致：{len(targets)} 个 Mod（{SSOT_ROOT.name} → {EXPORT_ROOT.relative_to(ROOT)}）"
    )
    return 0


def cmd_sync(mod_ids: list[str], sources: dict[str, Path], *, dry_run: bool, prune: bool) -> int:
    if not SSOT_ROOT.is_dir():
        print(f"SSOT 根目录不存在: {SSOT_ROOT}", file=sys.stderr)
        return 2
    targets = mod_ids or [
        mid for mid in sources if mid not in SOURCE_ONLY_MODS and mid not in NO_XCAGI_EXPORT_MODS
    ]
    if not targets:
        print("SSOT 下未发现带 manifest.json 的 Mod", file=sys.stderr)
        return 2

    for mod_id in targets:
        sync_mod(mod_id, dry_run=dry_run, prune=prune, sources=sources)

    if dry_run:
        print(f"[dry-run] 将同步 {len(targets)} 个 Mod")
    else:
        print(f"已同步 {len(targets)} 个 Mod: {SSOT_ROOT.name} → {EXPORT_ROOT.relative_to(ROOT)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="FHD Mod SSOT：mods/ 为唯一编辑源，XCAGI/mods 为导出副本。"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="检查 SSOT 与导出副本是否一致")
    check_p.add_argument(
        "--mod", action="append", dest="mods", metavar="MOD_ID", help="仅检查指定 Mod"
    )

    sync_p = sub.add_parser("sync", help="将 xc/mods 同步到 xc/XCAGI/mods")
    sync_p.add_argument(
        "--mod", action="append", dest="mods", metavar="MOD_ID", help="仅同步指定 Mod"
    )
    sync_p.add_argument("--dry-run", action="store_true", help="只打印将变更的文件")
    sync_p.add_argument(
        "--prune",
        action="store_true",
        help="删除导出副本中 SSOT 已不存在的文件（默认只增改不删）",
    )

    sub.add_parser("project-employees", help="从宿主转换器和员工清单生成独立发行副本")
    args = parser.parse_args(argv)
    if args.command == "project-employees":
        updated = 0
        for path, content in _employee_changes():
            path.write_bytes(content)
            updated += 1
        print(f"已更新 {updated} 份员工包副本")
        return 0
    mod_ids = list(args.mods or [])

    try:
        sources = _source_index()
    except (ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.command == "check":
        return cmd_check(mod_ids, sources)
    if args.command == "sync":
        return cmd_sync(mod_ids, sources, dry_run=args.dry_run, prune=args.prune)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
