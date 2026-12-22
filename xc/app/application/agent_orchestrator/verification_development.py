"""Owned development files and native pytest evidence on the original SQL call.

This adapter selects no planner or executor. Git, the existing safe file ports,
pytest and the original approval/run ledgers retain their normal ownership.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.application.agent_orchestrator.development_workspace_evidence import (
    _MAX_BYTES,
    _git,
    _git_identity,
    _path,
    _root,
    development_file,
    read_development_file,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

_EMPLOYEE = ("employee", "execute")
_ENGINEERING = ("super_employee", "develop")
_SCOPE_FIELDS = ("employee_tool_allowlist", "_credential_authorization", "mutation_policy")
_ACTIONS = {
    ("fhd-core-maintainer", "write_file"),
    ("fhd-core-maintainer", "run_pytest"),
    ("vibe-coding-maintainer", "read_file"),
}
_EMPTY_PYTEST_CONFIG = b"[pytest]\n"
_EMPTY_CONFIG_FACT = {
    "path": "",
    "exists": False,
    "sha256": hashlib.sha256(_EMPTY_PYTEST_CONFIG).hexdigest(),
    "size_bytes": len(_EMPTY_PYTEST_CONFIG),
}
_CONFIG_NAMES = (
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "conftest.py",
)
_CONTEXT_FLAGS = (
    "_development_contract",
    "employee_collaboration_skip",
    "human_approved",
    "approved_by",
    "approved",
    "auto_approve",
    "skip_approval",
)


def development_action(params: dict) -> tuple[str, str]:
    employee = str(
        next(
            (params[k] for k in ("employee_id", "pack_id", "tool_name", "id") if params.get(k)), ""
        )
    ).strip()
    payload = params.get("input")
    if not isinstance(payload, dict) or payload.get("handler") != "specialized":
        return "", ""
    skill = payload.get("management_skill_id")
    if skill:
        from app.mod_sdk.duty_roster import load_duty_roster_document

        if (
            not isinstance(skill, str)
            or load_duty_roster_document().get("management_skill_owners", {}).get(skill) != employee
        ):
            return "", ""
        employee = skill
    tool = str(payload.get("tool") or "").strip()
    return (employee, tool) if (employee, tool) in _ACTIONS else ("", "")


def _pack(employee: str) -> dict:
    from app.application.employee_runtime.loader import (
        load_employee_pack_from_disk,
        verify_direct_python_pack_trust,
    )
    from app.mod_sdk.duty_roster import load_duty_roster_document
    from app.mod_sdk.employee_specialized_tools import get_employee_tools

    official = load_duty_roster_document().get("management_skill_owners", {}).get(employee)
    pack = load_employee_pack_from_disk(official or employee)
    if (
        pack.get("pack_id") != (official or employee)
        or not verify_direct_python_pack_trust(pack["pack_dir"])[0]
        or not any(
            owner == employee and tool in get_employee_tools(employee) for owner, tool in _ACTIONS
        )
    ):
        raise PermissionError("development employee is not a trusted installed capability")
    return pack


def trusted_development_reader(params: dict) -> bool:
    if development_action(params) != ("vibe-coding-maintainer", "read_file"):
        return False
    try:
        _pack("vibe-coding-maintainer")
        return True
    except (OSError, TypeError, ValueError, KeyError):
        return False


def development_execution_policy(params: dict) -> tuple[str, bool] | None:
    _, tool = development_action(params)
    if tool == "read_file" and trusted_development_reader(params):
        return "low", True
    return ("high", False) if tool in {"write_file", "run_pytest"} else None


def _params(params: dict) -> dict:
    payload = params.get("input")
    value = payload.get("params") if isinstance(payload, dict) else None
    if not isinstance(value, dict):
        raise ValueError("development tool params must be an object")
    return value


def _pytest_files(params: dict, root: Path) -> list[str]:
    args = params.get("args")
    if not isinstance(args, list) or not args or len(args) > 32:
        raise ValueError("pytest requires an explicit bounded list of original test files")
    files = []
    for value in args:
        if value in ("-q", "--tb=short"):
            continue
        path = _path(root, value)
        if path.suffix != ".py" or not path.is_file():
            raise ValueError("pytest targets must be explicit Python files without selectors")
        files.append(value)
    if not files or len(files) != len(set(files)) or params.get("env"):
        raise ValueError("pytest scope or environment is not an approved file set")
    return sorted(files)


def _config_files(root: Path, files: list[str]) -> list[str]:
    directories = {root}
    for name in files:
        directory = _path(root, name).parent
        while directory != root:
            directories.add(directory)
            directory = directory.parent
    paths = {
        (directory / name).relative_to(root).as_posix()
        for directory in directories
        for name in _CONFIG_NAMES
    }
    if len(paths) > 192:
        raise ValueError("pytest configuration exceeds the evidence budget")
    return sorted(paths)


def _pytest_configuration(root: Path, files: list[str], frozen: list[dict]) -> dict:
    """Use pytest's own selection rules without importing or collecting project code."""
    try:
        from _pytest.config.exceptions import UsageError
        from _pytest.config.findpaths import get_common_ancestor, locate_config
        from _pytest.outcomes import Failed
    except ImportError as exc:
        raise ValueError("the original native pytest configuration reader is unavailable") from exc

    ancestor = get_common_ancestor(root, [_path(root, name).parent for name in files])
    try:
        selected = locate_config(root, [ancestor])[1]
    except (UsageError, Failed) as exc:
        raise ValueError("the original native pytest configuration is invalid") from exc
    if selected is None:
        return _EMPTY_CONFIG_FACT.copy()
    try:
        relative = selected.relative_to(root).as_posix()
    except ValueError as exc:
        raise ValueError("pytest configuration is outside the approved Git workspace") from exc
    observed = development_file(root, relative)
    if observed not in frozen:
        raise ValueError("selected pytest configuration is outside the approved file scope")
    return observed


