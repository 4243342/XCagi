"""Structural checks for saved plans before receipt and workspace projection."""

from typing import Any


def _readable_plan(plan: Any) -> bool:
    if not isinstance(plan, dict) or not isinstance(plan.get("metadata", {}), dict):
        return False
    nodes = plan.get("nodes", [])
    if not isinstance(nodes, list):
        return False
    seen: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            return False
        key = node.get("node_id")
        if not isinstance(key, str) or not key.strip() or key in seen:
            return False
        seen.add(key)
        dependencies = node.get("depends_on", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) and item.strip() for item in dependencies
        ):
            return False
    return True


def read_superseded_steps(metadata: dict[str, Any]) -> set[str] | None:
    """Legacy runs may lack a plan. Never infer an empty history from damaged nodes."""
    revision = metadata.get("plan_revision", {})
    if not isinstance(revision, dict) or not _readable_plan(metadata.get("plan", {})):
        return None
    history = revision.get("history", [])
    if not isinstance(history, list) or not all(
        isinstance(entry, dict) and _readable_plan(entry.get("plan", {})) for entry in history
    ):
        return None
    ids = revision.get("superseded_step_ids", [])
    if not isinstance(ids, list) or not all(isinstance(key, str) and key.strip() for key in ids):
        return None
    return set(ids)
