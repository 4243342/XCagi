"""考勤 SDK loader（app.mod_sdk.attendance）单一正本与降级行为门禁。

引擎编辑正本：``xc/mods/system/attendance-industry/backend/attendance_engine/``。
本文件守护三件事：
1. SDK 导出面（convert/paths/parser）全部解析到 mod 正本；
2. ``ensure_attendance_engine_on_path`` 幂等；
3. mod 缺失时降级为显式 RuntimeError（不静默、不误指 taiyangniao-pro）。
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

REPO_ROOT = Path(__file__).resolve().parents[2]
ENGINE_BACKEND = (REPO_ROOT / "mods" / "system" / "attendance-industry" / "backend").resolve()


def test_engine_exports_resolve_to_mod_copy():
    sdk = importlib.import_module("app.mod_sdk.attendance")
    assert callable(sdk.convert_attendance_file)
    assert callable(sdk.attendance_workspace_root)
    assert callable(sdk.parse_attendance_workbook)

    import attendance_engine.convert as engine_convert

    assert Path(engine_convert.__file__).resolve().is_relative_to(ENGINE_BACKEND)


def test_ensure_attendance_engine_on_path_idempotent():
    from app.mod_sdk.attendance import ensure_attendance_engine_on_path

    backend = ensure_attendance_engine_on_path()
    assert Path(backend).is_dir()
    first_index = sys.path.index(backend)

    assert ensure_attendance_engine_on_path() == backend
    assert sys.path.count(backend) == 1
    assert sys.path.index(backend) == first_index


@pytest.mark.parametrize("relative", ["attendance-industry", "system/attendance-industry"])
def test_engine_loader_resolves_installed_and_layered_roots(tmp_path, monkeypatch, relative):
    from app.infrastructure.mods import mod_manager
    from app.mod_sdk.attendance import ensure_attendance_engine_on_path

    source = tmp_path / relative
    backend = source / "backend"
    backend.mkdir(parents=True)
    (source / "manifest.json").write_text('{"id":"attendance-industry"}')
    monkeypatch.setattr(mod_manager, "_mod_manager", mod_manager.ModManager(str(tmp_path)))
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert ensure_attendance_engine_on_path() == str(backend)
    assert ensure_attendance_engine_on_path() == str(backend)
    assert sys.path.count(str(backend)) == 1


def test_missing_mod_falls_back_to_runtime_error(monkeypatch):
    from app.infrastructure.mods import mod_manager

    monkeypatch.setattr(mod_manager, "_default_mods_root", lambda: "")
    monkeypatch.setattr(mod_manager, "_all_mods_roots", lambda _primary: [])
    # sys.modules 与父包属性必须同步还原：`import a.b.c as x` 绑定的是父包属性，
    # 而 from-import 解析的是 sys.modules——只清一边会让两个口径拿到不同对象。
    monkeypatch.delitem(sys.modules, "app.mod_sdk.attendance", raising=False)
    import app.mod_sdk as mod_sdk_pkg

    monkeypatch.delattr(mod_sdk_pkg, "attendance", raising=False)

    sdk = importlib.import_module("app.mod_sdk.attendance")
    with pytest.raises(RuntimeError, match="attendance-industry mod 未安装"):
        sdk.convert_attendance_file()
    with pytest.raises(RuntimeError, match="attendance-industry mod 未安装"):
        sdk.parse_attendance_workbook()


def test_optional_attendance_model_uses_account_admission_and_original_receipt(
    tmp_path, monkeypatch, trusted_actor
):
    from openpyxl import Workbook

    from app.db.models.user import Session as UserSession
    from app.domain.shared_services.conversation.modstore_adapter import ModstorePlatformAdapter
    from app.http.request_context import reset_current_http_request, set_current_http_request
    from app.infrastructure.billing.model_usage import list_model_usage_entries
    from app.infrastructure.llm import model_admission
    from app.mod_sdk.attendance_headers import llm_enabled_by_env, resolve_raw_records_header

    owner = trusted_actor(user_id=71, tenant_id=23)
    with owner.factory.begin() as db:
        db.get(UserSession, owner.session_row_id).market_access_token = "attendance-test-account"
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODSTORE_AUTH_TOKEN", "wrong-host-account")
    monkeypatch.setenv("FHD_ATTENDANCE_LLM", "off")
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["姓名", "日期", "签到时点"])
    sheet.append(["employee", "2026-12-06", "09:00"])
    calls = []
    limits = []
    allow = True

    def quota(identity, operation, **kwargs):
        limits.append((identity, operation))
        return {"allowed": allow, "retry_after": 1}

    async def completion(adapter, *, messages, **options):
        calls.append(adapter.auth_token)
        assert options["temperature"] == 0 and options["response_format"] == {"type": "json_object"}
        assert "2: 签到时点" in messages[-1]["content"]
        assert "09:00" not in str(messages)
        return {
            "choices": [{"message": {"content": '{"punch_time": 2}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            "xcagi": {
                "provider": "owned",
                "model": "chosen",
                "billed": True,
                "request_id": "attendance-71-1",
                "charge_amount_cny": 0.03,
            },
        }

    monkeypatch.setattr(model_admission, "check_rate_limit", quota)
    monkeypatch.setattr(ModstorePlatformAdapter, "chat_completion", completion)
    token = set_current_http_request(owner.request)
    try:
        with pytest.raises(ValueError, match="punch_time"):
            resolve_raw_records_header(sheet, use_llm=llm_enabled_by_env())
        assert not calls and not limits and not list_model_usage_entries()
        monkeypatch.setenv("FHD_ATTENDANCE_LLM", "on")
        with model_admission.model_rate_limit_scope(
            {**owner.context, "run_id": "untrusted-http-extension"}
        ):
            result = resolve_raw_records_header(sheet, use_llm=llm_enabled_by_env())
        assert result.source == "llm" and result.col("punch_time") == 2
        assert calls == ["attendance-test-account"]
        assert ("tenant:23:actor:71", "llm:model_calls:actor") in limits
        assert ("tenant:23", "llm:model_calls:tenant") in limits
        (entry,) = list_model_usage_entries()
        assert entry["run_id"] == ""
        assert (entry["user_id"], entry["usage_key"], entry["total_tokens"]) == (
            "71",
            "attendance-71-1",
            150,
        )
        assert entry["wallet_backend"] == "audit" and entry["metadata"]["charge_amount_cny"] == 0.03

        allow = False
        with pytest.raises(ValueError, match="punch_time"):
            resolve_raw_records_header(sheet, use_llm=True)
        assert calls == ["attendance-test-account"]
        assert list_model_usage_entries() == [entry]
    finally:
        reset_current_http_request(token)
        workbook.close()


def test_attendance_model_rejects_unowned_or_offline_calls(trusted_actor, monkeypatch):
    from contextlib import nullcontext

    from starlette.exceptions import HTTPException
    from starlette.requests import Request

    from app.http.request_context import reset_current_http_request, set_current_http_request
    from app.infrastructure.llm.client import llm_client_factory_scope, request_llm_mode
    from app.infrastructure.llm.model_admission import model_rate_limit_scope
    from app.mod_sdk.host_services import complete_mod_json

    owner = trusted_actor(user_id=72, tenant_id=23)
    monkeypatch.setenv("MODSTORE_AUTH_TOKEN", "wrong-host-account")
    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format",
        lambda *args, **kwargs: pytest.fail("rejected before provider dispatch"),
    )
    messages = [{"role": "user", "content": "headers"}]
    for request, scope in (
        (None, nullcontext()),
        (None, model_rate_limit_scope(owner.context)),
        (None, llm_client_factory_scope(lambda: pytest.fail("unowned credential"))),
        (owner.request, nullcontext()),  # active session without a market token
        (owner.request, model_rate_limit_scope({"local_user_id": 999})),
        (owner.request, request_llm_mode("offline")),
    ):
        token = set_current_http_request(request)
        try:
            with scope:
                assert complete_mod_json(messages) is None
        finally:
            reset_current_http_request(token)
    anonymous = Request({"type": "http", "headers": []})
    token = set_current_http_request(anonymous)
    try:
        with pytest.raises(HTTPException) as denied:
            complete_mod_json(messages)
        assert denied.value.status_code == 401
    finally:
        reset_current_http_request(token)


def test_optional_worker_with_revoked_model_scope_keeps_header_fallback(monkeypatch):
    from app.infrastructure.llm.client import llm_client_factory_scope, restore_worker_llm_client
    from app.infrastructure.llm.model_admission import model_rate_limit_scope
    from app.mod_sdk.host_services import complete_mod_json

    monkeypatch.setenv("MODSTORE_AUTH_TOKEN", "wrong-host-account")
    with (
        model_rate_limit_scope({"local_user_id": 71, "tenant_id": 23}),
        llm_client_factory_scope(lambda: restore_worker_llm_client({"kind": "unavailable"})),
    ):
        assert complete_mod_json([{"role": "user", "content": "headers"}]) is None


def test_dispatched_tool_receipt_uses_server_run_and_original_worker_client(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep, ToolCall
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository
    from app.application.agent_orchestrator.step_execution import StepExecution
    from app.infrastructure.billing.model_usage import list_model_usage_entries
    from app.infrastructure.llm.client import capture_worker_llm_scope, llm_client_scope
    from app.infrastructure.llm.model_admission import current_model_run_id, model_rate_limit_scope
    from app.mod_sdk.host_services import complete_mod_json

    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    calls = []

    def create(**options):
        calls.append(options)
        return {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"total_tokens": 19},
            "xcagi": {
                "billed": True,
                "provider": "owned",
                "model": options["model"],
                "request_id": "worker-observation",
            },
        }

    client = SimpleNamespace(
        api_key="worker-test-key",
        base_url="http://test.invalid",
        chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
    )
    step = AgentStep(node_id="read", tool_id="synthetic", action="read", idempotent=True)
    run = AgentRun(user_id="71", message="read attendance headers", steps=[step])
    call = ToolCall(
        step_id=step.step_id, node_id=step.node_id, tool_id=step.tool_id, action=step.action
    )
    transported = []

    def dispatch(_executor, _step, *, runtime_context, timeout_seconds):
        with model_rate_limit_scope(runtime_context):
            transported.append(capture_worker_llm_scope(runtime_context)["billing_run_id"])
            complete_mod_json([{"role": "user", "content": "headers"}])
        return {"success": True}

    monkeypatch.setattr(
        "app.application.agent_orchestrator.tool_executor.execute_with_tool_deadline", dispatch
    )
    execution = StepExecution(
        InMemoryAgentRunRepository(),
        object(),
        SimpleNamespace(record_tool_usage_entry=lambda *_: True),
        SimpleNamespace(validate=lambda *_: SimpleNamespace(ok=True)),
        attach_artifacts=lambda *_: None,
        observe=lambda *_: {},
    )
    with llm_client_scope(client, "original-model"):
        execution._execute_call(
            run,
            step,
            call,
            {},
            {"local_user_id": 71, "run_id": "caller-supplied"},
            {},
            SimpleNamespace(timeout_seconds=1, is_read_only_call=lambda _: True),
        )
    assert current_model_run_id() == "" and transported == [run.run_id]
    (options,) = calls
    assert options["model"] == "original-model"
    assert "run_id" not in options and "user_id" not in options
    (entry,) = list_model_usage_entries()
    assert (entry["run_id"], entry["user_id"], entry["model"], entry["total_tokens"]) == (
        run.run_id,
        "71",
        "owned/original-model",
        19,
    )


@pytest.mark.parametrize(
    "first", ["attendance_engine.parser", "sunbird_attendance.parser", "app.mod_sdk"]
)
def test_cold_import_order_reads_same_workbook(first):
    import os
    import subprocess
    import textwrap

    script = textwrap.dedent("""
        from dataclasses import asdict
        from importlib import import_module
        from pathlib import Path
        import sys

        root = Path(sys.argv[1])
        public = root / "mods/system/attendance-industry/backend"
        customer = root / "mods/custom/sunbird-attendance-custom/backend"
        sys.path[:0] = [str(root), str(public), str(customer)]
        import_module(sys.argv[2])

        import app.mod_sdk as sdk
        public_parser = import_module("attendance_engine.parser")
        custom_parser = import_module("sunbird_attendance.parser")
        assert "attendance" in dir(sdk) and "attendance" in sdk.__all__
        assert sdk.attendance is import_module("app.mod_sdk.attendance")
        assert sdk.attendance.parse_attendance_workbook is public_parser.parse_attendance_workbook
        assert Path(public_parser.__file__).resolve().is_relative_to(public)
        assert Path(custom_parser.__file__).resolve().is_relative_to(customer)
        assert custom_parser.parse_attendance_workbook is public_parser.parse_attendance_workbook
        assert custom_parser.AttendanceDayRecord is public_parser.AttendanceDayRecord
        path = root / "tests/fixtures/synthetic_attendance/synthetic-dingtalk-source.xlsx"
        source = public_parser.parse_attendance_workbook(path, use_llm=False)
        observed = custom_parser.parse_attendance_workbook(path, use_llm=False)
        assert len(source.records) == 2480
        assert len({record.employee_name for record in source.records}) == 80
        assert asdict(observed) == asdict(source)
    """)
    env = {**os.environ, "XCAGI_MODS_ROOT": str(REPO_ROOT / "mods"), "FHD_ATTENDANCE_LLM": "off"}
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(REPO_ROOT), first],
        check=True, env=env, timeout=120,
    )


def test_sdk_follows_active_installation_without_reusing_previous_parser(tmp_path):
    import os
    import shutil
    import subprocess
    import textwrap

    roots = []
    for name, relative in (
        ("first", "attendance-industry"),
        ("second", "system/attendance-industry"),
    ):
        root = tmp_path / name
        roots.append(str(root))
        shutil.copytree(
            ENGINE_BACKEND.parent, root / relative, ignore=shutil.ignore_patterns("__pycache__")
        )

    script = textwrap.dedent("""
        from dataclasses import asdict
        from importlib import import_module
        from pathlib import Path
        import sys

        root = Path(sys.argv[1])
        sys.path.insert(0, str(root))
        from app.infrastructure.mods import mod_manager
        from app.mod_sdk import attendance as sdk, attendance_headers as headers

        workbook = root / "tests/fixtures/synthetic_attendance/synthetic-dingtalk-source.xlsx"
        reference = None
        for directory in (sys.argv[2], sys.argv[3], sys.argv[2]):
            mod_manager._mod_manager = mod_manager.ModManager(directory)
            backend = Path(sdk.ensure_attendance_engine_on_path())
            assert backend.is_relative_to(directory)
            parser = import_module("attendance_engine.parser")
            assert Path(parser.__file__).resolve().is_relative_to(backend), parser.__file__
            sys.path.insert(0, str(root))
            try:
                assert sdk.parse_attendance_workbook is parser.parse_attendance_workbook
                assert sys.path[0] == str(root)
            finally:
                sys.path.pop(0)
            assert sdk.convert_attendance_file is import_module("attendance_engine.convert").convert_attendance_file
            assert sdk.attendance_workspace_root is import_module("attendance_engine.paths").attendance_workspace_root
            assert headers.ResolvedHeader is parser.ResolvedHeader
            assert headers.resolve_daily_stats_header is parser.resolve_daily_stats_header
            parsed = sdk.parse_attendance_workbook(workbook, use_llm=False)
            assert len(parsed.records) == 2480
            assert isinstance(parsed.records[0], parser.AttendanceDayRecord)
            if reference is None:
                reference = asdict(parsed)
            assert asdict(parsed) == reference

        # A broken new installation must not silently use the old parser.
        broken = Path(sys.argv[3]) / "system/attendance-industry/backend/attendance_engine"
        broken.rename(broken.with_name("missing"))
        mod_manager._mod_manager = mod_manager.ModManager(sys.argv[3])
        try:
            sdk.parse_attendance_workbook(workbook, use_llm=False)
        except RuntimeError as exc:
            assert "考勤解析不可用" in str(exc)
        else:
            raise AssertionError("reused parser from the previous installation")
        mod_manager._mod_manager = mod_manager.ModManager(sys.argv[2])
        assert sdk.parse_attendance_workbook is parser.parse_attendance_workbook
    """)
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(REPO_ROOT), *roots],
        check=True,
        env={**os.environ, "XCAGI_MODS_ROOT": roots[0], "FHD_ATTENDANCE_LLM": "off"},
        timeout=120,
    )