def _development_write_versions(run: Any, root: Path) -> dict[str, tuple[Any, Any]]:
    """Keep every original receipt, selecting the latest verified version per path."""
    from app.application.agent_orchestrator.result_verification import (
        _accepted_report_valid,
        _binding_valid,
    )
    from app.domain.task_lifecycle.results import (
        execution_result_outcome_unknown,
        execution_result_proven_not_executed,
    )

    versions = {}
    identity = _git_identity(root)
    owners = None
    for call in run.tool_calls:
        if (call.tool_id, call.action) != _EMPLOYEE:
            continue
        if development_action(call.params)[1] != "write_file":
            continue
        if owners is None:
            # Preserve the first matching SQL step even for duplicate historical IDs.
            owners = {item.step_id: item for item in reversed(run.steps)}
        owner = owners.get(call.step_id)
        if owner is None:
            raise ValueError("development write lost its original SQL step")
        original = replace(
            owner, params=copy.deepcopy(call.params), output=copy.deepcopy(call.output)
        )
        contract = call.metadata.get("verification_contract") or {}
        if (
            call.status not in {"completed", "failed"}
            or execution_result_outcome_unknown(call.output, include_execution=True)
            or not _binding_valid(
                run, original, call, run.metadata.get("runtime_context") or {}, contract
            )
        ):
            raise ValueError("an original development write still requires reconciliation")
        if call.status == "failed" and execution_result_proven_not_executed(call.output):
            continue
        frozen = contract.get("development") or {}
        params = _params(call.params)
        name = params.get("path")
        if (
            call.status != "completed"
            or call.output.get("success") is not True
            or (call.metadata.get("verification") or {}).get("status") != "verified"
            or not _accepted_report_valid(run, original, call)
            or frozen.get("tool") != "write_file"
            or any(frozen.get(key) != value for key, value in identity.items())
            or not isinstance(name, str)
            or [item.get("path") for item in frozen.get("files", [])] != [name]
            or not isinstance(params.get("content"), str)
            or frozen.get("expected_sha256")
            != hashlib.sha256(params["content"].encode()).hexdigest()
        ):
            raise ValueError("an original development write has no valid independent verification")
        _path(root, name)
        versions[name] = (original, call)
    return versions


