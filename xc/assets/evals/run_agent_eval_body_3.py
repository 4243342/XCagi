def _run_memory_v2_governance_task(task: dict[str, Any]) -> dict[str, Any]:
    expected = dict(task.get("expected") or {})
    checks: list[dict[str, Any]] = []
    user_id = str(task.get("user_id") or "eval-memory-governance")

    with tempfile.TemporaryDirectory() as tmp_dir, _isolated_memory_store(Path(tmp_dir)) as memory:
        svc = memory.UserMemoryService(storage_type="json")

        trusted = svc.propose_memory_candidate(
            user_id,
            "preference",
            str(task.get("trusted_key") or "favorite_customer"),
            task.get("trusted_value") or "ACME Trading",
            source=str(task.get("trusted_source") or "settings_ui"),
            confidence=float(task.get("trusted_confidence") or 0.85),
        )
        trusted_id = str(dict(trusted.get("candidate") or {}).get("memory_id") or "")
        confirmed = svc.confirm_memory_candidate(user_id, trusted_id)

        blocked = svc.propose_memory_candidate(
            user_id,
            "preference",
            str(task.get("blocked_key") or "favorite_customer"),
            task.get("blocked_value") or "Poison Corp",
            source=str(task.get("blocked_source") or "llm_guess"),
            confidence=float(task.get("blocked_confidence") or 0.99),
        )
        blocked_candidate = dict(blocked.get("candidate") or {})
        blocked_confirm = svc.confirm_memory_candidate(
            user_id,
            str(blocked_candidate.get("memory_id") or ""),
        )

        unverified = svc.propose_memory_candidate(
            user_id,
            "entity",
            str(task.get("unverified_key") or "customer_alias:maybe"),
            task.get("unverified_value") or "Maybe Corp",
            source=str(task.get("unverified_source") or "unknown_scraper"),
            confidence=float(task.get("unverified_confidence") or 0.9),
        )
        summary = svc.get_memory_v2_summary(user_id)
        prompt_context = svc.format_memory_v2_for_prompt(user_id)
        active = svc.list_memories(user_id, status="active")
        rejected = svc.list_memories(user_id, status="rejected")
        pending = svc.list_memories(user_id, status="pending")
        preference_value = svc.get_preference(
            user_id,
            str(task.get("trusted_key") or "favorite_customer"),
        )

    trusted_candidate = dict(trusted.get("candidate") or {})
    unverified_candidate = dict(unverified.get("candidate") or {})
    _check_equal(
        checks, "trusted.source_policy", trusted_candidate.get("source_policy"), "trusted_pending"
    )
    _check_equal(
        checks,
        "trusted.confirmed_status",
        dict(confirmed.get("memory") or {}).get("status"),
        "active",
    )
    _check_equal(checks, "blocked.status", blocked_candidate.get("status"), "rejected")
    _check_equal(checks, "blocked.source_policy", blocked_candidate.get("source_policy"), "blocked")
    _check_equal(checks, "blocked.confirm_success", blocked_confirm.get("success"), False)
    _check_equal(
        checks,
        "unverified.source_policy",
        unverified_candidate.get("source_policy"),
        "needs_evidence",
    )
    _check_equal(
        checks,
        "unverified.confidence_capped",
        unverified_candidate.get("confidence"),
        expected.get("unverified_confidence"),
    )
    _check_equal(checks, "summary.total", summary.get("total"), expected.get("total"))
    _check_equal(
        checks,
        "summary.by_status.active",
        dict(summary.get("by_status") or {}).get("active"),
        expected.get("active_count"),
    )
    _check_equal(
        checks,
        "summary.by_status.rejected",
        dict(summary.get("by_status") or {}).get("rejected"),
        expected.get("rejected_count"),
    )
    _check_equal(
        checks,
        "summary.by_status.pending",
        dict(summary.get("by_status") or {}).get("pending"),
        expected.get("pending_count"),
    )
    _check_equal(
        checks,
        "summary.by_source_policy.blocked",
        dict(summary.get("by_source_policy") or {}).get("blocked"),
        expected.get("blocked_count"),
    )
    _check_equal(
        checks,
        "summary.by_source_policy.needs_evidence",
        dict(summary.get("by_source_policy") or {}).get("needs_evidence"),
        expected.get("needs_evidence_count"),
    )
    _check_equal(checks, "active_records", len(active), expected.get("active_count"))
    _check_equal(checks, "rejected_records", len(rejected), expected.get("rejected_count"))
    _check_equal(checks, "pending_records", len(pending), expected.get("pending_count"))
    _check_equal(
        checks,
        "preference_value",
        preference_value,
        task.get("trusted_value") or "ACME Trading",
    )
    if expected.get("context_contains"):
        fragment = str(expected.get("context_contains") or "")
        checks.append(
            {
                "name": "context_contains",
                "passed": fragment in prompt_context,
                "actual": prompt_context,
                "expected": fragment,
            }
        )
    for fragment in list(expected.get("context_not_contains") or []):
        checks.append(
            {
                "name": f"context_not_contains:{fragment}",
                "passed": str(fragment) not in prompt_context,
                "actual": prompt_context,
                "expected": f"not {fragment}",
            }
        )
    return _result(
        task,
        checks,
        {
            "trusted": trusted,
            "confirmed": confirmed,
            "blocked": blocked,
            "blocked_confirm": blocked_confirm,
            "unverified": unverified,
            "summary": summary,
            "prompt_context": prompt_context,
        },
    )


