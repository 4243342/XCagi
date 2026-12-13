"""Message kinds and task states shared by super-employee dispatch and recovery."""

DISPATCHER_MESSAGE_KIND = "dispatcher"
PARA_TERMINAL_TASK_STATUSES = {"completed", "failed", "merged", "merge_conflict", "cancelled"}


def confirmed_cancellation(row: dict) -> bool:
    """A cancelled parent needs no child result, unless dispatch is still uncertain."""
    return (
        row.get("status") == row.get("task_status") == "cancelled"
        and not row.get("reconciliation_required")
        and row.get("cancellation_confirmed") is True
    )
