"""Owner-bound Computer Use adapters for the existing desktop_automation tool.

The Agent runtime owns planning, approval, task status and billing. This boundary
only fences the physical device and retains non-replayable effect receipts.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import FileLock, Timeout

from app.application import desktop_consent
from app.desktop_automation.control_grounding import (
    bind_text_target, bind_visual_target, normalized_text, validate_query,
)
from app.desktop_automation.drivers import MacDriver
from app.desktop_automation.profiles import ApplicationProfiles, ProfileStoreUnavailable
from app.domain.autonomy.computer_use_policy import (
    desktop_readback_failure, navigation_assertion, normalize_computer_effect,
)
from app.domain.browser_receipt import evidence_hash as _fingerprint
from app.utils.deployment import env_flag, is_desktop_mode
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
    from app.desktop_automation.computer_desktop import PyAutoGuiComputer

COMPUTER_ACTIONS = frozenset(
    {"computer_status", "computer_observe", "computer_execute", "computer_stop", "computer_result"}
)
_OBSERVATION_FIELDS = (
    "sha256",
    "width",
    "height",
    "input_width",
    "input_height",
    "coordinate_space",
)


def _failure(code: str, message: str, *, uncertain: bool = False) -> dict[str, Any]:
    return {
        "success": False,
        "error_code": code,
        "message": message,
        "status": "outcome_unknown" if uncertain else "blocked",
        "verified": False,
        "retryable": False,
        **({"outcome": "unknown", "reconciliation_required": True} if uncertain else {}),
    }


def _metadata(value: Any) -> Any:
    """Keep effect facts, never duplicate screenshots or page contents on disk."""
    if isinstance(value, dict):
        return {
            key: _metadata(item)
            for key, item in value.items()
            if key not in {"data_url", "aria_snapshot", "text", "value", "title", "url"}
        }
    if isinstance(value, list):
        return [_metadata(item) for item in value]
    return value


class _UnreadableEffect(ValueError):
    """A stored effect cannot be treated as a new request."""


class ComputerUseService:
    def __init__(
        self,
        root: Path | None = None,
        *,
        profile_path: Path | None = None,
        driver: MacDriver | None = None,
    ) -> None:
        if root is None:
            from app.utils.path_io.path_utils import get_app_data_dir

            root = Path(get_app_data_dir()) / "computer-use"
        self.root = root
        self._profiles = ApplicationProfiles(profile_path)
        self._mac = driver or MacDriver()

    def list_profiles(self) -> list[dict[str, Any]]:
        return self._profiles.list_profiles()

    def get_profile(self, app_id: str) -> dict[str, Any] | None:
        return self._profiles.get_profile(app_id)

    def register_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._profiles.register_profile(profile)
        except ProfileStoreUnavailable:
            return {
                "success": False,
                "error_code": "desktop_profiles_unavailable",
                "error": "应用档案无法读取或保存",
            }

    def profile_driver_available(self) -> bool:
        return self._mac.is_available()

    def _path(self, owner: str, kind: str, identifier: str) -> Path:
        return self.root / owner / f"{kind}-{_fingerprint(identifier)}.json"

    @staticmethod
    def _read(path: Path, *, allow_empty: bool = True) -> dict[str, Any]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        value = json.loads(raw)
        if not isinstance(value, dict) or (not value and not allow_empty):
            raise ValueError("invalid computer-use receipt")
        return value

    def _read_effect(self, path: Path) -> dict[str, Any]:
        try:
            record = self._read(path, allow_empty=False)
            fingerprint = record.get("fingerprint")
            if record and (
                not isinstance(fingerprint, str)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or record.get("state") not in ("running", "finished")
            ):
                raise ValueError("invalid effect envelope")
            return record
        except (OSError, ValueError, RecursionError) as exc:
            raise _UnreadableEffect from exc

    @staticmethod
    def _write(path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                os.chmod(temporary, 0o600)
                json.dump(value, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _owner(context: dict[str, Any]) -> str:
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

        try:
            actor = _bound_actor(context)
        except AgentModAuthorizationError as exc:
            raise PermissionError("Computer Use requires a bound actor") from exc
        user, tenant = str(actor.id), str(actor.tenant_id or "")
        if tenant and str(context.get("tenant_id") or "") == tenant and desktop_consent.allows(
            context.get("_actor_authorization") or {}
        ):
            return _fingerprint([tenant, user, context["_actor_authorization"]["session_row_id"]])
        if (
            not tenant
            or str(context.get("tenant_id") or "") != tenant
            or user != os.environ.get("XCAGI_COMPUTER_USE_USER_ID", "").strip()
            or tenant != os.environ.get("XCAGI_COMPUTER_USE_TENANT_ID", "").strip()
        ):
            raise PermissionError("本机 Computer Use 未授权给当前账号和企业")
        return _fingerprint([tenant, user])

    @staticmethod
    def _approved(
        params: dict[str, Any], context: dict[str, Any], *, action: str = "computer_execute"
    ) -> tuple[AgentRun, AgentStep, bool]:
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.tool_permission import approval_execution_denial

        if action == "open_app":
            from app.application.tools.surface_authority import require_surface_authority

            # Bind launch to the active executor. Check manual and worker approvals below.
            _, run = require_surface_authority(
                "desktop_automation", action, params, context, approval_required=False
            )
        else:
            run = get_agent_run_repository().get(str(context.get("run_id") or ""))
        step_id = str(context.get("step_id") or "")
        if run is None or not step_id or run.status != "running":
            raise PermissionError("Computer Use 输入只能由已批准的 Agent 任务执行")
        stored = run.metadata.get("runtime_context") or {}
        if any(
            str(stored.get(key) or "") != str(context.get(key) or "")
            for key in ("user_id", "tenant_id")
        ):
            raise PermissionError("Computer Use 执行身份与原任务不一致")
        step = next((item for item in run.steps if item.step_id == step_id), None)
        receipt = run.metadata.get("approval_receipt") or {}
        dispatch = run.metadata.get("dispatch") or {}
        approved = (
            receipt.get("step_id") == step_id
            and receipt.get("tool_id") == "desktop_automation"
            and receipt.get("action") == action
            and bool(receipt.get("approved_by"))
        ) or (dispatch.get("approved_step_id") == step_id and bool(dispatch.get("approved_by")))
        automatic = not approved and action == "computer_execute" and step is not None
        if automatic:
            from app.application.agent_orchestrator.run_repair import RunRepair
            from app.infrastructure.xiaox.receipts import action_parent

            parent = action_parent(context)
            approved = bool(
                parent and stored.get("chat_approval_mode") == "full"
                and parent[1].context.get("chat_approval_mode") == "full"
                and parent[1].run.metadata.get("runtime_execution_mode") == "execute"
                and any(
                    call.get("child_run_id") == run.run_id and call.get("params") == params
                    and call.get("action") == action and call.get("tool_id") == step.tool_id
                    for call in parent[1].metadata["calls"].values()
                )
                and any(e.event_type == "step.auto_approved" and e.data.get("step_id") == step_id for e in run.events)
                and RunRepair.auto_execution_decision(step, stored, preview=True)
            )
        if (
            not approved
            or step is None
            or step.status != "running"
            or (step.tool_id, step.action) != ("desktop_automation", action)
            or step.params != params
            or approval_execution_denial("desktop_automation", action, context)
        ):
            raise PermissionError("Computer Use 动作与已批准任务不一致")
        return run, step, automatic

    def _profile_action(self, action: str, params: dict[str, Any], context: dict[str, Any]) -> dict:
        if not context.get("user_id"):
            return _failure("computer_permission_denied", "桌面动作需要已登录账号")
        if action == "list":
            return {"success": True, "data": {"profiles": self.list_profiles()}}
        app_id = str(params.get("app_id") or "")
        if action == "open_app":
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with FileLock(str(self.root / "device.lock"), timeout=0):
                run, step, _ = self._approved(params, context, action=action)
                metadata = run.metadata["plan"].get("metadata") or {}
                target = None
                # Historical steps named only the registered app. New plans also bind its bundle.
                if "desktop_app_targets" in metadata:
                    targets = metadata["desktop_app_targets"]
                    target = targets.get(step.node_id) if isinstance(targets, dict) else None
                    if not isinstance(target, dict):
                        return _failure("desktop_app_target_changed", "原任务的应用目标缺失")
                return self._app_workflow(app_id, action, target)
        return self._app_workflow(app_id, action)

    def _app_workflow(self, app_id: str, action: str, target: dict | None = None) -> dict:
        profile = self.get_profile(app_id)
        if profile is None:
            message = f"未登记应用档案：{app_id}"
            return {"success": False, "error": message, "message": message}
        bundle = profile.get("mac_bundle_id") or ""
        if not bundle or not self.profile_driver_available():
            message = "需要 macOS 驱动与档案中的 mac_bundle_id"
            return {"success": False, "error": message, "message": message}
        if target is not None and target != {"app_id": app_id, "mac_bundle_id": bundle}:
            return _failure(
                "desktop_app_target_changed", "应用档案与原审批目标不同，请重新选择应用"
            )
        result = {
            "workflow": action,
            "app_id": app_id,
            "mac_bundle_id": bundle,
            "accessibility_trusted": self._mac.accessibility_trusted(),
        }
        if action == "open_app":
            try:
                opened = self._mac.open_app(bundle)
            except (OSError, subprocess.SubprocessError):
                return {
                    **result,
                    **_failure(
                        "desktop_app_launch_unconfirmed",
                        "无法确认系统是否已接收启动请求",
                        uncertain=True,
                    ),
                }
            if not opened["success"]:
                return {**result, **opened, "message": opened.get("error") or "系统拒绝启动请求"}
            result["launch_accepted"] = True
        try:
            running = self._mac.is_running(bundle)
        except (OSError, subprocess.SubprocessError):
            if action == "app_status":
                return {
                    **result,
                    **_failure("desktop_app_status_unavailable", "无法确认应用运行状态"),
                }
            running = None
        if action == "open_app":
            return {
                **result,
                "running": running,
                "success": True,
                "message": "系统已接收应用启动请求",
            }
        return {
            **result,
            "running": running,
            "success": True,
            "message": "应用正在运行" if running else "应用未运行",
        }

    @staticmethod
    def _browser():
        from app.desktop_automation.computer_browser import PlaywrightComputer

        origins = json.loads(os.environ.get("XCAGI_COMPUTER_USE_ALLOWED_ORIGINS", "[]"))
        if not isinstance(origins, list) or any(not isinstance(item, str) for item in origins):
            raise ValueError("XCAGI_COMPUTER_USE_ALLOWED_ORIGINS must be a JSON string array")
        return PlaywrightComputer(
            allowed_origins=tuple(origins),
            executable_path=os.environ.get("XCAGI_COMPUTER_USE_BROWSER_EXECUTABLE") or None,
            headless=not env_flag("XCAGI_COMPUTER_USE_HEADFUL"),
        )

    @staticmethod
    def _desktop() -> PyAutoGuiComputer:
        from app.desktop_automation.computer_desktop import PyAutoGuiComputer

        if not is_desktop_mode():
            raise PermissionError("系统桌面控制只能在桌面宿主运行")
        return PyAutoGuiComputer()

    def invoke(
        self, action: str, params: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            if action in {"list", "open_app", "app_status"}:
                return self._profile_action(action, params, context)
            try:
                owner = self._owner(context)
            except PermissionError:
                if not is_desktop_mode():
                    return _failure(
                        "computer_permission_denied",
                        "当前任务在服务器上运行。请在 Mac 管理中心选择「本机小X」，登录后点「本机控制」。",
                    )
                raise
            if action not in COMPUTER_ACTIONS:
                return _failure("computer_action_invalid", "未知 Computer Use 动作")
            local = desktop_consent.allows(context.get("_actor_authorization") or {})
            enabled = env_flag("XCAGI_COMPUTER_USE_ENABLED") or local
            if local and action == "computer_execute" and params.get("target") != "desktop":
                return _failure("computer_permission_denied", "本机授权不包含浏览器自动化")
            wallet_scope, sites = None, {}
            if local and action in {"computer_status", "computer_observe"}:
                actor = context["_actor_authorization"]
                if desktop_consent.permits_admin_action(actor, action):
                    from app.domain.shared_services.kellai_binding_store import browser_accounts

                    wallet_scope = (str(actor["tenant_id"]), str(actor["user_id"]),
                                    str(actor["market_authorization"]["session_owner_id"]))
                    sites = browser_accounts(wallet_scope)
            if action == "computer_status":
                return {
                    "success": True,
                    "enabled": enabled,
                    **({"kellai": sites} if sites else {}),
                    "desktop_mode": is_desktop_mode(),
                    "application_capture_supported": False,
                    "dependencies": {
                        name: importlib.util.find_spec(name) is not None
                        for name in ("pyautogui", "pyperclip", "playwright", "pywinauto")
                        if name != "pywinauto" or sys.platform == "win32"
                    },
                    "runtime_verified": False,
                    "message": "依赖存在不代表录屏权限、输入权限或浏览器启动已经通过",
                }
            if action in {"computer_stop", "computer_result"}:
                return self._control(action, params, owner, context)
            if not enabled:
                return _failure("computer_use_disabled", "Computer Use 未在本机启用")
            if action == "computer_observe":
                if (
                    set(params)
                    - {"app_id", "include_controls", "grounding_query", "grounding_mode"}
                    or (
                        "app_id" in params
                        and (
                            not isinstance(params["app_id"], str)
                            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", params["app_id"])
                        )
                    )
                    or not isinstance(params.get("include_controls", False), bool)
                    or params.get("grounding_mode", "text") not in ("text", "visual")
                    or (
                        params.get("grounding_mode") == "visual" and "grounding_query" not in params
                    )
                ):
                    return _failure(
                        "computer_params_invalid", "桌面观察参数无效；视觉定位需要目标描述"
                    )
                if "grounding_query" in params:
                    validate_query(params["grounding_query"])
                self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
                with FileLock(str(self.root / "device.lock"), timeout=0):
                    if "app_id" in params:
                        if not is_desktop_mode():
                            return _failure(
                                "computer_permission_denied", "系统桌面观察只能在桌面宿主运行"
                            )
                        if self.get_profile(params["app_id"]) is None:
                            return _failure("desktop_profile_not_found", "应用档案未登记")
                        # A profile identifies an app. Current adapters capture only the display.
                        return _failure(
                            "computer_application_capture_unsupported",
                            "当前宿主无法验证图像仅来自指定应用，未采集任何画面或控件。",
                        )
                    desktop = self._desktop()
                    if sites:
                        desktop.browser_sites = sites["sites"]
                    observation = desktop.observe(**params)
                    if not observation.get("success"):
                        return observation
                    controls = observation.get("native_controls") or {}
                    if sites and controls.get("source") == "ax" and controls.get("window_handle"):
                        from app.desktop_automation.macos_controls import document_profile

                        profile = document_profile(controls)
                        if profile and (label := browser_accounts(wallet_scope, profile)):
                            observation = {"kellai_profile": label, **observation}
                    return self._save_observation(owner, observation, params.get("grounding_query"), context.get("parent_run_id"))
            return self._execute(params, context, owner)
        except ProfileStoreUnavailable:
            return _failure("desktop_profiles_unavailable", "应用档案不可用")
        except _UnreadableEffect:
            return _failure(
                "computer_outcome_unknown", "原动作回执无法读取，须核对原执行", uncertain=True
            )
        except PermissionError:
            return _failure("computer_permission_denied", "Computer Use 的本机授权或任务审批未通过")
        except Timeout:
            return _failure("computer_busy", "另一任务正在使用此执行器，请先读取其结果")
        except (ValueError, TypeError, KeyError):
            return _failure("computer_params_invalid", "Computer Use 参数、来源配置或回执无效")
        except RECOVERABLE_ERRORS:
            return _failure("computer_unavailable", "Computer Use 依赖、身份服务或回执存储不可用")

    def _save_observation(self, owner: str, observation: dict, query: str | None, parent: str | None = None) -> dict:
        snapshot_id = uuid.uuid4().hex
        snapshot = {key: observation[key] for key in _OBSERVATION_FIELDS}
        if parent:
            snapshot["parent_run_id"] = parent
        if query:
            binding = bind_text_target(query, observation)
            if binding is not None:
                snapshot["text_target"] = binding
            visual = bind_visual_target(query, observation)
            if visual is not None:
                snapshot["visual_target"] = visual
        controls = observation.get("native_controls")
        # Focus identity can remain available when the control tree is incomplete.
        if controls and all(
            type(controls.get(k)) is int and controls[k] > 0
            for k in ("window_handle", "process_id")
        ):
            snapshot["window_handle"] = controls["window_handle"]
            snapshot["process_id"] = controls["process_id"]
            if digest := observation.pop("window_digest", None):
                snapshot["window_digest"] = digest
            if controls.get("source") == "ax" and controls.get("native_save_panel") is True:
                snapshot["native_save_panel"] = True
        if "window_handle" in snapshot and not controls["truncated"]:
            snapshot["button_names"] = [
                _fingerprint(normalized_text(item["name"])) for item in controls["controls"]
                if item.get("control_type") == "Button" and item.get("name")
            ]
            snapshot["button_ids"] = [
                item["automation_id"]
                for item in controls["controls"]
                if item["control_type"] == "Button" and item["enabled"] and item["automation_id"]
            ]
        self._write(
            self._path(owner, "observation", snapshot_id),
            {"created_at": time.time(), **snapshot},
        )
        return {**observation, "snapshot_id": snapshot_id, "expires_in_seconds": 120}

    def _control(
        self, action: str, params: dict[str, Any], owner: str, context: dict
    ) -> dict[str, Any]:
        request_id = params.get("request_id")
        if (
            set(params) != {"request_id"}
            or not isinstance(request_id, str)
            or not 1 <= len(request_id) <= 128
        ):
            raise ValueError("request_id required")
        record = self._read_effect(self._path(owner, "effect", request_id))
        if not record:
            return _failure("computer_receipt_not_found", "当前账号没有此执行回执")
        if action == "computer_stop" and record.get("state") == "running":
            self._write(self._path(owner, "stop", request_id), {"requested_at": time.time()})
            return {
                "success": True,
                "status": "stop_requested",
                "request_id": request_id,
                "stopped": False,
            }
        result = record.get("result")
        if (
            record.get("state") != "finished"
            or not isinstance(result, dict)
            or type(result.get("success")) is not bool
            or result.get("request_id") != request_id
            or (record.get("run_id") and result.get("run_id") != record["run_id"])
            or (result["success"] and result.get("verified") is not True)
        ):
            result = _failure(
                "computer_outcome_unknown",
                "执行中或终态未回写；请核对原执行，禁止自动重放",
                uncertain=True,
            )
        elif isinstance(result.get("verification"), dict) and result["verification"].get(
            "scope"
        ) in {"sales_order_state", "desktop_output_file"}:
            from app.application.desktop_sales_readback import read_order_state

            original_scope = (record.get("binding") or {}).get("scope") or {}
            active_mod = (context.get("_mod_authorization") or {}).get("mod_id") or ""
            if original_scope.get("mod_id") != active_mod or (
                result["verification"]["scope"] == "sales_order_state"
                and read_order_state(result["verification"], context) is None
            ):
                raise PermissionError("原桌面回执不在当前查询权限范围")
        return {
            **result,
            "request_id": request_id,
            "receipt_state": record.get("state"),
            "replayed": True,
        }

    def _execute(
        self, params: dict[str, Any], context: dict[str, Any], owner: str
    ) -> dict[str, Any]:
        if set(params) - {"request_id", "target", "steps", "verification", "snapshot_id"}:
            raise ValueError("unexpected execution fields")
        request_id, target = params.get("request_id"), params.get("target")
        if (
            not isinstance(request_id, str)
            or not 1 <= len(request_id) <= 128
            or target not in {"desktop", "browser"}
        ):
            raise ValueError("request_id and target required")
        steps, verification = params.get("steps"), params.get("verification")
        if (
            not isinstance(steps, list)
            or not 1 <= len(steps) <= 20
            or (verification is not None and not isinstance(verification, dict))
        ):
            raise ValueError("invalid steps or verification")
        fingerprint = _fingerprint(params)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        uses_desktop = target == "desktop" or env_flag("XCAGI_COMPUTER_USE_HEADFUL")
        lock_name = "device.lock" if uses_desktop else f"browser-{owner}.lock"
        path = self._path(owner, "effect", request_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (
            FileLock(str(path) + ".lock", timeout=0),
            FileLock(str(self.root / lock_name), timeout=0),
        ):
            prior = self._read_effect(path)
            if prior:
                if prior.get("fingerprint") != fingerprint:
                    return _failure(
                        "computer_request_conflict", "request_id 已绑定其他动作，未执行"
                    )
                if not prior.get("run_id") or not prior.get("step_id"):
                    return _failure(
                        "computer_outcome_unknown",
                        "执行回执缺少原任务或步骤标识，请核对原执行",
                        uncertain=True,
                    )
                if (prior["run_id"], prior["step_id"]) != (
                    context.get("run_id"),
                    context.get("step_id"),
                ):
                    return _failure(
                        "computer_request_conflict", "request_id 已绑定其他任务或步骤，未执行"
                    )
                return self._control("computer_result", {"request_id": request_id}, owner, context)
            _, _, automatic = self._approved(params, context)
            expected = None
            transition = button = None
            file_condition = None
            mac_panel = False
            output_path = None
            baseline_at = 0.0
            if target == "desktop":
                snapshot_id = params.get("snapshot_id")
                if not isinstance(snapshot_id, str) or not snapshot_id:
                    raise ValueError("snapshot_id required")
                observed_path = self._path(owner, "observation", snapshot_id)
                expected = self._read(observed_path)
                if (
                    not expected
                    or expected.get("used_by")
                    or not 0 <= time.time() - expected.get("created_at", 0) <= 120
                ):
                    return _failure("stale_observation", "请重新观察桌面后再批准动作")
                if automatic and (
                    expected.get("parent_run_id") != context.get("parent_run_id")
                    or not expected.get("window_handle") or not expected.get("process_id")
                ):
                    return _failure("stale_observation", "请在当前任务重新观察前台窗口，开启 include_controls 后再操作")
                from app.application.desktop_file_readback import (
                    output_file_condition,
                    supports_native_save_as,
                )
                from app.application.desktop_sales_readback import (
                    read_order_state,
                    sales_transition,
                )

                if verification and set(verification) == {"new_button"}:
                    button = validate_query(verification["new_button"])
                    if ("button_names" not in expected
                            or _fingerprint(normalized_text(button)) in expected["button_names"]):
                        return _failure("desktop_baseline_unavailable", "按钮已存在或控件树不完整，未操作")
                file_condition = output_file_condition(steps, verification)
                mac_panel = (
                    file_condition is not None
                    and sys.platform == "darwin"
                    and expected.get("native_save_panel") is True
                    and type(expected.get("window_handle")) is int
                    and type(expected.get("process_id")) is int
                )
                if file_condition is not None and not supports_native_save_as() and not mac_panel:
                    return _failure(
                        "computer_save_as_unsupported",
                        "请在受支持的另存为对话框内观察并聚焦文件名输入框",
                    )
                transition = sales_transition(verification)
                if transition is not None:
                    if read_order_state(transition, context) != transition["from"]:
                        return _failure(
                            "computer_sales_baseline_unavailable",
                            "无法确认已批准订单的起始状态，未执行桌面输入",
                        )
                    baseline_at = time.time()
                adapter = self._desktop()
            else:
                if params.get("snapshot_id"):
                    raise ValueError("browser task does not use a desktop snapshot")
                adapter = self._browser()
                adapter.validate(steps, verification)
            record = {
                "fingerprint": fingerprint,
                "state": "running",
                "run_id": context.get("run_id"),
                "step_id": context.get("step_id"),
                "started_at": time.time(),
            }
            from app.application.agent_orchestrator.run_repository import get_agent_run_repository
            from app.application.agent_orchestrator.verification_surface import (
                execution_surface_binding,
            )

            run = get_agent_run_repository().get(str(context.get("run_id") or ""))
            record["binding"] = execution_surface_binding(run, params, context) if run else {}
            if (transition is not None or file_condition is not None or button) and not record["binding"]:
                return _failure(
                    "computer_verification_contract_unavailable", "无法绑定原桌面核验契约"
                )
            if file_condition is not None:
                from app.application.desktop_file_readback import allocate_output_path

                output_path = allocate_output_path(
                    file_condition, record["binding"], owner, native_panel=mac_panel
                )
                if not mac_panel:
                    steps = [{"action": "type", "text": str(output_path)}, steps[1]]
            self._write(path, record)

            def cancelled() -> bool:
                from app.application.agent_orchestrator.business_write_guard import (
                    recheck_worker_claim,
                )
                from app.application.agent_orchestrator.run_repository import (
                    get_agent_run_repository,
                )
                from app.application.tool_execution_deadline import check_invocation_deadline

                check_invocation_deadline()
                recheck_worker_claim()
                self._owner(context)
                command = get_agent_run_repository().latest_task_control(
                    str(context.get("run_id") or "")
                )
                return (
                    not (
                        env_flag("XCAGI_COMPUTER_USE_ENABLED")
                        or desktop_consent.allows(context.get("_actor_authorization") or {}, inputs=automatic)
                    )
                    or self._path(owner, "stop", request_id).exists()
                    or bool(command and command.action in {"pause", "cancel"})
                )

            try:
                if expected is not None:
                    self._write(observed_path, {**expected, "used_by": request_id})
                if mac_panel:
                    result = adapter.execute_mac_save_panel(output_path, expected, cancelled)
                else:
                    result = adapter.execute(
                        steps,
                        None
                        if transition is not None or file_condition is not None or button
                        else verification,
                        cancelled=cancelled,
                        **({"expected": expected} if expected is not None else {}),
                    )
                if not isinstance(result, dict):
                    raise ValueError("invalid computer adapter receipt")
                if file_condition is not None and output_path is not None:
                    from app.application.desktop_file_readback import finish_output_file

                    result = finish_output_file(
                        result,
                        file_condition,
                        output_path,
                        {**context, **record["binding"]},
                        cancelled,
                    )
                elif button:
                    result = _read_new_button(adapter, result, expected, button, len(steps), cancelled)
                elif transition is not None:
                    from app.application.desktop_sales_readback import finish_sales_readback

                    result = finish_sales_readback(
                        result, transition, context, baseline_at, len(steps), cancelled
                    )
                elif (
                    sys.platform == "darwin" and expected and expected.get("window_handle")
                    and verification is None and (assertion := navigation_assertion(steps))
                    and desktop_readback_failure(result, len(steps)) is None
                ):
                    from app.desktop_automation.macos_controls import finish_navigation

                    result = finish_navigation(result, assertion, expected, cancelled)
            except BOUNDARY_ERRORS:  # adapter boundary; input may already have occurred
                result = _failure(
                    "computer_outcome_unknown",
                    "输入执行中断，结果须核对，未自动重试",
                    uncertain=True,
                )
            # A replacement snapshot is evidence for a separately approved step. Issue it
            # only at a known zero-input boundary while the original device lock is held.
            try:
                fresh = result.pop("fresh_observation", None)
                if (
                    fresh
                    and target == "desktop"
                    and result.get("code") == "stale_observation"
                    and result.get("executed") is False
                    and not result.get("may_have_executed")
                    and len(steps) == 1
                    and steps[0].get("action") in {"click_text", "click_visual"}
                    and not cancelled()
                ):
                    is_visual = steps[0]["action"] == "click_visual"
                    query = steps[0]["query" if is_visual else "text"]
                    saved = self._save_observation(owner, fresh, query)
                    result["recovery"] = {
                        "status": "new_approval_required",
                        "snapshot_id": saved["snapshot_id"],
                        "expires_in_seconds": saved["expires_in_seconds"],
                        "data_url": fresh["data_url"],
                    }
                    if is_visual:
                        point = fresh["grounding"]["candidate"]
                        result["recovery"]["candidate"] = {"x": point["x"], "y": point["y"]}
            except BOUNDARY_ERRORS as exc:
                # Recovery evidence is optional; it must not erase the original
                # no-input receipt or strand its durable device effect as running.
                result.pop("recovery", None)
                logging.getLogger(__name__).warning(
                    "computer recovery observation unavailable (%s)", type(exc).__name__
                )
            try:
                result = normalize_computer_effect(
                    {**result, "request_id": request_id, "run_id": context.get("run_id")}
                )
            except BOUNDARY_ERRORS:
                result = _failure(
                    "computer_outcome_unknown", "动作回执无效，须核对原执行", uncertain=True
                )
                result.update(request_id=request_id, run_id=context.get("run_id"))
            try:
                self._write(
                    path,
                    {
                        **record,
                        "state": "finished",
                        "finished_at": time.time(),
                        "result": _metadata(result),
                    },
                )
            except BOUNDARY_ERRORS:
                return _failure(
                    "computer_receipt_unknown", "动作后回执未持久化，须核对原执行", uncertain=True
                )
            return result


def _read_new_button(adapter, result, expected, button, count, cancelled):
    """Prove one new native control in the original window, never a business effect."""
    if (failure := desktop_readback_failure(result, count)) is not None:
        return failure
    if not cancelled():
        observed = adapter.observe(include_controls=True, grounding_query=button)
        match = bind_text_target(button, observed)
        if (match and match["source"] in {"ax", "uia"} and not cancelled()
                and all(match.get(key) == expected.get(key) for key in ("window_handle", "process_id"))):
            return {**result, "success": True, "verified": True, "status": "verified", "verification": {
                "scope": "new_native_button", "observed_at": time.time(), "initially_absent": True,
                "query_sha256": match["query_sha256"], "business_verified": False,
            }}
    return result


def invoke_computer_use(
    action: str, params: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    local = bool(desktop_consent._host_key())
    result = ComputerUseService().invoke(action, params, context)
    # A native grant permits local inspection, never relaying the display to a model.
    return _metadata(result) if local else result