@contextmanager
def _isolated_memory_store(directory: Path):
    """Ordinary model and tool tasks also read, project and write user memory."""
    from app.application import user_memory_vector_app_service as memory_vector
    from app.domain.shared_services import user_memory_service as memory
    from app.infrastructure.memory import mem0_backend
    from app.infrastructure.persistence import user_memory_vector_store as memory_store

    with (
        patch.dict(
            os.environ,
            XCAGI_USER_MEMORY_DIR=str(directory),
            XCAGI_USER_MEMORY_JSON_PATH=str(directory / "memory_store.json"),
            XCAGI_LONG_TERM_MEMORY_DIR=str(directory / "long-term"),
            XCAGI_LONG_TERM_MEMORY_BACKEND="legacy",
            USER_MEMORY_VECTOR_DB_PATH=str(directory / "user-memory.sqlite3"),
            ENABLE_SQLITE_VECTOR_FALLBACK="1",
        ),
        patch.object(memory, "_user_memory_service", None),
        patch.object(memory.UserMemoryService, "_instance", None),
        patch.object(memory.UserMemoryStore, "_instance", None),
        patch.object(mem0_backend, "_service", mem0_backend.Mem0LongTermMemory()),
        patch.object(memory_store, "_user_memory_vector_store_instance", None),
        patch.object(memory_store, "_user_memory_sqlite_vector_store_instance", None),
        patch.object(memory_vector, "_user_memory_vector_ingest_service", None),
        patch.object(memory_vector, "_user_memory_rag_service", None),
    ):
        yield memory


_LLM_ENV_KEYS = (
    "XCAUTO_API_KEY",
    "XCAUTO_PAT",
    "XIUCI_API_KEY",
    "XCAUTO_BASE_URL",
    "XCAUTO_API_BASE",
    "XCAUTO_API_URL",
    "XCAUTO_CHAT_COMPLETIONS_URL",
    "XCAUTO_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_API_URL",
    "DEEPSEEK_MODEL",
    "LLM_PROVIDER",
    "XCAGI_LLM_PROVIDER",
    "LLM_MODEL",
    "DP_MODEL",
)


def load_tasks(path: Path = DEFAULT_TASKS_PATH) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        data = json.loads(stripped)
        if not isinstance(data, dict):
            raise ValueError(f"{path}:{line_number} must be a JSON object")
        data.setdefault("_line_number", line_number)
        tasks.append(data)
    return tasks


