"""Read-only planning projection of existing public MOD manifests and market metadata.

This is not an entitlement or install catalogue. Only the existing signed
package verification and account-bound delivery path can create install pins.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from modstore_server.catalog_publication_policy import is_private_package, require_public_manifest
from modstore_server.catalog_quality import PUBLIC_OFFICE_EMPLOYEE_PKG_IDS, canonical_display_name
from modstore_server.catalog_store import load_store
from modstore_server.duty_roster import all_planned_employee_ids, is_restricted_market_package
from modstore_server.enterprise_entitlements import ENTERPRISE_ASSIGNABLE_MODS
from modstore_server.host_foundation_pack import (
    HOST_FOUNDATION_EMPLOYEE_PACK_ID,
    is_infrastructure_pkg,
)
from modstore_server.market_catalog_api import _market_catalog_visibility_filters
from modstore_server.models import CatalogItem
from modstore_server.operational_errors import RECOVERABLE_ERRORS
from modstore_server.solution_advisor_catalog import CatalogLookupUnavailable, _terms

_MAX_ROWS = 1024
_MAX_CONTEXT_CHARS = 30000
_LAYERS = ("foundation", "system", "industry", "tools", "_employees", "employees")


_PLAN_TERMS = re.compile(r"^能力：([^；\n]+)；")


_GENERIC = {
    "企业",
    "客户",
    "业务",
    "管理",
    "流程",
    "进行",
    "需要",
    "我们",
    "一个",
    "支持",
    "模块",
    "员工",
    "行业",
    "通用",
    "方案",
    "定制",
    "系统",
    "然后",
    "处理",
    "数据",
    "工作",
    "按需",
    "可以",
    "导出",
    "导入",
}


def _kind(manifest: dict, artifact: str, *, system_ids: frozenset[str] = frozenset()) -> str | None:
    mid = manifest["id"]
    if (
        mid == HOST_FOUNDATION_EMPLOYEE_PACK_ID
        or str(manifest.get("scope") or "").lower() == "account"
    ):
        return None
    if artifact != (manifest.get("artifact") or "mod"):
        return None
    if artifact == "employee_pack":
        return "employee"
    if artifact != "mod":
        return None
    # Earlier system manifests predate the classification field. Resolve the
    # published enterprise workspaces, including the common attendance system.
    if mid in system_ids or (
        mid in ENTERPRISE_ASSIGNABLE_MODS
        and (mid.startswith("xcagi-") or mid == "attendance-industry")
    ):
        return "system"
    if mid == "xcagi-data-key-audit":
        return "foundation"
    if isinstance(manifest.get("industry"), dict) and manifest["industry"].get("id"):
        return "industry"
    declared = manifest.get("mod_category")
    return declared if declared in ("foundation", "system", "industry") else None


def _semantic_terms(action: str) -> list[str]:
    match = _PLAN_TERMS.match(action)
    if not match:
        return []
    return list(
        dict.fromkeys(
            term.strip().casefold()
            for term in match[1].split("、")
            if len(term.strip()) >= 2 and term.strip() not in _GENERIC
        )
    )


def _score(action: str, mid: str, name: str, manifest: dict) -> int:
    text = action.casefold()
    semantic = _semantic_terms(action)
    if semantic:
        title = name.casefold()
        tags = manifest.get("tags") or []
        tag_text = " ".join(str(tag).casefold() for tag in tags) if isinstance(tags, list) else ""
        description = str(manifest.get("description") or "").casefold()
        exact = sum(term == mid or term == title for term in semantic)
        strong = sum(term in title or term in mid or term in tag_text for term in semantic)
        weak = sum(len(term) >= 4 and term in description for term in semantic)
        return (
            100 + min(20, strong)
            if exact
            else (70 + min(19, strong) if strong else (60 + min(9, weak) if weak else 0))
        )
    if re.search(r"(?<![a-z0-9._-])" + re.escape(mid) + r"(?![a-z0-9._-])", text):
        return 100
    if name and name.casefold() in text:
        return 90
    tokens = set(_terms(action)) - _GENERIC
    if not tokens:
        return 0
    # Full, specific package tags or verbatim catalog phrases are stronger
    # evidence than bigram overlap. A shared generic word does not select a Mod.
    tags = manifest.get("tags")
    if isinstance(tags, list) and any(
        isinstance(tag, str)
        and len(tag) >= 2
        and tag.casefold() not in _GENERIC
        and tag.casefold() in text
        for tag in tags
    ):
        return 70
    description = str(manifest.get("description") or "").casefold()
    for phrase in re.findall(r"[\u3400-\u9fff]{4,}|[a-z][a-z0-9-]{2,}", text):
        for i in range(len(phrase) - 3):
            fragment = phrase[i : i + 4]
            if fragment in ("系统管理", "企业管理", "业务流程", "业务系统", "管理系统", "业务管理"):
                continue
            if fragment in name.casefold() or fragment in description:
                return 60
    return 0


def _host_source_root() -> Path | None:
    from modman.repo_config import resolved_xcagi
    from modstore_server.infrastructure.library_paths import cfg

    configured = resolved_xcagi(cfg())
    server_root = Path(__file__).resolve().parent.parent
    canonical = server_root.parent.parent / "xc"
    # The systemd hot updater atomically publishes metadata alongside the running API.
    published = server_root / "advisor_source.current"
    if published.is_symlink():
        root = published.resolve()
        return root if (root / "mods").is_dir() else None
    for candidate in (canonical, configured, server_root / "advisor_source"):
        if candidate is not None and (candidate / "mods").is_dir():
            return candidate
    return None


def _read_manifest(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        return {}
    if path.stat().st_size > 512_000:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def public_system_ids() -> frozenset[str]:
    root = _host_source_root()
    if root is None:
        return frozenset()
    values = _read_manifest(root / "config" / "industry_baseline.json").get("system_mod_ids")
    return (
        frozenset(v for v in values if isinstance(v, str))
        if isinstance(values, list)
        else frozenset()
    )


# Conventional business names are not separate catalogue entries.
_SYSTEM_NAMES = {
    "xcagi-mes": ("MES", "生产管理", "生产执行管理", "生产计划", "生产工单"),
    "xcagi-qms": ("QMS", "质量管理", "质检管理", "食品质检", "质量检验", "来料检验", "成品检验"),
    "xcagi-wms": ("WMS", "仓储管理", "仓库管理", "仓储作业", "库存盘点", "批次库存"),
    "xcagi-scm": ("SCM", "供应链管理", "供应链协同", "净补货", "补货计划"),
    "xcagi-crm": ("CRM", "客户管理", "客户关系管理"),
    "xcagi-fms": ("FMS", "财务管理", "财务核算"),
    "xcagi-hrm": ("HRM", "人力资源管理"),
    "xcagi-bi": ("BI", "商业智能分析"),
    "xcagi-tms": ("TMS", "运输管理"),
    "xcagi-oa": ("OA", "办公自动化"),
    "xcagi-eam": ("EAM", "设备资产管理"),
    "xcagi-pms": ("PMS", "项目管理"),
}


def public_configuration_aliases() -> dict[str, str]:
    """Resolve precise business names against the existing system/industry IDs.

    Aliases are search hints only; the signed catalogue remains the sole
    source for install pins, availability and prices. Ambiguous aliases fail closed.
    """
    root = _host_source_root()
    if root is None:
        return {}
    baseline = _read_manifest(root / "config" / "industry_baseline.json")
    matches: dict[str, set[str]] = {}

    def add(alias, pid):
        if isinstance(alias, str) and isinstance(pid, str) and len(alias.strip()) >= 2:
            matches.setdefault(alias.strip().casefold(), set()).add(pid)

    allowed = baseline.get("system_mod_ids") or []
    for pid in allowed:
        if not isinstance(pid, str):
            continue
        for name in _SYSTEM_NAMES.get(pid, ()):
            add(name, pid)
        add(pid, pid)
    industries = baseline.get("industry_packages") or {}
    opened = set(baseline.get("onboarding_open_industry_ids") or [])
    presets = _read_manifest(root / "config" / "industry_presets.json")
    options = presets.get("company_industry_catalog", {}).get("options", [])
    for option in options:
        if not isinstance(option, dict) or option.get("id") not in opened:
            continue
        row = industries.get(option["id"]) or {}
        pid = row.get("mod_id")
        if not isinstance(pid, str) or is_infrastructure_pkg(pid.lower()):
            continue
        aliases = [
            option["id"],
            option.get("name"),
            row.get("product_name"),
            *(option.get("aliases") or []),
        ]
        for alias in aliases:
            if isinstance(alias, str):
                add(alias, pid)
                add(alias + "行业", pid)
                add(alias + "行业MOD", pid)
    return {alias: next(iter(ids)) for alias, ids in matches.items() if len(ids) == 1}


def public_configuration_candidates() -> dict[str, dict]:
    """Read public source capabilities and the existing onboarding baseline.

    An industry known to onboarding may lack a market publication. It remains
    a candidate, not a product that can be bought or installed.
    """
    from modstore_server.solution_manifest import _SAFE_ID

    system_ids = public_system_ids()
    result: dict[str, dict] = {}
    for pid, record in _source_manifests().items():
        kind = _kind(record, record.get("artifact") or "mod", system_ids=system_ids)
        if kind and _SAFE_ID.fullmatch(pid):
            result[pid] = _summary(record, kind, "公开源码候选，尚未核实可交付")
    root = _host_source_root()
    if root is None:
        return result
    baseline = _read_manifest(root / "config" / "industry_baseline.json")
    industries = baseline.get("industry_packages") or {}
    for industry in baseline.get("onboarding_open_industry_ids") or []:
        record = industries.get(industry) or {}
        baseline_pid = record.get("mod_id")
        name = record.get("product_name")
        if (
            not isinstance(baseline_pid, str)
            or not _SAFE_ID.fullmatch(baseline_pid)
            or not isinstance(name, str)
            or baseline_pid in result
            or baseline_pid in system_ids
            or is_infrastructure_pkg(baseline_pid.lower())
            or is_restricted_market_package(baseline_pid, "mod")
        ):
            continue
        # Do not expose the contents of non-public manifests. The public
        # onboarding identity and name are sufficient to propose the industry.
        result[baseline_pid] = {
            "id": baseline_pid,
            "name": name[:80],
            "type": "industry",
            "description": str(record.get("note") or "")[:100],
            "tags": [],
            "source": "行业配置候选，尚未核实可交付",
        }
    return result


def _visible(record: dict) -> bool:
    pid = record.get("id")
    artifact = record.get("artifact") or "mod"
    return (
        isinstance(pid, str)
        and bool(pid)
        and artifact in ("mod", "employee_pack")
        and str(record.get("scope") or "").lower() != "account"
        and record.get("mod_category") != "custom"
        and not is_private_package(record)
        and record.get("market_visible") is not False
        and pid != HOST_FOUNDATION_EMPLOYEE_PACK_ID
        and pid.lower() not in all_planned_employee_ids()
        and not is_infrastructure_pkg(pid.lower())
        and not is_restricted_market_package(pid, artifact)
    )


def _source_manifests(root: Path | None = None) -> dict[str, dict]:
    """Use the existing source directories; never scan customer deliveries or mods_admin."""
    if root is None:
        root = _host_source_root()
    if root is None:
        return {}
    base = root / "mods"
    if base.is_symlink():
        return {}
    result: dict[str, dict] = {}
    conflicts = set()
    for directory in (base, *(base / layer for layer in _LAYERS)):
        if directory.is_symlink() or not directory.is_dir():
            continue
        for child in sorted(directory.iterdir()):
            if (
                child.is_symlink()
                or not child.is_dir()
                or child.name in (*_LAYERS, "custom", "bridge")
            ):
                continue
            manifest = _read_manifest(child / "manifest.json")
            if manifest.get("id") != child.name or not _visible(manifest):
                continue
            try:
                require_public_manifest(manifest)
            except ValueError:
                # The original Office packs predate the listing flag. The published
                # Office registry supplies their public identity, never release or rights.
                if (
                    manifest.get("artifact") != "employee_pack"
                    or "public_listing" in manifest
                    or child.name not in PUBLIC_OFFICE_EMPLOYEE_PKG_IDS
                ):
                    continue
                manifest = {
                    "id": child.name,
                    "name": canonical_display_name(child.name),
                    "artifact": "employee_pack",
                }
            if child.name in result and result[child.name] != manifest:
                conflicts.add(child.name)
            result[child.name] = manifest
    return {pid: manifest for pid, manifest in result.items() if pid not in conflicts}


def _readable_name(pid: str, *names: str | None) -> str:
    """Select a human-readable title from approved public metadata."""
    for name in names:
        if isinstance(name, str) and (title := name.strip()) and title.casefold() != pid.casefold():
            if not re.fullmatch(r"[a-z0-9]+(?:[-_.][a-z0-9]+)+", title):
                return title
    return ""


def _summary(record: dict, kind: str | None, source: str) -> dict:
    tags = record.get("tags")
    return {
        "id": record["id"],
        "type": kind or "待分类",
        "name": str(record.get("name") or record["id"])[:80],
        "description": str(record.get("description") or "")[:100],
        "tags": [v[:24] for v in tags if isinstance(v, str)][:5] if isinstance(tags, list) else [],
        "source": source,
    }


# The default enterprise ERP scope in the product charter (P009).
# Only exact, ordinary operations are covered. For example, an inventory
# ledger is standard, while multi-store inventory synchronization needs review.
_STANDARD_ERP = {
    "产品档案": ("产品档案", "商品档案", "产品资料"),
    "客户档案": ("客户档案", "客户资料"),
    "供应商档案": ("供应商档案", "供应商资料"),
    "采购订单": ("采购订单", "采购单", "采购登记"),
    "销售订单": ("销售订单", "销售单", "销售订单登记"),
    "基础库存": ("基础库存", "库存台账", "库存查询"),
    "出入库登记": ("出入库登记", "出库登记", "入库登记"),
}


def standard_erp_capability(term: str) -> str | None:
    term = term.strip().casefold()
    return next((label for label, names in _STANDARD_ERP.items() if term in names), None)


def configuration_term_index(
    candidates: dict,
    aliases: dict[str, str],
    *,
    include_tags: bool = True,
) -> dict[str, str | None]:
    """Resolve exact public identities. Tags may suggest a candidate for review."""
    names: dict[str, set[str]] = {}
    for alias, pid in aliases.items():
        names.setdefault(alias, set()).add(pid)
    for pid, row in candidates.items():
        labels = (row["name"], *row["tags"]) if include_tags else (row["name"],)
        for value in labels:
            term = value.strip().casefold()
            if len(term) >= 2:
                names.setdefault(term, set()).add(pid)
    # Preserve ambiguity: a source-only homonym must not disappear when SQL
    # subsequently returns just one verified product with that name.
    resolved = {term: next(iter(ids)) if len(ids) == 1 else None for term, ids in names.items()}
    # An explicit package ID remains authoritative even if another product uses
    # it as a search tag. Installation still validates the released artifact.
    resolved.update((pid, pid) for pid in candidates)
    return resolved


def public_planning_catalog(db) -> tuple[dict[str, dict], bool]:
    """Expose semantic candidates, not price, entitlement, or installation claims."""
    from modstore_server.solution_manifest import _SAFE_ID

    if db is None:
        raise CatalogLookupUnavailable("方案目录暂不可用")
    try:
        system_ids = public_system_ids()
        source = public_configuration_candidates()
        rows = (
            db.query(CatalogItem)
            .filter(
                *_market_catalog_visibility_filters(),
                CatalogItem.artifact.in_(("mod", "employee_pack")),
                (CatalogItem.delist_reason == "") | (CatalogItem.delist_reason.is_(None)),
            )
            .order_by(CatalogItem.id)
            .limit(_MAX_ROWS + 1)
            .all()
        )
        packages: dict[tuple[str, str], dict] = {}
        conflicts = set()
        for row in load_store(strict=True)["packages"]:
            if not isinstance(row, dict):
                continue
            package_id, version = row.get("id"), row.get("version")
            if not isinstance(package_id, str) or not isinstance(version, str):
                continue
            key = (package_id, version)
            if key in packages and packages[key] != row:
                conflicts.add(key)
            packages[key] = row
        candidates = dict(source)
        for row in rows[:_MAX_ROWS]:
            key = (row.pkg_id, row.version)
            record = packages.get(key)
            if (
                key in conflicts
                or not record
                or not _visible(record)
                or not _SAFE_ID.fullmatch(row.pkg_id)
            ):
                continue
            if (
                record.get("sha256") != row.sha256
                or record.get("release_channel", "stable") != "stable"
            ):
                continue
            # Public listing metadata is only a planning hint. Selected items
            # are re-read and signature-verified by build_manifest.
            public_name = (
                _readable_name(
                    row.pkg_id,
                    row.name,
                    record.get("name"),
                    source.get(row.pkg_id, {}).get("name"),
                    canonical_display_name(row.pkg_id) if row.artifact == "employee_pack" else None,
                )
                or row.pkg_id
            )
            metadata = {
                **record,
                "name": public_name,
                "description": record.get("description") or row.description,
            }
            kind = _kind(metadata, row.artifact, system_ids=system_ids)
            if kind is not None or row.pkg_id not in candidates:
                candidates[row.pkg_id] = _summary(metadata, kind, "公开商品候选，待核验制品与权益")
        return candidates, len(rows) > _MAX_ROWS
    except RECOVERABLE_ERRORS as exc:
        raise CatalogLookupUnavailable("方案能力目录暂不可用") from exc


def public_capability_context(db, questions: list[str], *, catalog=None) -> dict:
    """Rank a bounded view for the model while preserving the complete lookup for review."""
    from modstore_server.solution_advisor_catalog import _terms

    candidates, catalog_truncated = public_planning_catalog(db) if catalog is None else catalog
    # Keep business-specific candidates near the front even when the
    # first customer sentence contains company size and other background.
    words = set(word for turn in questions[-3:] for word in _terms(turn))
    requested_text = " ".join(questions[-3:]).casefold()
    direct = {
        pid
        for alias, pid in public_configuration_aliases().items()
        if len(alias) >= 3 and alias in requested_text
    }
    ordered = sorted(
        candidates.values(),
        key=lambda v: (
            v["id"] not in direct,
            -sum(
                word in (" ".join((v["id"], v["name"], v["description"], *v["tags"]))).lower()
                for word in words
            ),
            v["id"],
        ),
    )
    selected = []
    size = 0
    for candidate in ordered:
        cost = len(json.dumps(candidate, ensure_ascii=False))
        if size + cost > _MAX_CONTEXT_CHARS:
            continue
        selected.append(candidate)
        size += cost
    return {
        "candidates": selected,
        "standard_erp_capabilities": list(_STANDARD_ERP),
        "truncated": catalog_truncated or len(selected) != len(ordered),
        "public_source_available": _host_source_root() is not None,
        "customer_installed_state": "未绑定客户工作区；仅复用客户明确告知的现有系统，不推定已装或已授权",
    }


def _configuration_candidate(
    term: str, candidates: dict[str, dict], term_index: dict[str, str | None]
) -> str | None:
    if term in term_index:
        return term_index[term]
    # The model sometimes joins the product family and operation it saw in the
    # conversation. Both parts must identify the same known system. Never treat
    # a qualified business phrase as a signed product selection.
    match = re.fullmatch(r"([a-z]{2,5})[\s·-]*([\u3400-\u9fff]{2,32})", term)
    if match:
        pid = "xcagi-" + match[1]
        if candidates.get(pid, {}).get("type") == "system" and match[2] in _SYSTEM_NAMES.get(
            pid, ()
        ):
            return pid
    return None


def _requested_employee_ids(customer_text: str, candidates: dict) -> set[str]:
    """Recover named, publicly listed roles explicitly requested in the customer's own words."""
    if not customer_text:
        return set()
    names: dict[str, list[str]] = {}
    for pid, row in candidates.items():
        if row["type"] == "employee" and row["name"].casefold() != pid.casefold():
            name = "".join(row["name"].casefold().split())
            if len(name) >= 2:
                names.setdefault(name, []).append(pid)
    requested = set()
    normalized = re.sub(r"[^\S\n]+", "", customer_text.casefold())
    for clause in re.split(r"[，。！？；,;!?\n]|但是|不过", normalized):
        for name, ids in names.items():
            if len(ids) != 1 or name not in clause:
                continue
            before, _, after = clause.partition(name)
            if re.search(
                r"不要|不用|不需要|不想用|无需|不选|不考虑|取消|排除|已经有|已有", before
            ) or re.match(r"(?:先|暂时)?(?:不要|不用|不需要|取消|已有)", after):
                requested.discard(ids[0])
            elif re.search(
                r"想用|希望用|希望使用|需要|想要|请用|请配|选用|加上|新增|改用|配置", before
            ):
                requested.add(ids[0])
    return requested


