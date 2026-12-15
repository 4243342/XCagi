"""Check company and live management budgets before reserving a planning call."""

from typing import Any

from modstore_server.strategic_portfolio import PortfolioError

_MANAGEMENT_PLANNING = "xiaoc_management_planning_unlimited"
_REVIEWED_PLANNING = "xiaoc_management_planning_cycle_limited"
MANAGEMENT_SOURCES = frozenset({_MANAGEMENT_PLANNING, _REVIEWED_PLANNING})


def _management_source(grant: dict[str, Any], model: str) -> str | None:
    if "reviewed_planning_hold" not in grant:
        return _MANAGEMENT_PLANNING
    return _REVIEWED_PLANNING if grant.get("replacement") == model else None


def _check_management_grant(
    admission: dict[str, Any], owner_user_id: int, request_id: str | None = None
) -> None:
    if admission.get("budget_source") not in MANAGEMENT_SOURCES:
        return
    from modstore_server.xiaoc_life_store import management_planning_grant

    grant = management_planning_grant(owner_user_id, request_id=request_id)
    if (
        grant is None
        or grant != admission.get("management_grant")
        or _management_source(grant, admission.get("model", "")) != admission["budget_source"]
        or admission.get("provider") != "litellm"
        or admission.get("max_calls") != 1
        or not 0 < admission["max_total_tokens"] <= 32768
        or not 0 < admission["max_output_tokens"] <= 1600
    ):
        raise PortfolioError("management planning requires the original live L4 decision")


def admit_snapshot(
    snapshot: dict[str, Any],
    provider: str,
    model: str,
    owner_user_id: int | None,
    diagnostics: dict[str, str] | None,
) -> dict[str, Any] | None:
    minimum_percent = 20
    for row in snapshot.get("providers", []):
        applicable = [
            resource
            for resource in row.get("resources", [])
            if resource.get("resource") in {"general", model}
        ]
        if (
            row.get("provider") == provider
            and row.get("visibility") == "exact"
            and row.get("state") == "healthy"
            and applicable
            and all(
                type(item.get("remaining_percent")) is int
                and item["remaining_percent"] >= minimum_percent
                for item in applicable
            )
        ):
            return {
                "provider": provider,
                "model": model,
                "source": row.get("source"),
                "checked_at": snapshot.get("checked_at"),
                "remaining_percent": min(item["remaining_percent"] for item in applicable),
                "budget_source": (
                    "existing_platform_gateway_budget"
                    if row.get("source") == "litellm_proxy_budget_api"
                    else "existing_platform_subscription_quota"
                ),
                "max_calls": 1,
                "max_total_tokens": 32768,
                "max_output_tokens": 1600,
            }
        # No proxy cap is different from an available balance. Only a live
        # management grant can fund this decision, never an ordinary portfolio.
        if (
            row.get("provider") == provider == "litellm"
            and row.get("source") == "litellm_proxy_budget_api"
            and row.get("gateway_cap_unconfigured") is True
            and row.get("budget_record_not_found") is True
            and row.get("state") == "unknown"
            and row.get("visibility") == "usage_only"
            and row.get("remaining_percent") is None
            and row.get("resources") == []
            and len(snapshot["providers"]) == 1
        ):
            from modstore_server.xiaoc_life_store import management_planning_grant

            grant = management_planning_grant(owner_user_id)
            if grant and (source := _management_source(grant, model)):
                return {
                    "provider": provider,
                    "model": model,
                    "source": row["source"],
                    "checked_at": snapshot.get("checked_at"),
                    "budget_source": source,
                    "management_grant": grant,
                    "max_calls": 1,
                    "max_total_tokens": 32768,
                    "max_output_tokens": 1600,
                }
        # Diagnose the same rejected snapshot, without a second gateway request.
        if diagnostics is not None and row.get("provider") == provider == "litellm":
            if row.get("budget_record_not_found") is True:
                diagnostics["quota_diagnostic"] = "litellm_budget_record_not_found"
            elif row.get("state") == "unknown":
                diagnostics["quota_diagnostic"] = "litellm_budget_unknown"
            elif row.get("visibility") == "exact" and any(
                type(item.get("remaining_percent")) is int
                and 0 <= item["remaining_percent"] < minimum_percent
                for item in applicable
            ):
                diagnostics["quota_diagnostic"] = "litellm_budget_below_minimum"
    return None