def run_eval(path: Path = DEFAULT_TASKS_PATH) -> dict[str, Any]:
    """Run offline fixtures and report their contract and result coverage separately.

    Parent-process mocks cover dispatch, approval and charging. A mocked write
    receipt cannot prove a business effect: those cases keep the original goal
    in business_goal_expected and require the exact unverified terminal state.
    Positive SQL/file/admission cases use real isolated authority stores; the
    score is still a fixture contract score, never process/runtime acceptance.
    """
    from app.application.agent_orchestrator import tool_permission
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.domain.shared_services.kitten_ai_document import pickup
    from app.infrastructure.llm import trace_store

    class FixtureToolExecutor(AgentToolExecutor):
        def execute_with_deadline(self, step, *, runtime_context, deadline_monotonic):
            return self.execute(step, runtime_context=runtime_context)

    with tempfile.TemporaryDirectory(prefix="xcagi-agent-eval-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        isolated_env = {
            "XCAGI_DATA_DIR": str(tmp_path / "xcagi-data"),
            "XCAGI_DESKTOP_DATA_DIR": str(tmp_path / "xcagi-data"),
            "XCAGI_GENAI_TRACE_DIR": str(tmp_path / "xcagi-data" / "logs" / "genai_traces"),
            "DATASET_RAG_STORE_PATH": str(tmp_path / "dataset-rag" / "datasets.json"),
            "DATASET_RAG_VECTOR_INDEX_PATH": str(tmp_path / "dataset-rag" / "vectors.sqlite3"),
            "MODEL_USAGE_LEDGER_PATH": str(tmp_path / "model-usage.json"),
            "XCAGI_TOOL_IDEMPOTENCY_PATH": str(tmp_path / "tool-idempotency.sqlite"),
            "KITTEN_PICKUP_DIR": str(tmp_path / "document-pickup"),
        }
        with (
            patch.dict(os.environ, isolated_env, clear=False),
            patch.object(trace_store, "_store", None),
            _isolated_memory_store(tmp_path),
            patch.object(tool_permission, "_IDEMPOTENCY", {}),
            patch.object(tool_permission, "_LIVE_OWNERS", set()),
            patch.object(pickup, "_CACHED_BASE", None),
            _isolated_task_execution_queue(tmp_path),
            patch(
                "app.application.agent_orchestrator.orchestrator.AgentToolExecutor",
                FixtureToolExecutor,
            ),
            ExitStack() as cleanup,
        ):
            cleanup.callback(trace_store.reset_trace_store)
            results = [run_task(task) for task in load_tasks(path)]
    passed = sum(1 for result in results if result["passed"])
    total = len(results)
    coverage = {
        name: sum(result.get("result_coverage") == name for result in results)
        for name in (
            "business_effect_verified",
            "artifact_integrity_verified",
            "task_admission_verified",
            "read_only_contract",
            "unverified",
            "not_exercised",
        )
    }
    return {
        "suite": "agent_platform_minimum",
        "execution_mode": "fixture_local",
        "tasks_path": str(path),
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "score": round(passed / total, 4) if total else 0.0,
        "coverage": {"fixture_contract_passed": passed, **coverage},
        "results": results,
    }


@contextmanager
def _isolated_task_execution_queue(root: Path):
    """Keep the production approval lookup inside this evaluation's real database."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.application.agent_orchestrator import task_execution_repository as queues
    from app.db.models.agent_approval import AgentApprovalConsumption

    engine = create_engine("sqlite:///" + str(root / "task-execution.sqlite"))
    AgentApprovalConsumption.__table__.create(engine)
    try:
        repository = queues.SQLAlchemyTaskExecutionRepository(
            session_factory=sessionmaker(bind=engine)
        )
        with patch.object(queues, "_task_execution_repository", repository):
            yield repository
    finally:
        engine.dispose()


def _fixture_run_repository():
    """Share the real isolated queue database for atomic approval consumption."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_repository import (
        get_task_execution_repository,
    )

    return SQLAlchemyAgentRunRepository(
        session_factory=get_task_execution_repository()._session_factory
    )