def _development_sources(run: Any, root: Path) -> tuple[list[dict], list[dict]]:
    files, receipts = [], []
    for name, (_step, call) in sorted(_development_write_versions(run, root).items()):
        contract = call.metadata["verification_contract"]
        frozen = contract["development"]
        observed = development_file(root, name)
        if observed["sha256"] != frozen["expected_sha256"]:
            raise ValueError("the latest verified development source changed")
        files.append(observed)
        receipts.append(
            {
                "path": name,
                "call_id": call.call_id,
                "step_id": call.step_id,
                "contract_sha256": contract["contract_sha256"],
                "output_sha256": call.metadata["verification_output_sha256"],
                "report_sha256": call.metadata["verification"]["report_sha256"],
            }
        )
    return files, receipts


def _development_file_commitments(frozen: dict) -> dict[str, dict]:
    """Use one immutable file fact for both test targets and verified writes."""
    files = {}
    for item in frozen["files"] + frozen.get("source_files", []):
        name = item["path"]
        if name in files and files[name] != item:
            raise ValueError("conflicting development file commitments")
        files[name] = item
    return files


def development_approval_scope(run: Any, step: Any) -> dict:
    """Freeze bytes/configuration, never import or collect project tests pre-approval."""
    _, tool = development_action(step.params)
    if (step.tool_id, step.action) != _EMPLOYEE or not tool:
        return {}
    root = _root()
    params = _params(step.params)
    scope = {"protocol": "xcagi.development.v1", "tool": tool, **_git_identity(root)}
    if tool in {"read_file", "write_file"}:
        if set(params) - {"path", "content", "confirm"}:
            raise ValueError("development file operation contains unapproved controls")
        path = params.get("path")
        if not isinstance(path, str):
            raise ValueError("development path must be a nonempty relative path")
        scope["files"] = [development_file(root, path, missing=tool == "write_file")]
        if tool == "write_file":
            content = params.get("content")
            if not isinstance(content, str) or len(content.encode()) > _MAX_BYTES:
                raise ValueError("development write content is unavailable or too large")
            if Path(path).suffix != ".py":
                raise ValueError("controlled development writes require a Python source file")
            scope["expected_sha256"] = hashlib.sha256(content.encode()).hexdigest()
    else:
        if set(params) - {"args", "timeout"}:
            raise ValueError("pytest contains unapproved controls")
        from app.mod_sdk.employee_specialized_tools import quality_interpreter_identity

        scope["host_interpreter"] = quality_interpreter_identity()
        files = _pytest_files(params, root)
        scope["test_files"] = files
        scope["files"] = [development_file(root, name) for name in files]
        scope["configuration"] = [
            development_file(root, name, missing=True) for name in _config_files(root, files)
        ]
        scope["pytest_configuration"] = _pytest_configuration(root, files, scope["configuration"])
        scope["source_files"], scope["source_receipts"] = _development_sources(run, root)
        _development_file_commitments(scope)
    return scope


def capture_development(run: Any, step: Any, context: dict) -> dict:
    try:
        return development_approval_scope(run, step)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return {"protocol": "xcagi.development.v1", "error": "development_scope_unavailable"}


def _actor(context: dict, employee: str) -> None:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.mod_sdk.product_plane import is_enterprise_client_plane

    actor = _bound_actor(context)
    if actor.role != "admin" or actor.tier != "admin" or actor.tenant_id is not None:
        raise PermissionError("development operations require the original host administrator")
    if is_enterprise_client_plane() or context.get("_mod_authorization"):
        raise PermissionError(
            "development operations are unavailable in a customer execution plane"
        )
    authorization = {key: value for key, value in context.items() if key != "_tool_approval_scope"}
    if actor_tool_denial("employee", "execute", authorization) is not None:
        raise PermissionError("development employee permission was revoked")
    _pack(employee)


def _original_repository(error: Exception):
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    repository = get_agent_run_repository()
    if not isinstance(repository, SQLAlchemyAgentRunRepository):
        raise error
    return repository


