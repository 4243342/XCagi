"""经营对账调度：自上次对账截止点起汇总本地支付订单，并把结果写到用户数据目录。"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from app.domain.shared_services.fhd_payment_reconciliation import (
    _aware,
    _parse_dt,
    compute_fhd_period_snapshot,
)
from app.utils.process_lock import exclusive_file_lock


def _state_path() -> Path:
    from app.utils.path_io.path_utils import get_data_dir

    return Path(get_data_dir()) / "reconciliation_state.json"


def _read_checkpoint(end: datetime) -> tuple[dict[str, Any], datetime | None]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    if not isinstance(data, dict) or not isinstance(data.get("last_run"), dict):
        raise ValueError("invalid reconciliation state")
    value = data["last_run"].get("period_end")
    last_end = _parse_dt(value) if isinstance(value, str) else None
    if last_end is None or _aware(last_end) > end:
        raise ValueError("invalid reconciliation checkpoint")
    return data, _aware(last_end)


def _cycle(*, persist: bool) -> dict[str, Any]:
    end = datetime.now(UTC)
    try:
        state, last_end = _read_checkpoint(end)
    except (OSError, ValueError):
        # Only a genuinely absent state is a first run. Never overwrite
        # existing unreadable evidence or move an invalid checkpoint.
        return {
            "success": False,
            "dry_run": not persist,
            "error": "reconciliation_state_unreadable",
        }
    try:
        snap = compute_fhd_period_snapshot(
            last_end or end - timedelta(days=1),
            end,
            include_activity=True,
            # An absent ledger is not an observed empty interval.
            require_order_source=True,
            review_older_activity=last_end is not None
            and "activity_totals" not in state["last_run"],
        )
    except (OSError, ValueError):
        return {
            "success": False,
            "dry_run": not persist,
            "error": "reconciliation_source_unreadable",
        }
    activity = snap["activity"]
    activity_totals: dict[str, dict[str, int]] = {}
    for event in activity:
        bucket = activity_totals.setdefault(event["kind"], {"count": 0})
        bucket["count"] += 1
        if event["amount_cents"] is not None:
            bucket["amount_cents"] = bucket.get("amount_cents", 0) + event["amount_cents"]
    run = {
        "ran_at": end.isoformat(),
        "period_start": snap["period_start"],
        "period_end": snap["period_end"],
        "order_count": len(snap["orders"]),
        "totals": snap["totals"],
        "anomalies": snap["anomalies"],
        "activity_totals": activity_totals,
    }
    if "older_activity_counts" in snap:
        # The previous format cannot prove which historical events were reconciled.
        # Surface existing observations for review without booking them as new flows.
        state["legacy_activity_review"] = {
            "before": run["period_start"],
            "observed_counts": snap["older_activity_counts"],
        }
    if "legacy_activity_review" in state:
        run["legacy_activity_review"] = state["legacy_activity_review"]
    if persist:
        path = _state_path()
        tmp: Path | None = None
        state["last_run"] = run
        if activity:
            # Keep original identifiers in the local checkpoint. The operations API receives aggregates.
            state["last_activity"] = {
                "period_start": run["period_start"],
                "period_end": run["period_end"],
                "events": activity,
            }
        try:
            with NamedTemporaryFile(
                mode="w", dir=path.parent, encoding="utf-8", delete=False
            ) as fh:
                tmp = Path(fh.name)
                json.dump(state, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            return {
                "success": False,
                "dry_run": False,
                "error": "reconciliation_state_write_failed",
            }
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return {"success": True, "dry_run": not persist, **run}


def get_reconciliation_status() -> dict[str, Any]:
    try:
        state, _ = _read_checkpoint(datetime.now(UTC))
    except (OSError, ValueError):
        return {
            "last_run": None,
            "auto_confirm_enabled": False,
            "success": False,
            "error": "reconciliation_state_unreadable",
        }
    return {
        "last_run": state.get("last_run"),
        "auto_confirm_enabled": False,
        "success": True,
    }


def run_reconciliation_preview_cycle() -> dict[str, Any]:
    return {**_cycle(persist=False), "preview": True}


def run_reconciliation_full_cycle() -> dict[str, Any]:
    with exclusive_file_lock(str(_state_path()) + ".lock", blocking=True, reject_symlink=True):
        return _cycle(persist=True)