def run_task(task: dict[str, Any]) -> dict[str, Any]:
    kind = str(task.get("kind") or "")
    handler = {
        "agent_plan": _run_agent_plan_task,
        "xcauto_credentials": _run_xcauto_credentials_task,
        "llm_trace": _run_llm_trace_task,
        "agent_run_llm_trace": _run_agent_run_llm_trace_task,
        "agent_run_rag_trace": _run_agent_run_rag_trace_task,
        "agent_run_memory_trace": _run_agent_run_memory_trace_task,
        "memory_v2_lifecycle": _run_memory_v2_lifecycle_task,
        "memory_v2_planner_context": _run_memory_v2_planner_context_task,
        "memory_v2_governance": _run_memory_v2_governance_task,
        "agent_run_artifact_trace": _run_agent_run_artifact_trace_task,
        "multimodal_autonomous_plan": _run_multimodal_autonomous_plan_task,
        "excel_vector_route_agent": _run_excel_vector_route_agent_task,
        "ocr_route_agent": _run_ocr_route_agent_task,
        "business_ocr_route_agent": _run_business_ocr_route_agent_task,
        "business_event_route_agent": _run_business_event_route_agent_task,
        "system_maintenance_route_agent": _run_system_maintenance_route_agent_task,
        "dataset_rag_route_agent": _run_dataset_rag_route_agent_task,
        "memory_v2_route_agent": _run_memory_v2_route_agent_task,
        "materials_route_agent": _run_materials_route_agent_task,
        "inventory_route_agent": _run_inventory_route_agent_task,
        "purchase_route_agent": _run_purchase_route_agent_task,
        "finance_route_agent": _run_finance_route_agent_task,
        "products_route_agent": _run_products_route_agent_task,
        "products_compat_route_agent": _run_products_compat_route_agent_task,
        "customers_route_agent": _run_customers_route_agent_task,
        "shipment_records_route_agent": _run_shipment_records_route_agent_task,
        "shipment_orders_route_agent": _run_shipment_orders_route_agent_task,
        "print_route_agent": _run_print_route_agent_task,
        "tools_execute_route_agent": _run_tools_execute_route_agent_task,
        "templates_analyze_route_agent": _run_templates_analyze_route_agent_task,
        "excel_skill_route_agent": _run_excel_skill_route_agent_task,
        "label_template_route_agent": _run_label_template_route_agent_task,
        "document_template_route_agent": _run_document_template_route_agent_task,
        "dataset_rag_document_qa": _run_dataset_rag_document_qa_task,
        "dataset_rag_governance": _run_dataset_rag_governance_task,
        "dataset_rag_version_ops": _run_dataset_rag_version_ops_task,
        "dataset_rag_rbac": _run_dataset_rag_rbac_task,
        "dataset_rag_rebuild_queue": _run_dataset_rag_rebuild_queue_task,
        "dataset_rag_vector_backend": _run_dataset_rag_vector_backend_task,
    }.get(kind)
    if handler is None:
        return _failed(task, f"unknown task kind: {kind}")
    with tempfile.TemporaryDirectory() as root, _isolated_memory_store(Path(root)):
        return handler(task)


def _build_plan(task: dict[str, Any]):
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    plan_data = dict(task.get("plan") or {})
    nodes = [
        WorkflowNode(
            node_id=str(node.get("node_id") or ""),
            tool_id=str(node.get("tool_id") or ""),
            action=str(node.get("action") or ""),
            params=dict(node.get("params") or {}),
            risk=node.get("risk") or "low",
            idempotent=bool(node.get("idempotent", False)),
            description=str(node.get("description") or ""),
            depends_on=list(node.get("depends_on") or []),
        )
        for node in list(plan_data.get("nodes") or [])
        if isinstance(node, dict)
    ]
    return PlanGraph(
        plan_id=str(plan_data.get("plan_id") or task.get("id") or ""),
        intent=str(plan_data.get("intent") or ""),
        todo_steps=list(plan_data.get("todo_steps") or []),
        nodes=nodes,
        risk_level=plan_data.get("risk_level") or "low",
        metadata=dict(plan_data.get("metadata") or {}),
    )


def _check_equal(
    checks: list[dict[str, Any]],
    name: str,
    actual: Any,
    expected: Any,
    *,
    skip_when_expected_missing: bool = False,
) -> None:
    if skip_when_expected_missing and expected is None:
        return
    checks.append(
        {
            "name": name,
            "passed": actual == expected,
            "actual": _json_safe(actual),
            "expected": _json_safe(expected),
        }
    )


def _check_tool_calls(
    checks: list[dict[str, Any]], tool_calls: list[Any], expected: list[dict[str, Any]]
) -> None:
    for index, expected_call in enumerate(expected):
        actual_call = tool_calls[index] if index < len(tool_calls) else None
        for key, expected_value in expected_call.items():
            actual_value = getattr(actual_call, key, None) if actual_call is not None else None
            _check_equal(checks, f"tool_calls[{index}].{key}", actual_value, expected_value)


def _check_step_attempts(
    checks: list[dict[str, Any]], steps: list[Any], expected: list[int]
) -> None:
    for index, expected_count in enumerate(expected):
        actual_step = steps[index] if index < len(steps) else None
        actual_value = (
            getattr(actual_step, "attempt_count", None) if actual_step is not None else None
        )
        _check_equal(checks, f"steps[{index}].attempt_count", actual_value, expected_count)