def _configuration_lines(
    manifest: dict,
    selected: dict,
    pins: dict,
    *,
    candidates: dict | None = None,
    customer_text: str = "",
) -> list[str]:
    """Describe coverage for planning. Only verified public pins have market prices."""
    from modstore_server.solution_manifest import (
        _LABELS,
        _SAFE_ID,
        _SPECIAL_RULE,
        _customer_step,
        _customer_text,
        _yuan,
    )

    if candidates is None:
        candidates = public_configuration_candidates()
    term_index = configuration_term_index(candidates, public_configuration_aliases())
    groups: dict[str, list[str]] = {kind: [] for kind in _LABELS}
    standard: dict[str, None] = {}
    unresolved: dict[str, None] = {}
    seen = set()
    ready_names: set[str] = set()
    public_names = []
    candidate_names = []
    custom_names = []

    def display_name(name: str, pid: str, kind: str) -> str:
        public_title = candidates.get(pid, {}).get("name") if kind != "custom" else None
        title = _readable_name(pid, name, public_title)
        if title:
            return _customer_text(title)
        return "岗位名称待核实的 AI 员工" if kind == "employee" else "名称待核实的模块"

    for step in manifest["steps"]:
        for item in step["items"]:
            if item["status"] != "ready":
                continue
            pid = item["package_id"]
            if pid in seen:
                continue
            kind = item["kind"]
            name = display_name(item["name"], pid, kind)
            ready_names.update((pid.casefold(), item["name"].casefold()))
            seen.add(pid)
            if kind == "custom":
                custom_names.append(name)
                groups[kind].append(f"- {name} · 本客户专属制品，实施范围与费用待确认")
            else:
                public_names.append(name)
                row = selected[pid]
                groups[kind].append(
                    f"- [{name}](/market/catalog/{row.id}) · {_yuan(row.price)} · 制品已核验，授权待确认"
                )

    for step in manifest["steps"]:
        for term in _semantic_terms(step["action"]):
            pid = _configuration_candidate(term, candidates, term_index)
            if term in ready_names:
                continue
            label = standard_erp_capability(term)
            if label:
                standard[label] = None
            elif pid in pins:
                continue
            elif pid is not None and pid in candidates and candidates[pid]["type"] in groups:
                if pid not in seen:
                    row = candidates[pid]
                    kind = row["type"]
                    name = display_name(row["name"], pid, kind)
                    groups[kind].append(f"- {name} · 现有配置候选，可交付版本及费用待核实")
                    candidate_names.append(name)
                    seen.add(pid)
            elif not _SAFE_ID.fullmatch(term):
                unresolved[_customer_text(term)] = None
            else:
                # Unknown technical IDs stay internal. Keep the customer's business action visible.
                work, _ = _customer_step(step["action"])
                unresolved[_customer_text(work)] = None
        for item in step["items"]:
            if item["status"] == "pending_custom" and (
                "；专属业务规则" in item["name"]
                or (item["name"] == step["action"] and _SPECIAL_RULE.search(step["action"]))
            ):
                work, _ = _customer_step(step["action"])
                unresolved[_customer_text(work) + "（专属规则）"] = None

    # The model can omit an explicitly requested office role. A public name
    # can restore the planning suggestion, never an installation or price pin.
    for pid in sorted(_requested_employee_ids(customer_text, candidates) - seen):
        name = _customer_text(candidates[pid]["name"])
        groups["employee"].append(f"- {name} · 您点名的岗位，可交付版本及费用待核实")
        candidate_names.append(name)

    lines = [
        "",
        "## 系统配置清单",
        "",
        "**标准基础系统**",
        "- 标准版自带轻量 ERP，可管理采购、销售、产品、客户、供应商和基础库存。",
    ]
    if standard:
        lines.append("- 本次可复用：" + "、".join(_customer_text(name) for name in standard))
    if public_names or candidate_names or custom_names:
        summary = []
        if public_names:
            summary.append(
                f"已核验可选模块或员工 {len(public_names)} 项（{'、'.join(public_names[:2])}{'等' if len(public_names) > 2 else ''}）"
            )
        if candidate_names:
            summary.append(
                f"已匹配现有候选 {len(candidate_names)} 项（{'、'.join(candidate_names[:2])}{'等' if len(candidate_names) > 2 else ''}），版本及费用待核实"
            )
        if custom_names:
            summary.append(f"客户专属制品 {len(custom_names)} 项")
        lines.extend(["", "**本次选配**", "- " + "。".join(summary) + "。"])
    if not candidates and not seen and _host_source_root() is None:
        lines.extend(
            [
                "",
                "**目录状态**",
                "- 本轮未取得 MOD 和 AI 员工候选。业务需求已保留，重新匹配后再确认选配、费用和工期。",
            ]
        )
    elif unresolved and _host_source_root() is None:
        lines.extend(
            [
                "",
                "**目录状态**",
                "- 本轮仅核对了可读取的市场条目。完整模块与岗位目录暂未载入，其余需求待目录恢复后复核。",
            ]
        )
    elif unresolved:
        lines.extend(
            [
                "",
                "**待确认范围**",
                f"- 有 {len(unresolved)} 项业务能力需核实覆盖范围。小X会核对现有系统能否完成，确需开发的部分单独报价。",
            ]
        )
    lines.extend(
        [
            "",
            "**工期参考**",
            "- 标准能力随基础系统启用。现有模块组合可按 1～3 个工作日预估。",
            "- 如确认需要定制，轻量调整参考 3～7 个工作日，复杂开发参考 7～30 个工作日。具体从需求与资料确认后起算，正式排期随报价确认。",
        ]
    )
    if any(groups.values()) or unresolved:
        lines.extend(["", "### 配置明细"])
    for kind in ("foundation", "system", "industry", "custom", "employee"):
        if groups[kind]:
            label = _LABELS[kind].replace("Mod", "MOD")
            lines.extend(["", f"**{label}**", *groups[kind]])
    if unresolved:
        lines.extend(["", "**待核实的业务能力**", *("- " + term for term in unresolved)])
    return lines


def _customer_step(action: str) -> tuple[str, list[tuple[str, str]]]:
    """Present business actions, not the planner's search terms and source IDs."""
    match = re.fullmatch(
        r"能力：.+?；工作：(.+?)；输入：(.+?)；产出：(.+?)；验收：(.+?)"
        r"；前置环节：(.+?)；需求依据：[\d、]+",
        action,
    )
    if not match:
        return action, []
    work, inputs, output, acceptance, requires = match.groups()
    for term in _semantic_terms(action):
        if re.fullmatch(r"[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)+", term):
            token = re.compile(r"(?<![a-z0-9._-])" + re.escape(term) + r"(?![a-z0-9._-])", re.I)
            work, inputs, output, acceptance = (
                token.sub("候选工具", field) for field in (work, inputs, output, acceptance)
            )
    details = [("输入", inputs), ("预期产出", output), ("验收标准", acceptance)]
    if requires != "无":
        details.append(("前置环节", requires))
    return work, details


def _customer_text(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()<>#!|])", r"\\\1", " ".join(value.split()))
