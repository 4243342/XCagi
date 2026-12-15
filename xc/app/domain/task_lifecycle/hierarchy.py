"""Bounded goal-tree contracts over the original SQL run and action receipts.

The model proposes refinements. These pure guards neither plan, dispatch, reserve
money nor establish that the original business goal is complete.
"""

from __future__ import annotations

import copy
import unicodedata
from graphlib import CycleError, TopologicalSorter
from typing import Any, NoReturn

from pydantic import ValidationError

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.hierarchy_models import (  # noqa: F401 - public proposal types
    MAX_CHILDREN,
    MAX_DEPTH,
    MAX_NODES,
    MAX_REVISIONS,
    PROTOCOL,
    ROOT_NODE_ID,
    ActionId,
    HierarchyAlternative,
    HierarchyCapability,
    HierarchyError,
    HierarchyNode,
    HierarchyRequirement,
    HierarchyRevision,
    NodeId,
    Strategy,
)
from app.domain.task_lifecycle.results import execution_result_proven_not_executed


def _reject(code: str, message: str) -> NoReturn:
    raise HierarchyError(code, message)


def _goal_key(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _children(nodes: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    children: dict[str, list[str]] = {key: [] for key in nodes}
    for key, node in nodes.items():
        if key == ROOT_NODE_ID:
            continue
        parent = node.get("parent_node_id")
        if parent not in nodes or parent == key:
            _reject("hierarchy_parent_invalid", "目标归属引用不存在或引用自身")
        children[parent].append(key)
    return children


def _descendants(node_id: str, children: dict[str, list[str]]) -> set[str]:
    found: set[str] = set()
    pending = list(children[node_id])
    while pending:
        child = pending.pop()
        if child == node_id or child in found:
            _reject("hierarchy_cycle", "目标归属形成循环")
        found.add(child)
        pending.extend(children[child])
    return found


def _ancestors(node_id: str, nodes: dict[str, dict[str, Any]]) -> list[str]:
    ancestors: list[str] = []
    while node_id != ROOT_NODE_ID:
        node_id = nodes[node_id]["parent_node_id"]
        if node_id in ancestors:
            _reject("hierarchy_cycle", "目标归属形成循环")
        ancestors.append(node_id)
    return ancestors


def _leaves(node_id: str, children: dict[str, list[str]]) -> set[str]:
    return {key for key in {node_id, *_descendants(node_id, children)} if not children[key]}


def _replacement_map(plan: dict[str, Any]) -> dict[str, str]:
    """Validate explicit responsibility edges without changing historical nodes."""
    mapping, nodes = plan.get("replacements", {}), plan["nodes"]
    if not isinstance(mapping, dict) or len(mapping) > MAX_NODES:
        _reject("hierarchy_replacement_invalid", "替代关系无效")
    targets: set[str] = set()
    for source, target in mapping.items():
        if (
            not isinstance(source, str)
            or not isinstance(target, str)
            or source not in nodes
            or target not in nodes
            or target in targets
            or source == ROOT_NODE_ID
            or target == ROOT_NODE_ID
        ):
            _reject("hierarchy_replacement_invalid", "替代须保留唯一的原目标与新目标")
        targets.add(target)
        old, new = nodes[source], nodes[target]
        if (
            old["kind"] != "atomic"
            or new["kind"] != "atomic"
            or old["parent_node_id"] != new["parent_node_id"]
            or not set(old["covers"]) <= set(new["covers"])
            or not set(old["depends_on"]) <= set(new["depends_on"])
            or not set(old["exclusive_resources"]) <= set(new["exclusive_resources"])
        ):
            _reject("hierarchy_replacement_invalid", "替代目标必须继承同父原子目标的需求与前置约束")
        for field in ("allowed_actions", "context_keys"):
            if old[field] is not None and (
                new[field] is None or not set(new[field]) <= set(old[field])
            ):
                _reject("hierarchy_permission_expansion", "替代目标不能扩大原目标权限或上下文")
        if old["budget_units"] is not None and (
            new["budget_units"] is None or new["budget_units"] > old["budget_units"]
        ):
            _reject("hierarchy_budget_exceeded", "替代目标不能重置或扩大原目标额度")
    for source in mapping:
        visited: set[str] = set()
        while source in mapping:
            if source in visited:
                _reject("hierarchy_replacement_cycle", "替代关系不能形成循环")
            visited.add(source)
            source = mapping[source]
    return mapping


def hierarchy_repair_sources(plan: dict[str, Any], node_id: str) -> list[str]:
    """Oldest-first immutable predecessors; also used by the host's cost ledger."""
    return _repair_sources(node_id, {v: k for k, v in _replacement_map(plan).items()})


def _repair_sources(node_id: str, reverse: dict[str, str]) -> list[str]:
    sources = []
    while node_id in reverse:
        node_id = reverse[node_id]
        sources.append(node_id)
    return list(reversed(sources))


def _resolve_replacement(node_id: str, mapping: dict[str, str]) -> str:
    while node_id in mapping:
        node_id = mapping[node_id]
    return node_id


def _validate_replacement_receipts(plan: dict[str, Any], calls: dict[str, dict[str, Any]]) -> None:
    for source in _replacement_map(plan):
        aliases = [call for call in calls.values() if call.get("goal_node_id") == source]
        if not aliases:
            _reject("hierarchy_replacement_unsafe", "替代缺少原调用的确定未执行回执")
        call = aliases[0]
        receipt = call.get("receipt") or {}
        capability = plan["nodes"][source]["capability"]
        if not (
            all(alias == call for alias in aliases)
            and call.get("state") == "failed"
            and isinstance(receipt, dict)
            and receipt.get("status") == "failed"
            and receipt.get("definitive_failure") is True
            and execution_result_proven_not_executed(receipt)
            and not receipt.get("artifacts")
            and isinstance(call.get("fingerprint"), str)
            and bool(call["fingerprint"])
            and isinstance(call.get("child_task_id"), str)
            and bool(call["child_task_id"])
            and isinstance(call.get("child_run_id"), str)
            and bool(call["child_run_id"])
            and receipt.get("task_id") == call["child_task_id"]
            and receipt.get("run_id") == call["child_run_id"]
            and type(call.get("hierarchy_plan_version")) is int
            and 1 <= call["hierarchy_plan_version"] <= plan["version"]
            and capability
            and (call.get("tool_id"), call.get("action"))
            == (capability["tool_id"], capability["action"])
        ):
            _reject("hierarchy_replacement_unsafe", "仅确定未产生效果的原失败调用可以前向修复")


def _validate_tree(plan: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, set[str]]]:
    nodes = plan["nodes"]
    if not isinstance(nodes, dict) or ROOT_NODE_ID not in nodes or len(nodes) > MAX_NODES + 1:
        _reject("hierarchy_node_limit", "目标树节点数量无效或已达到上限")
    children = _children(nodes)
    replacements = _replacement_map(plan)
    if len(_descendants(ROOT_NODE_ID, children)) != len(nodes) - 1:
        _reject("hierarchy_cycle", "所有目标必须归属于同一原始目标")
    seen: dict[str, str] = {}
    requirement_ids = {row["requirement_id"] for row in plan["requirements"]}
    root = nodes[ROOT_NODE_ID]
    if canonical_digest(root["goal"]) != plan["original_goal_digest"] or (
        set(root["covers"]) != requirement_ids
    ):
        _reject("hierarchy_goal_changed", "根目标或必要需求覆盖范围已改变")
    dependencies: dict[str, set[str]] = {
        key: set() for key in nodes if not children[key] and key != ROOT_NODE_ID
    }
    # A persisted JSON object may be read back in a different key order.
    # The direct atomic resolution exception must see its parent first.
    for key in sorted(nodes, key=lambda key: (len(_ancestors(key, nodes)), key)):
        node = nodes[key]
        ancestors = _ancestors(key, nodes)
        if len(ancestors) > MAX_DEPTH:
            _reject("hierarchy_depth_limit", "递归深度已达边界，请直接执行、缩减或保留阻塞")
        normalized = _goal_key(node["goal"])
        if normalized in seen and not (
            _resolve_replacement(seen[normalized], replacements)
            == _resolve_replacement(key, replacements)
            or (
                node["kind"] == "atomic"
                and seen[normalized] == node.get("parent_node_id")
                and len(set(children[seen[normalized]]) - replacements.keys()) == 1
            )
        ):
            _reject("hierarchy_duplicate_goal", "重复目标或递归空转，不能再次分解同一目标")
        seen[normalized] = key
        coverage = set(node["covers"])
        if not coverage or len(coverage) != len(node["covers"]) or not coverage <= requirement_ids:
            _reject("hierarchy_coverage_invalid", "子目标必须引用已冻结的原始需求")
        if len(children[key]) > MAX_CHILDREN:
            _reject("hierarchy_node_limit", "单次分解数量超过宿主边界")
        active_children = [nodes[c] for c in children[key] if c not in replacements]
        if children[key]:
            if node["kind"] != "composite":
                _reject("hierarchy_not_composite", "原子目标不能同时包含下级目标")
            covered = {req for child in active_children for req in child["covers"]}
            if covered != coverage:
                _reject("hierarchy_coverage_gap", "直接子目标必须完整覆盖父目标的已声明需求")
        if key != ROOT_NODE_ID:
            parent = nodes[node["parent_node_id"]]
            if not coverage <= set(parent["covers"]):
                _reject("hierarchy_coverage_invalid", "子目标不能越出父目标需求范围")
            for field in ("allowed_actions", "context_keys"):
                if parent[field] is not None and (
                    node[field] is None or not set(node[field]) <= set(parent[field])
                ):
                    _reject("hierarchy_permission_expansion", "子目标不得扩大父目标权限或上下文")
            if parent["budget_units"] is not None and (
                node["budget_units"] is not None and node["budget_units"] > parent["budget_units"]
            ):
                _reject("hierarchy_budget_exceeded", "子目标预算不能超过父目标预算")
        capacity = node["budget_units"]
        if capacity is not None and sum(c["budget_units"] or 0 for c in active_children) > capacity:
            _reject("hierarchy_budget_exceeded", "子目标的已分配预算总额超过父目标预算")
        capability = node.get("capability")
        if node["kind"] == "atomic" and not capability and not node["blocked_on"]:
            _reject("hierarchy_capability_required", "原子目标须有实际能力或明确待满足条件")
        if node["kind"] == "composite" and capability is not None:
            _reject("hierarchy_capability_invalid", "复合目标须继续细化后才能执行业务")
        if capability and node["allowed_actions"] is not None:
            action = f"{capability['tool_id']}.{capability['action']}"
            if action not in node["allowed_actions"]:
                _reject("hierarchy_permission_expansion", "原子目标能力不在继承的授权范围内")
        if len(set(node["depends_on"])) != len(node["depends_on"]):
            _reject("hierarchy_dependency_invalid", "执行依赖不能重复")
        for dependency in node["depends_on"]:
            if dependency not in nodes or dependency in {key, *ancestors}:
                _reject("hierarchy_dependency_invalid", "执行依赖不存在、引用自身或引用祖先")
            if dependency in _descendants(key, children):
                _reject("hierarchy_dependency_invalid", "父目标不能依赖其内部尚未完成的目标")
            for leaf in _leaves(key, children):
                dependencies[leaf].update(
                    _resolve_replacement(item, replacements)
                    for item in _leaves(dependency, children)
                )
    try:
        order = tuple(TopologicalSorter(dependencies).static_order())
    except CycleError as exc:
        raise HierarchyError("hierarchy_dependency_cycle", "执行依赖形成循环") from exc
    # All users of a resource must form one chain. In topological order
    # checking the previous user suffices by transitivity.
    predecessors: dict[str, set[str]] = {}
    last_user: dict[str, str] = {}
    for key in order:
        predecessors[key] = set(dependencies[key])
        for parent in dependencies[key]:
            predecessors[key].update(predecessors[parent])
        if key in replacements:
            continue
        resources = set(nodes[key]["exclusive_resources"])
        for ancestor in _ancestors(key, nodes):
            resources.update(nodes[ancestor]["exclusive_resources"])
        for resource in resources:
            if resource in last_user and last_user[resource] not in predecessors[key]:
                _reject("hierarchy_resource_conflict", "独占资源冲突的原子目标必须有明确执行依赖")
            last_user[resource] = key
    return {key: sorted(value) for key, value in dependencies.items()}, predecessors


def revise_hierarchy(
    previous: dict[str, Any] | None,
    proposal: dict[str, Any] | HierarchyRevision,
    *,
    original_goal: str,
    calls: dict[str, dict[str, Any]],
    allowed_actions: list[str] | None = None,
    budget_units: int | None = None,
    original_obligations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate one local proposal; the original run repository performs its CAS."""
    try:
        revision = HierarchyRevision.model_validate(proposal)
    except ValidationError as exc:
        raise HierarchyError("hierarchy_invalid", "层级计划参数不符合当前协议") from exc
    version = (previous or {}).get("version", 0)
    if revision.expected_version != version:
        _reject("hierarchy_version_conflict", "计划版本已变化，请读取原计划后重新调整")
    if version >= MAX_REVISIONS:
        _reject("hierarchy_revision_limit", "计划调整次数已达边界，必须执行或明确保留阻塞")
    candidates = {candidate.candidate_id: candidate for candidate in revision.alternatives}
    if len(candidates) != len(revision.alternatives) or (
        bool(candidates) != bool(revision.selected_candidate_id)
    ):
        _reject("hierarchy_candidate_invalid", "候选方案须有唯一标识并明确选择其中一项")
    if revision.selected_candidate_id and (
        revision.selected_candidate_id not in candidates
        or candidates[revision.selected_candidate_id].strategy != revision.strategy
    ):
        _reject("hierarchy_candidate_invalid", "所选候选方案与实际分解策略不一致")
    if not isinstance(original_goal, str) or not original_goal.strip():
        _reject("hierarchy_goal_required", "原始任务目标不可缺失")
    digest = canonical_digest(original_goal)
    if previous:
        if previous.get("protocol") != PROTOCOL or previous.get("original_goal_digest") != digest:
            _reject("hierarchy_goal_changed", "原始目标或计划协议不能改变")
        plan = copy.deepcopy(previous)
        if (
            revision.requirements is not None
            and [item.model_dump() for item in revision.requirements] != plan["requirements"]
        ):
            _reject("hierarchy_requirement_changed", "已冻结的原始需求不能删除或改写")
    else:
        requirements = (
            [row.model_dump() for row in revision.requirements]
            if revision.requirements is not None
            else [{"requirement_id": "original", "source": original_goal}]
        )
        original = {row["goal_id"]: row for row in original_obligations or []}
        mapped = (
            bool(original)
            and len(requirements) == len(original)
            and {row["requirement_id"] for row in requirements} == original.keys()
            and all(
                row["source"] == original[row["requirement_id"]]["source"] for row in requirements
            )
        )
        # A frozen inventory is authoritative, not a menu of optional source
        # fragments. Keep the historical whole-request sentinel only when it
        # actually includes every obligation's source (and no external source).
        legacy_whole_request = requirements == [
            {"requirement_id": "original", "source": original_goal}
        ] and all(
            row.get("source_id", "request") == "request" and row["source"] in original_goal
            for row in original.values()
        )
        if (
            not requirements
            or len({row["requirement_id"] for row in requirements}) != len(requirements)
            or (bool(original) and not (mapped or legacy_whole_request))
            or (not original and any(row["source"] not in original_goal for row in requirements))
        ):
            _reject("hierarchy_requirement_invalid", "需求必须完整绑定冻结义务或原始目标连续原文")
        plan = {
            "protocol": PROTOCOL,
            "version": 0,
            "root_node_id": ROOT_NODE_ID,
            "original_goal_digest": digest,
            "requirements": requirements,
            "requirements_status": "model_proposed_not_independently_verified",
            "nodes": {
                ROOT_NODE_ID: {
                    "node_id": ROOT_NODE_ID,
                    "parent_node_id": "",
                    "goal": original_goal,
                    "kind": "composite",
                    "covers": [row["requirement_id"] for row in requirements],
                    "depends_on": [],
                    "capability": None,
                    "blocked_on": "",
                    "budget_units": budget_units,
                    "allowed_actions": copy.deepcopy(allowed_actions),
                    "context_keys": None,
                    "exclusive_resources": [],
                }
            },
            "revisions": [],
        }
    nodes = plan["nodes"]
    parent_id = revision.parent_node_id
    if parent_id not in nodes or nodes[parent_id]["kind"] != "composite":
        _reject("hierarchy_not_composite", "只能细化同一任务树内的复合目标")
    if not revision.nodes:
        _reject("hierarchy_coverage_gap", "不能用空分解删除尚需完成的父目标")
    incoming = {node.node_id: node.model_dump(mode="json") for node in revision.nodes}
    if len(incoming) != len(revision.nodes):
        _reject("hierarchy_node_duplicate", "子目标标识不能重复")
    children = _children(nodes)
    old_direct = set(children[parent_id])
    replacements = dict(_replacement_map(plan))
    repair_sources = {target: source for source, target in revision.replacements.items()}
    if len(repair_sources) != len(revision.replacements) or any(
        source not in old_direct
        or source in replacements
        or source not in incoming
        or target in nodes
        or target not in incoming
        for source, target in revision.replacements.items()
    ):
        _reject("hierarchy_replacement_invalid", "只能为未替代的原同层目标增加唯一新目标")
    if ROOT_NODE_ID in incoming or any(key in nodes and key not in old_direct for key in incoming):
        _reject("hierarchy_identity_conflict", "不能移动已有目标、引用父目标或重用其他分支标识")
    removed = old_direct - incoming.keys()
    for key in list(removed):
        removed.update(_descendants(key, children))
    protected = set()
    for call in calls.values():
        bound_node = call.get("goal_node_id")
        if isinstance(bound_node, str) and bound_node in nodes:
            protected.update({bound_node, *_ancestors(bound_node, nodes)})
    if protected & removed:
        _reject("hierarchy_started_node", "已提交业务的目标及其祖先不能删除")
    for key in removed:
        del nodes[key]
    for key, node in incoming.items():
        node["parent_node_id"] = parent_id
        if key in repair_sources:
            source = nodes[repair_sources[key]]
            for field in ("allowed_actions", "context_keys", "budget_units"):
                if node[field] is None:
                    node[field] = copy.deepcopy(source[field])
            for field in ("depends_on", "exclusive_resources"):
                node[field] = sorted(set(node[field]) | set(source[field]))
        for field in ("allowed_actions", "context_keys"):
            if node[field] is None:
                node[field] = copy.deepcopy(nodes[parent_id][field])
        if key in protected and node != nodes[key]:
            _reject("hierarchy_started_node", "已提交业务的目标及其祖先不能重新解释")
        nodes[key] = node
    if revision.replacements:
        replacements.update(revision.replacements)
        plan["replacements"] = replacements
    _validate_replacement_receipts(plan, calls)
    if previous and nodes == previous["nodes"]:
        _reject("hierarchy_no_progress", "计划没有结构变化，不能以重复分解代替执行")
    dependencies, _ = _validate_tree(plan)
    if previous and any(
        dependencies.get(key) != previous["execution_dependencies"].get(key)
        for key in protected
        if key in previous["execution_dependencies"]
    ):
        _reject("hierarchy_started_node", "已提交业务目标的展开执行依赖不能改变")
    plan["execution_dependencies"] = dependencies
    plan["version"] = version + 1
    plan["strategy"] = revision.strategy
    plan["reason"] = revision.reason
    plan["decision"] = {
        "estimate_status": "model_estimates_not_measured",
        "strategy": revision.strategy,
        "reason": revision.reason,
        "estimated_direct_cost_units": revision.estimated_direct_cost_units,
        "estimated_decomposition_cost_units": revision.estimated_decomposition_cost_units,
        "benefit_reason": revision.benefit_reason or revision.reason,
        "alternatives": [candidate.model_dump(mode="json") for candidate in revision.alternatives],
        "selected_candidate_id": revision.selected_candidate_id,
    }
    plan["revisions"].append(
        {
            "version": version + 1,
            "parent_node_id": parent_id,
            "proposal": revision.model_dump(mode="json"),
            "previous_digest": canonical_digest(previous),
            "tree_digest": canonical_digest(nodes),
        }
    )
    plan["quality"] = _quality(plan)
    return plan


def _quality(plan: dict[str, Any]) -> dict[str, Any]:
    children = _children(plan["nodes"])
    leaves = [
        node
        for key, node in plan["nodes"].items()
        if not children[key] and key not in plan.get("replacements", {})
    ]
    executable = sum(node["kind"] == "atomic" and not node["blocked_on"] for node in leaves)
    return {
        "declared_coverage": 1.0,
        "independent_semantic_coverage": "unverified",
        "exact_duplicate_rate": 0.0,
        "declared_executable_rate": executable / len(leaves) if leaves else 0.0,
        "node_count": len(plan["nodes"]) - 1,
        "maximum_depth": max(len(_ancestors(key, plan["nodes"])) for key in plan["nodes"]),
    }


def hierarchy_identity(
    plan: dict[str, Any] | None, calls: dict[str, dict[str, Any]] | None = None
) -> str:
    """Bind review to both the exact plan and its original action associations."""
    fields = (
        "goal_node_id", "hierarchy_plan_version", "child_task_id", "child_run_id", "fingerprint", "state",
    )
    bindings = [
        {
            "call_id": call_id,
            **{key: call.get(key) for key in fields},
            "receipt_digest": canonical_digest(call.get("receipt") or {}),
        }
        for call_id, call in sorted((calls or {}).items())
        if call.get("goal_node_id")
    ]
    return canonical_digest({"plan": plan, "bindings": bindings})


def _hierarchy_states(plan: dict[str, Any], calls: dict[str, dict[str, Any]]):
    """Validate all evidence without building the public view during dispatch."""
    if plan.get("protocol") != PROTOCOL:
        _reject("hierarchy_invalid", "层级任务协议无效")
    nodes = plan["nodes"]
    children = _children(nodes)
    replacements = _replacement_map(plan)
    dependencies, predecessors = _validate_tree(plan)
    _validate_replacement_receipts(plan, calls)
    if dependencies != plan.get("execution_dependencies"):
        _reject("hierarchy_dependency_invalid", "持久计划的执行依赖与目标树不一致")
    by_goal: dict[str, dict[str, dict[str, Any]]] = {}
    for call_id, call in calls.items():
        node_id = call.get("goal_node_id")
        if node_id and (node_id not in nodes or nodes[node_id]["kind"] != "atomic"):
            _reject("hierarchy_evidence_mismatch", "业务回执关联的原子目标不存在")
        if node_id:
            by_goal.setdefault(node_id, {})[call_id] = call
    snapshots: dict[str, dict[str, Any]] = {}
    ancestors = {key: _ancestors(key, nodes) for key in nodes}
    for key in sorted(nodes, key=lambda item: len(ancestors[item]), reverse=True):
        node = nodes[key]
        aliases = by_goal.get(key, {})
        associated = {
            (call.get("child_task_id"), call.get("fingerprint")): call
            for call in aliases.values()
        }
        state = "pending"
        if node["blocked_on"]:
            state = "blocked"
        elif children[key]:
            states = {
                snapshots[child]["state"] for child in children[key] if child not in replacements
            }
            state = (
                "verified"
                if states == {"verified"}
                else "blocked"
                if states & {"blocked", "unknown", "failed", "cancelled", "rejected"}
                else "running"
                if states & {"running", "verified"}
                else "pending"
            )
        elif node["kind"] == "composite":
            state = "unexpanded"
        elif not node["capability"]:
            state = "blocked"
        elif associated:
            # A leaf owns exactly one original action. Aliases share that action,
            # but two independent operations cannot stand in for one proof.
            call = next(iter(associated.values()))
            receipt = call.get("receipt") or {}
            fields = ("state", "child_run_id", "tool_id", "action", "hierarchy_plan_version")
            consistent = all(
                item.get("receipt") == receipt
                and all(item.get(k) == call.get(k) for k in fields)
                and type(item.get("hierarchy_plan_version")) is int
                and all(
                    (item.get("receipt") or {}).get(k) is receipt.get(k) for k in ("success", "verified")
                )
                for item in aliases.values()
            )
            valid = (
                len(associated) == 1
                and consistent
                and call.get("state") == "completed"
                and receipt.get("status") == "completed"
                and receipt.get("success") is True
                and receipt.get("verified") is True
                and bool(call.get("child_task_id"))
                and bool(call.get("child_run_id"))
                and receipt.get("task_id") == call["child_task_id"]
                and receipt.get("run_id") == call["child_run_id"]
                and 1 <= call["hierarchy_plan_version"] <= plan["version"]
                and (call.get("tool_id"), call.get("action"))
                == (node["capability"]["tool_id"], node["capability"]["action"])
            )
            state = call.get("state") if consistent else "unknown"
            if state == "completed":
                state = "verified" if valid else "blocked"
            elif state not in {
                "claimed", "submitted", "running", "failed", "cancelled", "rejected", "blocked",
            }:
                state = "unknown"
        snapshots[key] = {
            "state": state,
            "child_node_ids": list(children[key]),
            "call_ids": sorted(aliases),
            "task_ids": sorted(str(identity[0]) for identity in associated),
        }
    # A verified descendant cannot stand in for an upstream receipt that has
    # become unknown. Reuse the full predecessor sets from resource validation.
    unblocked = {k for k in predecessors if not any(nodes[p]["blocked_on"] for p in ancestors[k])}
    verified = {k for k in unblocked if snapshots[k]["state"] == "verified"}
    eligible = {k for k in unblocked if predecessors[k] <= verified}
    return children, replacements, eligible, snapshots


def hierarchy_snapshot(
    plan: dict[str, Any] | None, calls: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Project leaf evidence upward; successful tools never certify root semantics."""
    if not plan:
        digest = hierarchy_identity(None, calls)
        return {
            "version": 0,
            "hierarchy_digest": digest,
            "digest": digest,
            "root_node_id": ROOT_NODE_ID,
            "nodes": {},
            "execution_dependencies": {},
            "status": "not_planned",
            "completed": False,
            "all_business_verified": False,
            "original_goal_verification_required": True,
            "quality": {},
            "requirements": [],
            "requirements_status": "not_proposed",
            "decision": {},
            "recent_revisions": [],
            "limits": {
                "max_depth": MAX_DEPTH,
                "max_nodes": MAX_NODES,
                "max_children": MAX_CHILDREN,
                "max_revisions": MAX_REVISIONS,
            },
        }
    children, replacements, eligible, snapshots = _hierarchy_states(plan, calls)
    nodes = plan["nodes"]
    for key, row in snapshots.items():
        snapshots[key] = {**copy.deepcopy(nodes[key]), **row}
    active = sorted(_leaves(ROOT_NODE_ID, children) - replacements.keys())
    ready = [
        key for key in active
        if key in eligible and nodes[key]["kind"] == "atomic" and snapshots[key]["state"] == "pending"
    ]
    repair_view: dict[str, Any] = {}
    if replacements:
        reverse = {target: source for source, target in replacements.items()}
        for key, row in snapshots.items():
            resolved = _resolve_replacement(key, replacements)
            row.update(
                replacement_node_id=replacements.get(key, ""),
                resolved_node_id=resolved,
                repair_sources=_repair_sources(key, reverse),
                effective_state=snapshots[resolved]["state"],
            )
        repair_view["replacements"] = copy.deepcopy(replacements)
    digest = hierarchy_identity(plan, calls)
    return {
        "version": plan["version"],
        "hierarchy_digest": digest,
        "digest": digest,
        "root_node_id": ROOT_NODE_ID,
        "nodes": snapshots,
        "execution_dependencies": copy.deepcopy(plan["execution_dependencies"]),
        "active_leaf_node_ids": active,
        "ready_node_ids": ready,
        "status": snapshots[ROOT_NODE_ID]["state"],
        "completed": snapshots[ROOT_NODE_ID]["state"] == "verified",
        "all_business_verified": snapshots[ROOT_NODE_ID]["state"] == "verified",
        "original_goal_verification_required": True,
        "quality": copy.deepcopy(plan["quality"]),
        "requirements": copy.deepcopy(plan["requirements"]),
        "requirements_status": plan["requirements_status"],
        "decision": copy.deepcopy(plan["decision"]),
        "recent_revisions": [
            {
                "version": revision["version"],
                "parent_node_id": revision["parent_node_id"],
                "reason": revision["proposal"]["reason"],
                "strategy": revision["proposal"]["strategy"],
                "tree_digest": revision["tree_digest"],
            }
            for revision in plan["revisions"][-8:]
        ],
        **repair_view,
    }


def validate_hierarchy_call(
    plan: dict[str, Any],
    calls: dict[str, dict[str, Any]],
    *,
    node_id: str,
    tool_id: str,
    action: str,
    schema_digest: str | None = None,
) -> dict[str, Any]:
    """Check one leaf's declared scope and prerequisites before the existing claim."""
    node = plan["nodes"].get(node_id)
    if node is None or node["kind"] != "atomic":
        _reject("hierarchy_atomic_required", "业务动作必须绑定当前计划的原子目标")
    if node_id in _replacement_map(plan):
        _reject("hierarchy_replaced_node", "原目标已由显式前向修复接续，只能读取原回执")
    ancestors = _ancestors(node_id, plan["nodes"])
    if not node["capability"] or any(plan["nodes"][k]["blocked_on"] for k in [node_id, *ancestors]):
        _reject("hierarchy_precondition_missing", "原子目标的前置条件尚未满足")
    capability = node["capability"]
    if (tool_id, action) != (capability["tool_id"], capability["action"]) or (
        schema_digest is not None and capability["schema_digest"] != schema_digest
    ):
        _reject("hierarchy_capability_mismatch", "实际业务能力与当前原子目标的契约不一致")
    _, replacements, eligible, _ = _hierarchy_states(plan, calls)
    if node_id not in eligible:
        _reject("hierarchy_dependency_pending", "原子目标的执行依赖尚未获得独立核验回执")
    resolved: dict[str, Any] = copy.deepcopy(node)
    repair_sources = _repair_sources(node_id, {v: k for k, v in replacements.items()})
    resolved["ancestor_node_ids"] = ancestors
    limits = {
        key: plan["nodes"][key]["budget_units"]
        for key in [node_id, *repair_sources, *ancestors]
        if plan["nodes"][key]["budget_units"] is not None
    }
    resolved["budget_scope_limits"] = limits
    resolved["budget_units"] = min(limits.values(), default=None)
    if repair_sources:
        resolved["repair_sources"] = repair_sources
    return resolved


def hierarchy_view(
    snapshot: dict[str, Any], *, node_id: str = ROOT_NODE_ID, offset: int = 0, limit: int = 24
) -> dict[str, Any]:
    """Bound model-facing tree pages without truncating authoritative evidence."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 32:
        _reject("hierarchy_page_invalid", "任务树分页起点须非负，分页数量须为 1 至 32")
    nodes = snapshot["nodes"]
    if not isinstance(node_id, str) or (
        node_id not in nodes and not (not nodes and node_id == ROOT_NODE_ID)
    ):
        _reject("hierarchy_node_missing", "分页目标不属于当前任务树")
    ordered: list[str] = []
    pending = [node_id] if nodes else []
    while pending:
        current = pending.pop(0)
        if current in ordered:
            _reject("hierarchy_cycle", "任务树分页遇到重复归属")
        ordered.append(current)
        pending.extend(nodes[current]["child_node_ids"])
    page = ordered[offset : offset + limit]
    selected = nodes.get(node_id)
    return {
        **snapshot,
        "nodes": {key: copy.deepcopy(nodes[key]) for key in page},
        "execution_dependencies": {
            key: copy.deepcopy(snapshot["execution_dependencies"].get(key, [])) for key in page
        },
        "selected_root": (
            {key: selected[key] for key in ("node_id", "parent_node_id", "kind", "state")}
            if selected
            else None
        ),
        "total_nodes": len(ordered),
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(ordered) else None,
        "truncated": len(page) < len(ordered),
    }