def development_context(params: dict, context: dict) -> dict:
    """Rebuild execution evidence from the original durable call, not input flags."""
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches
    from app.application.agent_orchestrator.result_verification import _scope
    from app.application.agent_orchestrator.task_background import task_execution_context

    employee, tool = development_action(params)
    if not tool:
        raise PermissionError("unsupported controlled development operation")
    clean = {key: value for key, value in context.items() if key not in _CONTEXT_FLAGS}
    _actor(clean, employee)
    repository = _original_repository(
        PermissionError("development execution requires the original SQL ledger")
    )
    run = repository.get(str(clean.get("run_id") or ""))
    step = call = None
    if run:
        step_id, call_id = clean.get("step_id"), clean.get("call_id")
        step = next((s for s in run.steps if s.step_id == step_id), None)
        call = next((c for c in run.tool_calls if c.call_id == call_id), None)
    if (
        run is None
        or step is None
        or call is None
        or run.status != "running"
        or step.status != "running"
        or call.status != "running"
        or (step.tool_id, step.action) != _EMPLOYEE
        or step.params != params
        or call.params != params
        or clean.get("node_id") != step.node_id
        or clean.get("input_sha256") != canonical_hash(params)
        or clean.get("idempotency_key") != task_execution_context(run, step)["idempotency_key"]
    ):
        raise PermissionError("development operation is not the original active SQL call")
    contract = call.metadata.get("verification_contract") or {}
    from app.application.agent_orchestrator.run_models import active_plan_steps

    original = run.metadata.get("runtime_context") or {}
    if (
        contract.get("protocol") != "xcagi.result-verification.v1"
        or contract.get("contract_sha256")
        != canonical_hash(
            {key: value for key, value in contract.items() if key != "contract_sha256"}
        )
        or contract.get("scope") != _scope(run, clean)
        or (contract.get("step_id"), contract.get("node_id"), contract.get("call_id"))
        != (step.step_id, step.node_id, call.call_id)
        or (call.step_id, call.node_id, call.tool_id, call.action)
        != (step.step_id, step.node_id, "employee", "execute")
        or contract.get("input_sha256") != canonical_hash(params)
        or contract.get("attempt") != step.attempt_count
        or not any(item.step_id == step.step_id for item in active_plan_steps(run))
        or any(clean.get(key) != original.get(key) for key in _SCOPE_FIELDS)
    ):
        raise PermissionError("development call scope changed")
    frozen = contract.get("development") or {}
    current = development_approval_scope(run, step)
    if frozen != current or frozen.get("error"):
        raise PermissionError(
            "development files, configuration or host interpreter changed after admission"
        )
    if tool != "read_file":
        if not approval_scope_matches(run, step):
            raise PermissionError("development operation requires its original SQL approval")
        receipt = run.metadata.get("approval_receipt") or {}
        approver = str(receipt.get("approved_by") or "")
        if not approver:
            raise PermissionError("development approval has no original approver")
        clean.update(human_approved=True, approved_by=approver)
    clean.update(
        workspace_root=str(_root()),
        _development_contract=copy.deepcopy(frozen),
        employee_collaboration_skip=True,
    )
    return clean


def development_preflight(step: Any, context: dict) -> tuple[dict, dict | None]:
    clean = {key: value for key, value in context.items() if key not in _CONTEXT_FLAGS}
    if (step.tool_id, step.action) != _EMPLOYEE or not development_action(step.params)[1]:
        return clean, None
    try:
        return development_context(step.params, clean), None
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        return clean, {
            "success": False,
            "error_code": "development_execution_denied",
            "message": str(exc),
            "retryable": False,
            "execution": {"outcome": "not_executed", "committed": False},
        }


