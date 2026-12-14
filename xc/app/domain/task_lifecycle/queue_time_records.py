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
