"""Metrics and source manifest for comparing routing policies on observed feedback."""
from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any

from app.infrastructure.neuro_learning import digest, logged_propensity, valid_features
from app.neuro_bus.routing.policy_nn import learning_sample_sha256


PROCESSORS = {"reflex": 0, "subconscious": 1, "conscious": 2}


def _supported_propensities(row: dict[str, Any]) -> list[float] | None:
    probabilities = row["extra"].get("behavior_probabilities")
    if (
        logged_propensity(row) is None
        or not isinstance(probabilities, list)
        or any(value < 0.05 for value in probabilities)
    ):
        return None
    return [float(value) for value in probabilities]


def _metric(policy: Any, rows: list[dict[str, Any]]) -> list[float] | None:
    from app.neuro_bus.routing.policy_nn import torch

    if (
        policy is None
        or torch is None
        or not rows
        or any(_supported_propensities(row) is None for row in rows)
    ):
        return None
    device = next(policy.parameters()).device
    features = torch.tensor([r["features"] for r in rows], dtype=torch.float32, device=device)
    with torch.no_grad():
        logits = policy(features)
        if logits.shape != (len(rows), len(PROCESSORS)) or not torch.isfinite(logits).all():
            return None
        selected = logits.argmax(dim=1).tolist()
    # Inverse propensity evaluation uses ONLY the reward of the actually taken
    # action. A failed action never proves that another action would succeed.
    return [
        float(row["reward"]) / row["extra"]["behavior_probabilities"][PROCESSORS[row["action"]]]
        if choice == PROCESSORS[row["action"]]
        else 0.0
        for choice, row in zip(selected, rows, strict=True)
    ]


def _ips_diagnostics(policy: Any, rows: list[dict[str, Any]]) -> dict[str, Any]:
    from app.neuro_bus.routing.policy_nn import torch

    if torch is None or not callable(policy) or not rows:
        return {"available": False}
    features = torch.tensor(
        [row["features"] for row in rows],
        dtype=torch.float32,
        device=next(policy.parameters()).device,
    )
    with torch.no_grad():
        logits = policy(features)
        if logits.shape != (len(rows), len(PROCESSORS)) or not torch.isfinite(logits).all():
            return {"available": False, "reason": "invalid_policy_predictions"}
        choices = logits.argmax(dim=1).tolist()
    weights = [
        1.0 / propensity
        if choice == PROCESSORS[row["action"]] and (propensity := logged_propensity(row))
        else 0.0
        for choice, row in zip(choices, rows, strict=True)
    ]
    total, squares = sum(weights), sum(weight * weight for weight in weights)
    return {
        "available": True,
        "matched": sum(weight > 0 for weight in weights),
        "effective_sample_size": total * total / squares if squares else 0.0,
        "max_weight": max(weights, default=0.0),
        "weight_sum": total,
    }


def _source_manifest(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "event_id": row["event_id"],
            "purpose": row.get("purpose", "routing"),
            "sample_sha256": learning_sample_sha256(row),
            **{
                key: row.get("extra", {}).get(key)
                for key in (
                    "run_id",
                    "root_run_id",
                    "task_id",
                    "user_id",
                    "tenant_id",
                    "mod_id",
                    "source_payload_sha256",
                    "decision_event_id",
                    "policy_version",
                    "evidence_sha256",
                    "model_versions",
                    "tool_versions",
                    "trace_quality_sha256",
                    "original_goal_coverage_status",
                )
            },
        }
        for row in rows
    ]


MAX_SAMPLE_AGE_SECONDS = 90 * 86400


def _eligible_sample(row: dict[str, Any], *, monitoring: bool = False) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get("extra"), dict):
        return False
    reward, recorded = row.get("reward"), row.get("ts")
    extra = row["extra"]
    return bool(
        row.get("eligible") is True
        and row.get("purpose") != "replanning"
        and row.get("source_validation", {}).get("status") != "INVALID"
        and type(row.get("success")) is bool
        and row.get("action") in PROCESSORS
        and valid_features(row.get("features"))
        and (
            logged_propensity(row) is not None
            or (
                monitoring
                and extra.get("source") == "agent_run_sql_readback"
                and extra.get("routing_attribution") == "verified"
                and bool(extra.get("assignment_id"))
                and extra.get("behavior_probabilities") is None
            )
        )
        and (
            "trace_quality_status" not in extra
            or extra.get("original_goal_coverage_status") == "PASS"
        )
        and not isinstance(reward, bool)
        and isinstance(reward, (int, float))
        and 0 <= reward <= 1
        and math.isfinite(reward)
        and (row["success"] is True or reward == 0)
        and not isinstance(recorded, bool)
        and isinstance(recorded, (int, float))
        and time.time() - MAX_SAMPLE_AGE_SECONDS <= recorded <= time.time() + 60
        and math.isfinite(recorded)
    )


def _task_identity(row: dict[str, Any]) -> str:
    extra = row["extra"]
    return str(extra.get("root_run_id") or extra["task_id"])


def _latest_evaluation_feedback(
    state: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    source_current: Callable[[dict[str, Any]], bool],
) -> list[dict[str, Any]]:
    """Keep one current outcome per task root when replaying evaluation pages.

    Ingestion and evaluation acknowledge different SQL offsets. A late unknown
    outcome must remove an older label, including after a crash between those
    checkpoints. Do not replay a superseded positive or negative label just
    because the replacement is ineligible for policy evaluation.
    """
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("outcome") == "feedback:task_outcome" and row.get("extra", {}).get("task_id"):
            key = _task_identity(row)
            if key not in latest or row["sequence"] > latest[key]["sequence"]:
                latest[key] = row
    touched = set(latest)
    # The ingestion checkpoint may already know a newer outcome than this
    # evaluation page. Do not consume that newer page ahead of its own ACK.
    for row in state.get("outcome_window", []):
        key = _task_identity(row)
        if key in latest and row["sequence"] > latest[key]["sequence"]:
            latest.pop(key)
    for name in ("shadow_window", "monitor_window"):
        state[name] = [
            row for row in state.get(name, []) if _task_identity(row) not in touched
        ]
    return [
        row for row in latest.values()
        if _eligible_sample(row, monitoring=True) and source_current(row)
    ]


def _holdout(row: dict[str, Any]) -> bool:
    # All revisions and retries of a business task stay in the same partition.
    return int(digest(_task_identity(row))[:8], 16) % 5 == 0