def specialized_development_context(employee: str, payload: dict, context: dict) -> dict:
    """Preserve legacy local tool ports; signed/SQL calls must rebind their real scope."""
    payload = dict(payload)
    if context.get("_management_skill_id"):
        payload.setdefault("management_skill_id", context["_management_skill_id"])
    params = {"employee_id": employee, "input": payload}
    if not development_action(params)[1]:
        if "_development_contract" in context:
            raise PermissionError("a host development contract cannot authorize another capability")
        return context
    if not any(
        key in context for key in ("_actor_authorization", "_development_contract", "run_id")
    ):
        return context
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository

    run = get_agent_run_repository().get(str(context.get("run_id") or ""))
    step = (
        next((s for s in run.steps if s.step_id == context.get("step_id")), None) if run else None
    )
    if (
        step is None
        or step.params.get("employee_id") != employee
        or any(
            (step.params.get("input") or {}).get(key) != payload.get(key)
            for key in ("handler", "tool", "params", "management_skill_id")
        )
    ):
        raise PermissionError("development employee payload differs from its original SQL call")
    return development_context(step.params, context)


def development_diff(root: Path, files: list[str]) -> str:
    return _git(root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--", *files)


def development_report_path(context: dict) -> str:
    return ".xcagi/development/" + canonical_hash([context["run_id"], context["call_id"]]) + ".xml"


def development_pytest_configuration(context: dict, *, create: bool = False) -> Path:
    """Bind the one approved pytest process to its frozen native configuration."""
    from app.application.shipment_excel_elt_security import _open_elt_output_under_root

    root = _root()
    configuration = context["_development_contract"]["pytest_configuration"]
    if configuration["path"]:
        path = _path(root, configuration["path"])
        if development_file(root, configuration["path"]) != configuration:
            raise ValueError("the selected pytest configuration changed")
        return path
    if configuration != _EMPTY_CONFIG_FACT:
        raise ValueError("the host pytest configuration commitment changed")
    relative = development_report_path(context).removesuffix(".xml") + ".ini"
    path = _path(root, relative)
    if create and not os.path.lexists(path):
        with _open_elt_output_under_root(path, root) as stream:
            stream.write(_EMPTY_PYTEST_CONFIG)
    if read_development_file(root, relative) != _EMPTY_PYTEST_CONFIG:
        raise ValueError("the original host pytest configuration requires reconciliation")
    return path


def _junit(root: Path, report: str, test_files: list[str]) -> dict:
    document = fromstring(read_development_file(root, report))
    cases = document.findall(".//testcase")
    if not cases or any(
        case.find(tag) is not None for case in cases for tag in ("failure", "error", "skipped")
    ):
        raise ValueError("native pytest did not pass every collected case")

    # Pytest emits a testsuites wrapper (or one testsuite). A report with
    # passing testcase elements but contradictory suite counts cannot attest
    # that every collected case passed.
    def totals_match(suite, count):
        expected = {"tests": str(count), "failures": "0", "errors": "0", "skipped": "0"}
        optional = suite.tag == "testsuites"
        return all(suite.get(k, v if optional else None) == v for k, v in expected.items())

    suites = [document] if document.tag == "testsuite" else document.findall("./testsuite")
    counts = [len(suite.findall("./testcase")) for suite in suites]
    if (
        document.tag not in {"testsuite", "testsuites"}
        or sum(counts) != len(cases)
        or not all(map(totals_match, suites, counts))
        or (document.tag == "testsuites" and not totals_match(document, len(cases)))
    ):
        raise ValueError("native pytest suite totals contradict collected cases")
    manifests = [
        item.get("value", "")
        for suite in suites
        for item in suite.iterfind("./properties/property[@name='xcagi_development_cases']")
    ]
    if len(manifests) != 1:
        raise ValueError("native pytest collection evidence is unavailable")
    collected = json.loads(manifests[0])
    actual: list[str] = []
    for case in cases:
        identities = [
            p.get("value")
            for p in case.iterfind("./properties/property[@name='xcagi_development_nodeid']")
        ]
        if len(identities) != 1 or not identities[0]:
            raise ValueError("native pytest case identity is unavailable")
        actual.append(identities[0])
    if (
        not isinstance(collected, list)
        or sorted(actual) != sorted(collected)
        or len(actual) != len(set(actual))
        or {node.split("::", 1)[0] for node in actual} != set(test_files)
    ):
        raise ValueError("native pytest collection was reduced or changed")
    return {"cases": actual, "tests": len(actual), "failures": 0, "errors": 0, "skipped": 0}


def development_observation(context: dict, *, report_path: str = "", returncode: int = 0) -> dict:
    frozen = context["_development_contract"]
    root = _root()
    names = list(_development_file_commitments(frozen))
    result = {
        "protocol": "xcagi.development.v1",
        "tool": frozen["tool"],
        **_git_identity(root),
        "files": [development_file(root, name) for name in names],
        "git_diff_sha256": hashlib.sha256(development_diff(root, names).encode()).hexdigest(),
    }
    if frozen["tool"] == "run_pytest":
        result.update(
            returncode=returncode,
            report=development_file(root, report_path),
            junit=_junit(root, report_path, frozen["test_files"]) if returncode == 0 else {},
        )
    return result


def publish_development_result(result: dict, context: dict) -> dict:
    from app.application.agent_orchestrator.artifact_files import store_scoped_run_file

    outputs = (result.get("result") or {}).get("outputs") or []
    candidates = [
        item["output"]["development_evidence"]
        for item in outputs
        if isinstance(item, dict)
        and isinstance(item.get("output"), dict)
        and isinstance(item["output"].get("development_evidence"), dict)
    ]
    if result.get("success") is not True or len(candidates) != 1:
        return result
    evidence = candidates[0]
    artifact = store_scoped_run_file(
        json.dumps(evidence, sort_keys=True, ensure_ascii=False).encode(),
        name="development-evidence.json",
        context=context,
    )
    return {
        **result,
        "development_evidence": evidence,
        "file_path": artifact["uri"],
        "artifacts": [artifact],
    }


def _development_artifact(run, step, call, output, context, evidence) -> dict:
    from app.application.agent_orchestrator.artifact_files import read_verified_run_file
    from app.application.agent_orchestrator.verification_readback import _report

    artifacts = output.get("artifacts")
    if not isinstance(artifacts, list) or len(artifacts) != 1:
        raise ValueError("development operation has no unique original artifact")
    artifact = artifacts[0]
    metadata = artifact.get("metadata") or {}
    if artifact.get("artifact_type") != "file" or any(
        str(metadata.get(key)) != str(value)
        for key, value in {
            "run_id": run.run_id,
            "step_id": step.step_id,
            "node_id": step.node_id,
            "call_id": call.call_id,
            "params_sha256": canonical_hash(step.params),
            "owner_user_id": context["user_id"],
            "tenant_id": context["tenant_id"],
        }.items()
    ):
        raise ValueError("development artifact is not bound to the original invocation")
    content = read_verified_run_file(run.run_id, artifact)
    if len(content) > _MAX_BYTES or json.loads(content) != evidence:
        raise ValueError("development artifact differs from its original evidence")
    return _report(
        "verified",
        "result_verified",
        "run_artifact",
        artifact_id=artifact["artifact_id"],
        sha256=metadata["sha256"],
        size_bytes=len(content),
        run_id=run.run_id,
        tenant_id=str(context["tenant_id"]),
        owner_user_id=str(context["user_id"]),
        verification_scope="artifact_integrity",
        format="json",
    )


def _superseded_development_file(
    run: Any, step: Any, call: Any, root: Path, expected: dict, observed: list, evidence: dict
) -> bool:
    """Recognize the earlier receipt when a later approved write owns the current bytes."""
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid

    if run.status != "completed" or len(expected) != 1:
        return False
    [name] = expected
    if evidence.get("files") != list(expected.values()):
        return False
    selected = _development_write_versions(run, root).get(name)
    if selected is None:
        return False
    _, latest = selected
    positions = {record.call_id: index for index, record in enumerate(run.tool_calls)}
    return (
        call.call_id in positions
        and positions[latest.call_id] > positions[call.call_id]
        and _accepted_report_valid(run, step, call)
        and observed[0]["sha256"]
        == latest.metadata["verification_contract"]["development"]["expected_sha256"]
    )


def verify_development(run: Any, step: Any, call: Any, output: dict, context: dict) -> dict:
    """Reopen actual Git, source/config and JUnit; a result bundle alone never passes."""
    from app.application.agent_orchestrator.verification_readback import _report

    employee, tool = development_action(step.params)
    try:
        _actor(context, employee)
        frozen = (call.metadata.get("verification_contract") or {}).get("development") or {}
        evidence = (
            output.get("development_evidence")
            or (output.get("data") or {}).get("development_evidence")
            or {}
        )
        root = _root()
        if not frozen or frozen.get("error") or frozen.get("tool") != tool:
            raise ValueError("development acceptance contract is missing")
        identity = _git_identity(root)
        if any(
            frozen.get(key) != value or evidence.get(key) != value
            for key, value in identity.items()
        ):
            raise ValueError("development Git identity changed")
        expected = _development_file_commitments(frozen)
        if tool == "write_file":
            [name] = expected
            expected[name] = {
                "path": name,
                "exists": True,
                "sha256": frozen["expected_sha256"],
                "size_bytes": len(_params(step.params)["content"].encode()),
            }
        observed = [development_file(root, name) for name in expected]
        expected_files = list(expected.values())
        changed = observed != expected_files
        if (
            tool in {"read_file", "write_file"}
            and changed
            and _superseded_development_file(run, step, call, root, expected, observed, evidence)
        ):
            artifact = _development_artifact(run, step, call, output, context, evidence)
            return {
                **artifact,
                "checks": artifact["checks"]
                + [
                    check
                    for check in call.metadata["verification"]["checks"]
                    if check.get("source") == "development_readback"
                ],
            }
        if changed or evidence.get("files") != observed:
            return _report(
                "failed",
                "development_source_changed",
                "development_readback",
                expected=expected_files,
                observed=observed,
            )
        for original in frozen.get("configuration", []):
            if development_file(root, original["path"], missing=True) != original:
                raise ValueError("approved pytest configuration changed")
        diff_digest = hashlib.sha256(development_diff(root, list(expected)).encode()).hexdigest()
        if evidence.get("git_diff_sha256") != diff_digest:
            raise ValueError("development Git diff changed")
        if tool == "run_pytest":
            if (
                not frozen.get("host_interpreter")
                or evidence.get("host_interpreter") != frozen["host_interpreter"]
            ):
                raise ValueError("native pytest lacks its approved host interpreter receipt")
            invocation = {
                "_development_contract": frozen,
                "run_id": run.run_id,
                "call_id": call.call_id,
            }
            development_pytest_configuration(invocation)
            if type(evidence.get("returncode")) is not int or evidence["returncode"] != 0:
                raise ValueError("native pytest did not exit successfully")
            report = evidence.get("report") or {}
            if report.get("path") != development_report_path(invocation):
                raise ValueError("native JUnit does not belong to the original call")
            if development_file(root, report["path"]) != report:
                raise ValueError("native JUnit bytes changed")
            if _junit(root, report["path"], frozen["test_files"]) != evidence.get("junit"):
                raise ValueError("native JUnit collection changed")
        files = _development_artifact(run, step, call, output, context, evidence)
        checked = _report(
            "verified",
            "result_verified",
            "development_readback",
            workspace_root=str(root),
            head=identity["head"],
            files=observed,
            git_diff_sha256=diff_digest,
            junit=evidence.get("junit", {}),
        )
        checked["checks"] = files["checks"] + checked["checks"]
        return checked
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        ParseError,
        DefusedXmlException,
        subprocess.SubprocessError,
    ) as exc:
        return _report(
            "failed", "development_evidence_mismatch", "development_readback", reason=str(exc)
        )