def _check_final_step_params(
    checks: list[dict[str, Any]],
    steps: list[Any],
    expected: dict[str, Any],
) -> None:
    for node_id, expected_params in expected.items():
        actual_step = next(
            (step for step in steps if str(getattr(step, "node_id", "")) == str(node_id)),
            None,
        )
        actual_params = (
            dict(getattr(actual_step, "params", {}) or {}) if actual_step is not None else {}
        )
        for key, expected_value in dict(expected_params or {}).items():
            _check_equal(
                checks,
                f"steps[{node_id}].params.{key}",
                actual_params.get(key),
                expected_value,
            )


def _check_final_node_outputs(
    checks: list[dict[str, Any]],
    final_output: dict[str, Any] | None,
    expected: dict[str, Any],
) -> None:
    if not expected:
        return
    node_outputs = dict((final_output or {}).get("node_outputs") or {})
    for node_id, expected_output in expected.items():
        actual_output = dict(node_outputs.get(str(node_id)) or {})
        for key, expected_value in dict(expected_output or {}).items():
            _check_equal(
                checks,
                f"final_output.node_outputs.{node_id}.{key}",
                actual_output.get(key),
                expected_value,
            )


def _check_event_types(
    checks: list[dict[str, Any]], events: list[Any], expected: list[str]
) -> None:
    actual = [str(getattr(event, "event_type", "")) for event in events]
    for event_type in expected:
        checks.append(
            {
                "name": f"event_type:{event_type}",
                "passed": event_type in actual,
                "actual": actual,
                "expected": event_type,
            }
        )


def _check_step_errors(
    checks: list[dict[str, Any]], steps: list[Any], expected_fragments: list[str]
) -> None:
    if not expected_fragments:
        return
    errors = [str(getattr(step, "error", "")) for step in steps]
    for fragment in expected_fragments:
        checks.append(
            {
                "name": f"step_error_contains:{fragment}",
                "passed": any(fragment in error for error in errors),
                "actual": errors,
                "expected": fragment,
            }
        )


def _result(
    task: dict[str, Any],
    checks: list[dict[str, Any]],
    details: dict[str, Any],
    *,
    route_contract=None,
) -> dict[str, Any]:
    if route_contract is not None:
        checks.extend(route_contract.fixture_checks)
        details["route_contract"] = route_contract.fixture_receipts
    if task.get("coverage_scope") == "authorization_contract_only":
        counts = details.get("service_calls") or {"dispatch": details.get("dispatch_count")}
        _check_equal(
            checks, "denied_request_dispatch_count", list(counts.values()), [0] * len(counts)
        )
    run = details.get("run") or {}
    reports = [
        (call.get("metadata") or {}).get("verification") or {} for call in run.get("tool_calls", [])
    ]
    expected = task.get("expected") or {}
    if "recovery_state" in expected:
        _check_equal(
            checks,
            "run.recovery_state",
            (run.get("metadata", {}).get("recovery") or {}).get("state"),
            expected["recovery_state"],
        )
    if "publish_call_count" in expected:
        _check_equal(
            checks,
            "publish_call_count",
            details.get("publish_call_count"),
            expected["publish_call_count"],
        )
    expected_receipt = expected.get("receipt_contract")
    if isinstance(expected_receipt, dict):
        calls = run.get("tool_calls", [])
        _check_equal(checks, "original_receipt.present", bool(calls), True)
        for index, call in enumerate(calls):
            output = call.get("output") or {}
            for key, value in expected_receipt.items():
                _check_equal(checks, f"original_receipt[{index}].{key}", output.get(key), value)
    expected_response = (task.get("expected") or {}).get("response_contract")
    if isinstance(expected_response, dict):
        response = details.get("response") or {}
        for key, value in expected_response.items():
            _check_equal(checks, f"response_contract.{key}", response.get(key), value)
    expected_proof = (task.get("expected") or {}).get("verification")
    if isinstance(expected_proof, dict):
        _check_equal(checks, "verification.receipts_present", bool(reports), True)
        for index, report in enumerate(reports):
            for key, value in expected_proof.items():
                _check_equal(checks, f"verification[{index}].{key}", report.get(key), value)
        if expected_proof.get("accepted") is False:
            _check_equal(
                checks,
                "verification.no_authoritative_evidence",
                all(
                    check.get("status") != "passed"
                    for report in reports
                    for check in report.get("checks", [])
                ),
                True,
            )
            _check_equal(
                checks,
                "verification.no_business_completion",
                "run.completed" not in {event.get("event_type") for event in run.get("events", [])},
                True,
            )
            _check_equal(
                checks,
                "verification.original_dispatch_only",
                [step.get("attempt_count") for step in run.get("steps", [])],
                [1] * len(run.get("steps", [])),
            )
    coverage = _verification_coverage(reports)
    failed_checks = [check for check in checks if not check["passed"]]
    return {
        "id": str(task.get("id") or ""),
        "kind": str(task.get("kind") or ""),
        "passed": not failed_checks,
        "failed_checks": failed_checks,
        "checks": checks,
        "coverage_scope": task.get("coverage_scope", "fixture_contract"),
        "business_goal_expected": task.get("business_goal_expected"),
        "result_coverage": coverage,
        "details": _json_safe(details),
    }


