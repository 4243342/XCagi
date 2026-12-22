"""Enterprise desktop entitlement helpers."""

from __future__ import annotations

ENTERPRISE_ASSIGNABLE_MODS: dict[str, str] = {
    "xcagi-oa": "OA 办公自动化",
    "xcagi-pms": "PMS 项目管理",
    "xcagi-bi": "BI 商业智能分析",
    "xcagi-qms": "QMS 质量管理",
    "xcagi-crm": "CRM 客户工作台",
    "xcagi-hrm": "HRM 人力资源管理",
    "xcagi-wms": "WMS 仓储管理",
    "xcagi-fms": "FMS 财务管理",
    "xcagi-crm-sales-planning": "CRM 销售目标与预测",
    "xcagi-crm-after-sales": "CRM 售后工单",
    "attendance-industry": "考勤行业包",
    "coating-industry": "涂料行业包",
    "taiyangniao-pro": "太阳鸟 PRO",
    "sz-qsm-pro": "深圳国商茂 PRO",
    "xcagi-scm": "SCM 供应链管理",
    "xcagi-tms": "TMS 运输管理",
    "xcagi-mes": "MES 生产执行管理",
}


def enterprise_assignable_mod_ids() -> frozenset[str]:
    return frozenset(ENTERPRISE_ASSIGNABLE_MODS.keys())


def assert_enterprise_assignable_mod_id(mod_id: str) -> str:
    mid = (mod_id or "").strip()
    if not mid:
        raise ValueError("mod_id 无效")
    allowed = enterprise_assignable_mod_ids()
    if mid not in allowed:
        raise ValueError(f"mod_id 不在可分配客户 Mod 列表内（允许: {', '.join(sorted(allowed))}）")
    return mid


def normalize_enterprise_entitlement_mod_ids(
    mod_ids: list[str] | tuple[str, ...] | None,
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in mod_ids or []:
        mid = assert_enterprise_assignable_mod_id(str(raw or ""))
        if mid in seen:
            continue
        seen.add(mid)
        out.append(mid)
    return out