def verify_development_receipts(rows: list[dict[str, Any]]) -> None:
    """Refresh final development facts from their original SQL children, never dispatch."""
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid
    from app.application.agent_orchestrator.run_models import active_plan_steps
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    def development_delivery(call: dict) -> bool:
        action = (call.get("tool_id"), call.get("action"))
        return action == _ENGINEERING or (
            action == _EMPLOYEE and bool(development_action(call.get("params") or {})[1])
        )

    relevant = [
        row
        for row in rows
        if development_delivery(row)
        or any(
            isinstance(call, dict) and development_delivery(call)
            for call in (row.get("receipt") or {}).get("tool_calls") or []
        )
    ]
    if not relevant:
        return
    repository = _original_repository(
        ValueError("development goal verification requires the original SQL ledger")
    )
    store = XiaoxBindingStore(repository)
    fields = (
        "child_run_id",
        "child_task_id",
        "fingerprint",
        "tool_id",
        "action",
        "params",
        "receipt",
    )
    checked = set()
    for row in relevant:
        child_id = row.get("child_run_id")
        child = repository.get(str(child_id)) if child_id else None
        if child is None or child.status != "completed":
            if receipt_verified(row):
                raise ValueError("the original development SQL child is unavailable")
            continue
        # Check source and JUnit drift before model review.
        parent_id = str((child.metadata.get("runtime_context") or {}).get("parent_run_id") or "")
        if not parent_id:
            raise ValueError("development evidence lost its original parent")
        binding = store.get(parent_id)
        parent = binding.run
        metadata = binding.metadata
        store._validate_goal(parent, metadata)
        admitted = (metadata.get("calls") or {}).get(row.get("call_id")) or {}
        if (
            child.user_id != parent.user_id
            or tenant_id_of_run(child) != tenant_id_of_run(parent)
            or mod_id_of_run(child) != mod_id_of_run(parent)
            or (child.metadata.get("task_context") or {}).get("task_id") != row.get("child_task_id")
            or any(admitted.get(key) != row.get(key) for key in fields)
            or (row.get("receipt") or {}).get("child_updated_at") != child.updated_at
        ):
            raise ValueError("development goal evidence changed; refresh the original SQL snapshot")
        if child.run_id in checked:
            continue
        checked.add(child.run_id)
        versions = {}
        if any(
            (call.tool_id, call.action) == _EMPLOYEE and development_action(call.params)[1]
            for call in child.tool_calls
        ):
            versions = _development_write_versions(child, _root())
        active = {step.step_id: step for step in active_plan_steps(child)}
        latest = {call.step_id: call for call in child.tool_calls}
        positions = {call.call_id: index for index, call in enumerate(child.tool_calls)}
        selected = {}
        for call in child.tool_calls:
            step = active.get(call.step_id)
            if step is None or latest[call.step_id].call_id != call.call_id:
                continue
            _, tool = development_action(call.params)
            engineering = (call.tool_id, call.action) == _ENGINEERING
            if not engineering and ((call.tool_id, call.action) != _EMPLOYEE or not tool):
                continue
            if (
                call.status != "completed"
                or step.status != "completed"
                or not _accepted_report_valid(child, step, call)
            ):
                raise ValueError("active development delivery has no valid original report")
            if engineering:
                selected[("engineering", call.call_id)] = (step, call)
                continue
            frozen = (call.metadata.get("verification_contract") or {}).get("development") or {}
            if tool in {"read_file", "write_file"}:
                name = _params(call.params)["path"]
                if (
                    name in versions
                    and positions[versions[name][1].call_id] > positions[call.call_id]
                ):
                    continue  # The original later write owns the current version.
                selected[("file", name)] = (step, call)
            else:
                selected[("pytest", *frozen.get("test_files", []))] = (step, call)
        if not selected:
            raise ValueError("the original active plan has no development delivery")
        for step, call in selected.values():
            context = {
                **(child.metadata.get("runtime_context") or {}),
                "run_id": child.run_id,
                "step_id": step.step_id,
                "node_id": step.node_id,
                "call_id": call.call_id,
                **task_execution_context(child, step),
            }
            if (step.tool_id, step.action) == _ENGINEERING:
                from app.application.agent_orchestrator.verification_readback import (
                    verify_independent_result,
                )

                report = verify_independent_result(
                    run=child, step=step, call=call, output=call.output, context=context
                )
            else:
                report = verify_development(child, step, call, call.output, context)
            if report.get("status") != "verified":
                raise ValueError(
                    "current development delivery failed independent readback: "
                    + str(report.get("code") or "development_evidence_mismatch")
                )