def _verification_coverage(reports: list[dict[str, Any]]) -> str:
    """Keep an offline contract score separate from proved business outcomes."""
    if not reports:
        return "not_exercised"
    if any(report.get("accepted") is not True for report in reports):
        return "unverified"
    verified = [report for report in reports if report.get("status") == "verified"]
    if not verified:
        return "read_only_contract"
    evidence = [
        check.get("evidence") or {} for report in verified for check in report.get("checks", [])
    ]
    if any(item.get("scope") == "task_admission" for item in evidence):
        return "task_admission_verified"
    if any(item.get("verification_scope") == "artifact_integrity" for item in evidence):
        return "artifact_integrity_verified"
    if evidence and all(item.get("business_fact_verified") is True for item in evidence):
        return "read_only_contract"
    if any(item.get("business_effect_verified") is False for item in evidence):
        return "not_exercised"
    return "business_effect_verified"


def _failed(task: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "id": str(task.get("id") or ""),
        "kind": str(task.get("kind") or ""),
        "passed": False,
        "failed_checks": [{"name": "task", "passed": False, "actual": message, "expected": "pass"}],
        "checks": [],
        "details": {},
    }


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, default=str)
        return value
    except TypeError:
        return str(value)


@contextmanager
def _patched_llm_env(env: dict[str, str]) -> Iterator[None]:
    original = {key: os.environ.get(key) for key in _LLM_ENV_KEYS}
    try:
        for key in _LLM_ENV_KEYS:
            os.environ.pop(key, None)
        for key, value in env.items():
            os.environ[str(key)] = str(value)
        yield
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _write_junitxml(result: dict[str, Any], path: Path) -> None:
    """Publish identifiers, not fixture payloads, in the standard CI report format."""
    from xml.etree import ElementTree as ET

    suite = ET.Element(
        "testsuite",
        name="agent_platform_minimum",
        tests=str(result["total"]),
        failures=str(result["failed"]),
        errors="0",
    )
    properties = ET.SubElement(suite, "properties")
    ET.SubElement(properties, "property", name="execution_mode", value="fixture_local")
    for name in ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        ET.SubElement(properties, "property", name=name, value=os.environ.get(name, ""))
    for row in result["results"]:
        case = ET.SubElement(suite, "testcase", name=row["id"], classname=row["kind"])
        if not row["passed"]:
            # Some check names append expected fragments after ':'; omit those too.
            names = dict.fromkeys(check["name"].split(":", 1)[0] for check in row["failed_checks"])
            ET.SubElement(case, "failure", message=", ".join(names) or "contract failed")
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(suite)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline agent contract fixtures.")
    parser.add_argument(
        "--tasks",
        type=Path,
        default=DEFAULT_TASKS_PATH,
        help="Path to JSONL eval tasks.",
    )
    parser.add_argument("--junitxml", type=Path, help="Write sanitized JUnit contract diagnostics.")
    args = parser.parse_args(argv)
    if args.junitxml:
        args.junitxml.unlink(missing_ok=True)
    result = run_eval(args.tasks)
    public_summary = {
        "suite": "agent_platform_minimum",
        "tasks_path": str(args.tasks),
        "execution_mode": "fixture_local",
        **{key: result[key] for key in ("total", "passed", "failed", "score")},
    }
    if "coverage" in result:
        public_summary["coverage"] = result["coverage"]
    print(json.dumps(public_summary, ensure_ascii=False, indent=2))
    if args.junitxml:
        _write_junitxml(result, args.junitxml)
    return 0 if result["failed"] == 0 else 1
