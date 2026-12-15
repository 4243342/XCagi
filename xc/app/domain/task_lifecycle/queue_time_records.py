"""Validate persisted child and activity references before observing lease time."""

import math


class InvalidQueueTimeRecord(ValueError):
    """Stored activity cannot safely be attributed to the expired claim."""


def queue_time_calls(run):
    if run.metadata.get("runtime_type") != "xiaox":
        return ()
    runtime = run.metadata.get("xiaox_runtime", {})
    if not isinstance(runtime, dict):
        raise InvalidQueueTimeRecord("invalid runtime timing record")
    calls = runtime.get("calls", {})
    if not isinstance(calls, dict) or any(
        not isinstance(call, dict)
        or (call.get("child_run_id") is not None and not isinstance(call["child_run_id"], str))
        for call in calls.values()
    ):
        raise InvalidQueueTimeRecord("invalid timing call reference")
    return calls.values()


def _valid_observed_at(value):
    if type(value) not in (int, float) or value < 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def queue_activity(run):
    if run is None:
        return None
    execution = run.metadata.get("execution")
    if execution is None:
        return None
    if not isinstance(execution, dict):
        raise InvalidQueueTimeRecord("invalid execution timing record")
    activity = execution.get("active_time")
    if activity is None:
        return None
    if not isinstance(activity, dict) or not isinstance(activity.get("segments"), list):
        raise InvalidQueueTimeRecord("invalid activity segments")
    for segment in activity["segments"]:
        if not isinstance(segment, dict):
            raise InvalidQueueTimeRecord("invalid activity segment")
        if segment.get("finished_at") is None and (
            not isinstance(segment.get("lease_run_id"), str)
            or not isinstance(segment.get("lease_owner"), str)
            or type(segment.get("execution_count")) is not int
            or not _valid_observed_at(segment.get("observed_at"))
        ):
            raise InvalidQueueTimeRecord("invalid active lease timing")
    return activity


def time_seconds(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("original active time budget is invalid")
    return float(value)


def interval_union(intervals) -> list[list[float]]:
    merged: list[list[float]] = []
    for start, stop in sorted((time_seconds(a), time_seconds(b)) for a, b in intervals):
        if stop < start:
            raise ValueError("active time interval ends before it starts")
        if stop == start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    return merged


def active_time_totals(state, extra=()):
    """Count overlapping activity once and reserve only uncovered pending time."""
    measured = interval_union([*state["measured"], *extra])
    elapsed = sum(end - start for start, end in measured)
    pending = [(row["start"], row["end"]) for row in state["unconfirmed"].values()]
    reserved = 0.0
    if pending:
        combined = interval_union([*measured, *pending])
        reserved = max(0.0, sum(end - start for start, end in combined) - elapsed)
    return (
        measured,
        time_seconds(state["initial_seconds"]) + elapsed,
        reserved + time_seconds(state.get("legacy_reserved_seconds", 0)),
    )
