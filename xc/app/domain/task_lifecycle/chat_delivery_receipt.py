"""Shared identity checks for a committed conversation reply."""

from typing import Any


def valid_message_ids(ids: object) -> bool:
    """SQL identifiers must survive a JSON round trip as distinct positive integers."""
    return (
        isinstance(ids, list)
        and bool(ids)
        and all(type(item) is int and 0 < item < 2**63 for item in ids)
        and len(set(ids)) == len(ids)
    )


def delivered_receipt(receipt: dict[str, Any]) -> bool:
    # Legacy receipts without a scope can still be preserved on unrelated saves.
    # The delivery projection separately requires the complete current scope.
    scope = receipt.get("scope")
    return (
        receipt.get("state") == "delivered"
        and valid_message_ids(receipt.get("message_ids"))
        and (scope is None or valid_revision(scope))
    )


def valid_revision(scope: object) -> bool:
    # In Python False == 0 and 1.0 == 1, including inside dictionary comparisons.
    return isinstance(scope, dict) and type(scope.get("conversation_revision")) is int
