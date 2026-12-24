"""Run-scoped Xiaox grants on the existing durable AgentRun CAS repository.

Only product control-plane glue lives here. The external runtime never owns
identity, task approval, or business receipts. Tokens are audience-separated and
only their hashes are persisted; resuming a thread cannot resurrect authority.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, cast

from app.application.agent_orchestrator.run_control import run_operation_lock
from app.application.agent_orchestrator.run_models import AgentRun, RunEvent, utc_now_iso
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime.verification_budget import (
    INTERACTIVE_BUDGET_KEY,
    fold_runtime_time,
    reconcile_runtime_time,
    runtime_time_exhausted,
    time_budget_write,
)
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_digest
from app.infrastructure.xiaox.stuck_detection import (
    ToolStuckDetector,
    build_observation_record,
    events_from_history,
    record_loop_stop,
)

_KEY = "xiaox_runtime"
_AUDIENCES = frozenset({"mcp", "model"})
_MAX_TOOL_INVOCATIONS = 128
# Distinct search results or varied execution errors are not business progress.
_MAX_NO_BUSINESS_PROGRESS = 6
# 10 条观测 = 20 个事件，与上游 StuckDetector 的扫描窗口一致。
_TOOL_OBSERVATION_WINDOW = 10
# 参数在变、结果却没有新业务事实时，连续这么多次即判定原地打转。
_TOOL_NO_PROGRESS_REPETITIONS = 6
_TOOL_OBSERVATION_SEEN = 64
_TOOL_STOP_MESSAGES = {
    "tool_call_budget_exhausted": "原任务工具调用次数已达上限，已确认回执保留",
    "tool_loop_detected": "检测到重复工具调用且结果无进展，已确认回执保留",
}
_IDENTITY_FIELDS = (
    "user_id",
    "actor_id",
    "tenant_id",
    "mod_id",
    "active_mod_id",
    "_actor_authorization",
    "_mod_authorization",
    "session_id",
    "conversation_id",
    "_conversation_revision",
    "workspace_id",
    "workspace_root",
    "parent_run_id",
    "parent_task_id",
    "root_run_id",
    "employee_id",
    "employee_tool_allowlist",
    "_employee_gate_contract",
)


def has_legacy_runtime_binding(run: AgentRun) -> bool:
    """Detect unreconciled persisted runtime protocols, including partial upgrades."""
    return (
        run.intent == "codex.runtime"
        or run.metadata.get("runtime_type") == "codex"
        or "codex_runtime" in run.metadata
        or any(
            key in run.metadata
            for key in (
                "_codex_queued_request",
                "_codex_system_prompt",
                "_codex_input_data",
                "_codex_history",
            )
        )
        or "codex_result" in run.final_output
    )


class XiaoxBindingError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.before_dispatch = False


def _tool_observation(name: str, result: dict[str, Any]) -> dict[str, Any]:
    if name not in {"execute_action", "execute_read"}:
        return result
    # Compare business facts in the full tool output, not fresh IDs or timestamps.
    return {
        **{
            key: result.get(key)
            for key in ("success", "verified", "status", "execution", "error_code", "artifacts")
        },
        "tool_calls": [
            {key: row.get(key) for key in ("tool_id", "action", "params", "output", "status")}
            for row in result.get("tool_calls") or []
        ],
    }


def validate_model_routes(run: AgentRun, identities: list[str]) -> None:
    primary = identities[0]
    configured = (run.metadata.get("xiaox_runtime") or {}).get("runtime_config")
    if (
        run.metadata.get("runtime_route_identity") != primary
        or run.metadata.get("runtime_authorized_model_routes", [primary]) != identities
        or run.metadata.get("runtime_effective_model_route", primary) not in identities
        or (
            configured is not None
            and (
                not isinstance(configured, dict)
                or configured.get("route_identity") != primary
                or configured.get("authorized_model_routes", [primary]) != identities
            )
        )
    ):
        raise XiaoxBindingError("runtime_changed", "原任务的模型路由及备用授权不能改变")


def _identity(run: AgentRun) -> str:
    context = run.metadata.get("runtime_context") or {}
    identity = {"owner": run.user_id, **{k: context.get(k) for k in _IDENTITY_FIELDS}}
    if "management_dispatch_sha256" in run.metadata:
        identity["management_dispatch_sha256"] = run.metadata["management_dispatch_sha256"]
    if "_credential_authorization" in context:
        identity["_credential_authorization"] = context["_credential_authorization"]
    if "_employee_event_binding" in context:
        identity["_employee_event_binding"] = context["_employee_event_binding"]
    return canonical_digest(identity)


@dataclass(frozen=True)
class XiaoxBinding:
    run: AgentRun

    @property
    def run_id(self) -> str:
        return self.run.run_id

    @property
    def context(self) -> dict[str, Any]:
        return copy.deepcopy(self.run.metadata.get("runtime_context") or {})

    @property
    def metadata(self) -> dict[str, Any]:
        return copy.deepcopy(self.run.metadata[_KEY])

    @property
    def thread_id(self) -> str:
        return str(self.run.metadata[_KEY].get("thread_id") or "")

    @property
    def generation(self) -> int:
        return self.run.metadata[_KEY]["generation"]

    def call_snapshot(self, call_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.run.metadata[_KEY]["calls"][call_id])


@dataclass(frozen=True)
class XiaoxGrant:
    binding: XiaoxBinding
    mcp_token: str
    model_token: str


def prepare_xiaox_resume(run: AgentRun, *, requested_by: str, command_id: str) -> None:
    """Stage the original control intent; the existing worker starts execution."""
    run.status, run.error = "queued", ""
    run.metadata["control"] = {
        "state": "running",
        "requested_by": requested_by,
        "command_id": command_id,
    }
    run.add_event("run.resumed", "原 Xiaox 任务恢复", {"command_id": command_id})


class XiaoxBindingStore:
    def __init__(self, repository: SQLAlchemyAgentRunRepository | None = None) -> None:
        if repository is None:
            from app.application.agent_orchestrator.run_repository import get_agent_run_repository

            resolved = get_agent_run_repository()
        else:
            resolved = repository
        if not isinstance(resolved, SQLAlchemyAgentRunRepository):
            raise XiaoxBindingError("durable_storage_required", "Xiaox 运行需要持久化任务仓储")
        self.repository = resolved

    @staticmethod
    def _reject_legacy_binding(run: AgentRun) -> None:
        # Do not open a second ledger over a pre-upgrade binding before reconciling it.
        if has_legacy_runtime_binding(run):
            raise XiaoxBindingError(
                "runtime_migration_required", "原运行绑定尚待迁移，禁止重建运行状态"
            )

    def _load_run(self, run_id: str, missing: str = "原任务不存在") -> AgentRun:
        run = self.repository.get(run_id)
        if run is None:
            raise XiaoxBindingError("binding_missing", missing)
        self._reject_legacy_binding(run)
        return run

    def get(self, run_id: str) -> XiaoxBinding:
        run = self._load_run(run_id, "Xiaox 运行绑定不存在")
        if not isinstance(run.metadata.get(_KEY), dict):
            raise XiaoxBindingError("binding_missing", "Xiaox 运行绑定不存在")
        return XiaoxBinding(run)

    @staticmethod
    def _clone(previous: AgentRun) -> AgentRun:
        # Fresh SQL metadata is a JSON tree, independent of the CAS snapshot.
        cloned = json.loads(json.dumps(previous.metadata, ensure_ascii=False))
        return copy.deepcopy(previous, {id(previous.metadata): cloned})

    def update(
        self,
        run_id: str,
        mutation: Callable[[AgentRun, dict[str, Any]], None],
        *,
        generation: int | None = None,
        retry_failed: bool = False,
        guard: Callable[[Any, AgentRun, dict[str, Any], bool], None] | None = None,
        skip_unchanged: bool = False,
        check_budget: bool = True,
    ) -> XiaoxBinding:
        """Retry metadata CAS, never business callbacks."""
        # Serialize only this run's metadata callbacks. Tool I/O remains parallel;
        # SQL CAS and generation checks still fence other processes.
        with run_operation_lock(f"xiaox.metadata:{run_id}"):
            for _ in range(8):
                previous = self._load_run(run_id)
                current = self._clone(previous)
                metadata = current.metadata.setdefault(_KEY, {})
                if generation is not None:
                    self._validate_current(current, metadata, generation, check_budget=check_budget)
                if retry_failed:
                    self._validate_authority(previous, metadata)
                with time_budget_write(run_id):
                    if guard is None:
                        mutation(current, metadata)
                        accepted = self.repository.save_if_unchanged(
                            current,
                            previous,
                            allow_safe_retry=retry_failed,
                            skip_unchanged=skip_unchanged,
                        )
                    else:
                        from app.application.aiopen.service import (
                            api_key_execution_publication_scope,
                        )
                        from app.db.models.agent import AgentRunRecord

                        # Hold the credential fence through commit. No external I/O in callbacks.
                        with (
                            api_key_execution_publication_scope(
                                previous.metadata.get("runtime_context") or {}
                            ) as credential_current,
                            self.repository.transaction() as db,
                        ):
                            db.query(AgentRunRecord).filter_by(run_id=run_id).update(
                                {AgentRunRecord.status: AgentRunRecord.status},
                                synchronize_session=False,
                            )
                            record = db.get(AgentRunRecord, run_id, populate_existing=True)
                            if record is None:
                                raise XiaoxBindingError("binding_missing", "原任务不存在")
                            if self.repository._record_to_run(record).to_dict() != previous.to_dict():
                                continue
                            guard(db, current, metadata, credential_current)
                            mutation(current, metadata)
                            accepted = skip_unchanged and current.to_dict() == previous.to_dict()
                            if not accepted:
                                accepted = self.repository.save_if_unchanged_in_session(
                                    db, current, previous, allow_safe_retry=retry_failed
                                )
                            if not accepted:
                                db.rollback()
                    if accepted:
                        return self.get(run_id)
        raise XiaoxBindingError("binding_conflict", "任务状态已变化，请重新读取")

    def publication_error_in_session(
        self,
        db: Any,
        run: AgentRun,
        metadata: dict[str, Any],
        *,
        generation: int | None = None,
        credential_current: bool | None = None,
    ) -> XiaoxBindingError | None:
        from app.infrastructure.xiaox.lifecycle import (
            publication_error_in_session as _publication_error_in_session,
        )

        return cast(
            "XiaoxBindingError | None",
            _publication_error_in_session(
                self,
                db,
                run,
                metadata,
                generation=generation,
                credential_current=credential_current,
            ),
        )

    def reconcile_active_time(self, run_id: str) -> XiaoxBinding:
        return reconcile_runtime_time(self, run_id)

    @staticmethod
    def _validate_goal(run: AgentRun, metadata: dict[str, Any]) -> str:
        from app.domain.task_lifecycle.agent_runtime_contract import validate_runtime_goal

        legacy_unstarted = (
            "version" not in metadata
            and type(metadata.get("generation")) is int
            and metadata["generation"] == 0
            and metadata.get("runtime_status") == "not_started"
            and metadata.get("coordinator_active") is False
            and metadata.get("revoked") is True
            and not any(
                metadata.get(key)
                for key in (
                    "calls",
                    "token_hashes",
                    "thread_id",
                    "model_requests",
                    "active_started_at",
                    "active_seconds",
                    "model_reconciliation_required",
                )
            )
        )
        if (
            metadata
            and not legacy_unstarted
            and (type(metadata.get("version")) is not int or metadata["version"] != 1)
        ):
            raise XiaoxBindingError(
                "runtime_contract_unsupported", "原运行绑定版本不受支持，请保留原件并核对兼容性"
            )
        if not run.metadata.get("runtime_goal_contract"):
            if metadata.get("calls") or run.metadata.get("runtime_goal_digest"):
                raise XiaoxBindingError("goal_changed", "原任务目标合同已丢失")
            return ""  # Initial host binding only; claim_call requires the contract.
        try:
            digest = validate_runtime_goal(run)
        except (TypeError, ValueError, KeyError) as exc:
            raise XiaoxBindingError("goal_changed", "原任务目标或授权范围已变化") from exc
        if metadata.get("goal_digest", digest) not in {"", digest}:
            raise XiaoxBindingError("goal_changed", "原任务目标合同不能改变")
        return digest

    @staticmethod
    def _validate_authority(
        run: AgentRun,
        metadata: dict[str, Any],
        locked_db: Any = None,
        *,
        credential_current: bool | None = None,
        read_only: bool = False,
    ) -> None:
        from app.application.agent_orchestrator.run_lifecycle import continuation_conversation_error
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

        context = dict(run.metadata.get("runtime_context") or {})
        try:
            actor = _bound_actor(context)
        except AgentModAuthorizationError as exc:
            raise XiaoxBindingError("owner_changed", "原登录身份或业务范围已失效") from exc
        if str(actor.id) != str(run.user_id) or (
            metadata.get("identity_digest") and metadata["identity_digest"] != _identity(run)
        ):
            raise XiaoxBindingError("owner_changed", "运行绑定的账号、租户或能力范围已变化")
        if "_credential_authorization" in context:
            if credential_current is None:
                from app.application.aiopen.service import api_key_execution_context_current

                try:
                    credential_current = api_key_execution_context_current(context)
                except OSError as exc:
                    raise XiaoxBindingError("owner_changed", "原调用凭据无法核验") from exc
            if not credential_current:
                raise XiaoxBindingError("owner_changed", "原调用凭据已撤销、过期或授权范围已变化")
        if context.get("session_id") or context.get("conversation_id"):
            if type(context.get("_conversation_revision")) is not int:
                raise XiaoxBindingError("conversation_changed", "会话运行缺少可信历史版本")
            error = (
                continuation_conversation_error(run, context, locked_db, read_only=True)
                if read_only
                else continuation_conversation_error(run, context, locked_db)
            )
            if error:
                raise XiaoxBindingError("conversation_changed", error)
        XiaoxBindingStore._validate_goal(run, metadata)

    def create(
        self,
        run_id: str,
        *,
        ttl_seconds: int = 900,
        allowed_actions: list[str] | None = None,
        runtime_config: dict[str, Any] | None = None,
    ) -> XiaoxGrant:
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 3600:
            raise XiaoxBindingError("invalid_ttl", "运行授权有效期必须在 30 至 3600 秒之间")
        config = copy.deepcopy(runtime_config or {})
        if any(x in json.dumps(config).lower() for x in ('"api_key"', '"token"', '"secret"')):
            raise XiaoxBindingError("invalid_config", "运行配置不得持久化凭据")
        tokens = {audience: f"{run_id}.{secrets.token_urlsafe(32)}" for audience in _AUDIENCES}

        def grant(run: AgentRun, metadata: dict[str, Any]) -> None:
            self._validate_authority(run, metadata)
            self._validate_control(run)
            now = time.time()
            if metadata.get("coordinator_active") and float(metadata.get("expires_at", 0)) > now:
                raise XiaoxBindingError("binding_conflict", "该任务已有活动的 Xiaox 执行者")
            if metadata.get("model_reconciliation_required") or any(
                call.get("state") in {"reserved", "unknown"}
                for call in (metadata.get("model_requests") or {}).values()
            ):
                raise XiaoxBindingError("reconciliation_required", "原模型请求或计量结果尚待核对")
            if "runtime_config" in metadata and metadata["runtime_config"] != config:
                raise XiaoxBindingError("runtime_changed", "在途任务不能更换运行时或模型配置")
            normalized = sorted(set(allowed_actions)) if allowed_actions is not None else None
            from app.application.agent_orchestrator.subtask_contracts import (
                contract_allowed_actions,
            )
            from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

            try:
                normalized = contract_allowed_actions(run, normalized)
            except SubtaskContractError as exc:
                raise XiaoxBindingError(exc.code, str(exc)) from exc
            if "allowed_actions" in metadata and metadata["allowed_actions"] != normalized:
                raise XiaoxBindingError("owner_changed", "续跑不能改变原工具授权范围")
            metadata.update(
                version=1,
                identity_digest=_identity(run),
                goal_digest=self._validate_goal(run, metadata),
                runtime_config=config,
                allowed_actions=normalized,
                coordinator_active=True,
                revoked=False,
                expires_at=now + ttl_seconds,
                generation=int(metadata.get("generation", 0)) + 1,
                token_hashes={a: hashlib.sha256(t.encode()).hexdigest() for a, t in tokens.items()},
            )
            metadata.setdefault("calls", {})
            run.metadata["runtime_type"] = "xiaox"
            fold_runtime_time(self.repository, run, metadata)

        binding = self.update(run_id, grant)
        return XiaoxGrant(binding, tokens["mcp"], tokens["model"])

    def _validate_control(self, run: AgentRun, *, for_ancestor: bool = False) -> None:
        from app.application.agent_orchestrator.subtask_contracts import check_subtask_execution
        from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
        from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

        # Ancestor cancel/pause reasons are observed before any subtask-contract verdict.
        original = run
        seen = set()
        for _ in range(16):
            if run.run_id in seen:
                raise XiaoxBindingError("owner_changed", "任务父子关联形成循环")
            seen.add(run.run_id)
            self._validate_run_control(run, for_ancestor=for_ancestor or run is not original)
            parent_id = str((run.metadata.get("runtime_context") or {}).get("parent_run_id") or "")
            if not parent_id:
                break
            parent = self.repository.get(parent_id)
            if (
                parent is None
                or parent.user_id != original.user_id
                or (
                    tenant_id_of_run(parent) != tenant_id_of_run(original)
                    or mod_id_of_run(parent) != mod_id_of_run(original)
                )
            ):
                raise XiaoxBindingError("owner_changed", "原父任务已丢失或归属发生变化")
            run = parent
        else:
            raise XiaoxBindingError("owner_changed", "任务父子关联层级超限")
        try:
            check_subtask_execution(original, self.repository.get)
        except SubtaskContractError as exc:
            raise XiaoxBindingError(exc.code, str(exc)) from exc

    def _validate_run_control(self, run: AgentRun, *, for_ancestor: bool = False) -> None:
        if "_employee_event_binding" in (run.metadata.get("runtime_context") or {}):
            from app.application.employee_runtime.triggers import recheck_employee_event_admission

            if not recheck_employee_event_admission(run):
                raise XiaoxBindingError(
                    "employee_event_admission_revoked", "原员工事件自治授权已失效"
                )
        if for_ancestor:
            from app.application.agent_orchestrator.subtask_contract_sql import (
                _parent_reconciliation_required,
            )

            with self.repository._session_scope(read_only=True) as db:
                unreconciled = _parent_reconciliation_required(db, run)
            if unreconciled:
                raise XiaoxBindingError("reconciliation_required", "业务执行结果尚未确定，禁止重放")
        elif (
            run.metadata.get("non_retryable")
            or (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        ):
            raise XiaoxBindingError("reconciliation_required", "业务执行结果尚未确定，禁止重放")
        command = self.repository.latest_task_control(run.run_id)
        if command is not None and command.status in {"requested", "applied"}:
            if command.action in {"cancel", "pause"}:
                code = "cancelled" if command.action == "cancel" else "paused"
                raise XiaoxBindingError(code, "任务已请求取消或暂停")
        if run.status in {"cancelled", "paused"}:
            raise XiaoxBindingError(run.status, "任务已取消或暂停")
        if run.status in AGENT_TERMINAL_STATES | {"blocked", "unknown"}:
            raise XiaoxBindingError("run_inactive", "任务当前状态不允许继续调用")

    def check_current(
        self, run_id: str, *, generation: int | None = None, check_budget: bool = True
    ) -> XiaoxBinding:
        return self._checked(self.get(run_id), generation, check_budget)

    def _checked(self, binding: XiaoxBinding, generation: int | None, check_budget: bool) -> XiaoxBinding:
        metadata = binding.run.metadata[_KEY]
        if any(row.get("child_run_id") for row in (metadata.get("calls") or {}).values()):
            self._validate_current(binding.run, metadata, generation, check_budget=False)
            binding = reconcile_runtime_time(self, binding.run_id, initial=binding)
            metadata = binding.run.metadata[_KEY]
        self._validate_current(binding.run, metadata, generation, check_budget=check_budget)
        return binding

    def _validate_current(
        self,
        run: AgentRun,
        metadata: dict[str, Any],
        generation: int | None,
        *,
        check_budget: bool = True,
        locked_db: Any = None,
        credential_current: bool | None = None,
    ) -> None:
        self._validate_control(run)
        self._validate_grant(run, metadata, generation, check_budget=check_budget)
        self._validate_authority(run, metadata, locked_db, credential_current=credential_current)

    @staticmethod
    def _validate_grant(
        run: AgentRun,
        metadata: dict[str, Any],
        generation: int | None,
        *,
        check_budget: bool = True,
    ) -> None:
        """Recheck the original grant inside an execution admission transaction."""

        if metadata.get("revoked"):
            code = str(metadata.get("close_reason") or "token_invalid")
            raise XiaoxBindingError(code, "运行授权已结束")
        if float(metadata.get("expires_at", 0)) <= time.time():
            raise XiaoxBindingError("token_expired", "运行授权已过期")
        if check_budget and runtime_time_exhausted(run, metadata):
            raise XiaoxBindingError("runtime_budget_exhausted", "原任务运行时长预算已耗尽")
        if generation is not None and metadata.get("generation") != generation:
            raise XiaoxBindingError("token_invalid", "运行授权已被更新")

    def _token_binding(self, token: str, audience: str) -> XiaoxBinding:
        if audience not in _AUDIENCES or not isinstance(token, str) or len(token) > 512:
            raise XiaoxBindingError("token_invalid", "运行凭据无效")
        run_id, separator, secret = token.partition(".")
        if not separator or len(secret) < 32:
            raise XiaoxBindingError("token_invalid", "运行凭据无效")
        binding = self.get(run_id)
        expected = str((binding.run.metadata[_KEY].get("token_hashes") or {}).get(audience) or "")
        actual = hashlib.sha256(token.encode()).hexdigest()
        if not expected or not hmac.compare_digest(expected, actual):
            raise XiaoxBindingError("token_invalid", "运行凭据不属于此调用通道")
        return binding

    def observe_model_turn(self, token: str) -> None:
        """Poll live authority and project child time without taking a publication lock."""
        binding = self._token_binding(token, "model")
        run, metadata = binding.run, binding.metadata
        self._validate_control(run)
        self._validate_authority(run, metadata, read_only=True)
        fold_runtime_time(self.repository, run, metadata, initialize=False)
        self._validate_grant(run, metadata, None)
        self._check_model_stop(metadata)

    @staticmethod
    def _check_model_stop(metadata: dict[str, Any]) -> None:
        reason = (metadata.get("tool_call_limit") or {}).get("reason")
        if reason in _TOOL_STOP_MESSAGES:
            raise XiaoxBindingError(reason, _TOOL_STOP_MESSAGES[reason])

    def authenticate(self, token: str, audience: str = "mcp") -> XiaoxBinding:
        original = self._token_binding(token, audience)
        binding = self._checked(original, original.run.metadata[_KEY].get("generation"), True)
        if audience == "mcp" and binding.run.metadata[_KEY].get("active_phase") == "verification":
            raise XiaoxBindingError("verification_only", "独立核验阶段不能调用业务执行通道")
        if audience == "model":
            self._check_model_stop(binding.run.metadata[_KEY])
        return binding

    def admit_tool_invocation(
        self, run_id: str, name: str, arguments: dict[str, Any], *, generation: int
    ) -> XiaoxBinding:
        """Charge every MCP operation to the original SQL task, including discovery."""
        from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

        if name not in XIAOX_TOOL_NAMES or not isinstance(arguments, dict):
            raise XiaoxBindingError("invalid_arguments", "运行工具或参数无效")
        denied = ""

        def admit(run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal denied
            denied = ""
            window = metadata.get("user_feedback_window") or {}
            if window.get("generation") == generation and window.get("received"):
                raise XiaoxBindingError("user_feedback_pending", "原任务已收到补充，请结束本轮并读取新要求")
            count = metadata.get("tool_invocation_count", len(metadata.get("calls") or {}))
            if type(count) is not int or count < 0:
                raise XiaoxBindingError("invalid_budget", "原任务工具调用计数无效")
            from app.domain.employee.trigger_binding import event_repair_limits

            _, patch_steps, _ = event_repair_limits(run.metadata.get("runtime_context") or {})
            maximum = (
                min(_MAX_TOOL_INVOCATIONS, patch_steps) if patch_steps else _MAX_TOOL_INVOCATIONS
            )
            interactive = run.metadata.get(INTERACTIVE_BUDGET_KEY)
            if interactive is not None:
                query_limit = interactive.get("tool_calls") if isinstance(interactive, dict) else None
                if type(query_limit) is not int or query_limit <= 0:
                    raise XiaoxBindingError("invalid_budget", "交互查询工具预算无效")
                maximum = min(maximum, query_limit)
            reason = (metadata.get("tool_call_limit") or {}).get("reason")
            if name == "task_plan_read" and (
                count >= maximum or reason in _TOOL_STOP_MESSAGES
            ):
                return  # Inspect the durable boundary without spending another execution turn.
            if count >= maximum:
                denied = "tool_call_budget_exhausted"
            elif reason in _TOOL_STOP_MESSAGES and name not in {
                "task_evidence",
                "task_plan_read",
                "request_input",
            }:
                denied = reason
            if denied:
                if reason != denied:
                    metadata["tool_call_limit"] = {"reason": denied, "used_tool_calls": count}
                    run.add_event(
                        "runtime.tool.stopped", _TOOL_STOP_MESSAGES[denied], {"reason": denied}
                    )
                return
            metadata["tool_invocation_count"] = count + 1

        binding = self.update(run_id, admit, generation=generation, skip_unchanged=True)
        if denied:
            raise XiaoxBindingError(denied, _TOOL_STOP_MESSAGES[denied])
        return binding

    def observe_tool_result(
        self,
        run_id: str,
        name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        *,
        generation: int,
    ) -> None:
        """Record authorized results after dispatch and bound repeated observations."""
        if (
            name == "request_input"
            or result.get("reconciliation_required")
            or result.get("status") == "unknown"
        ):
            return
        polling = name in {"task_evidence", "task_plan_read"} or (
            result.get("in_progress")
            or result.get("pending_approval")
            or result.get("needs_user_input")
            or result.get("status") in {"claimed", "running", "waiting_user", "waiting_approval"}
        )
        observation = _tool_observation(name, result)
        from app.domain.autonomy.computer_use_policy import desktop_progress

        screen = desktop_progress(result) if name in {"execute_action", "execute_read"} else ""
        outcome = canonical_digest(["screen", screen] if screen else [name, observation])
        # Goal routing is checked by claim_call; changing it is not business progress.
        record = build_observation_record(
            name,
            {key: value for key, value in arguments.items() if key != "goal_node_id"},
            result,
            observation,
        )

        def observe(run: AgentRun, metadata: dict[str, Any]) -> None:
            from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

            answers = canonical_digest(goal_answers(run))
            history = list(metadata.get("tool_observation_history") or [])
            stalled = int(metadata.get("tool_observation_stalled") or 0)
            no_business_progress = int(metadata.get("tool_no_business_progress") or 0)
            if metadata.get("tool_observation_answers", answers) != answers:
                history = []
                metadata["tool_observation_seen"] = []
                stalled = 0
                no_business_progress = 0
            if polling:
                # New async work or a changed receipt is progress; identical polls are not.
                call = (metadata.get("calls") or {}).get(arguments.get("call_id")) or {}
                key = str(call.get("child_task_id") or result.get("task_id") or "")
                observations = metadata.setdefault("tool_receipt_observations", {})
                receipt_digest = canonical_digest(_tool_observation("execute_action", result))
                if key and observations.get(key) != receipt_digest:
                    observations[key] = receipt_digest
                    history = []
                    metadata["tool_observation_seen"] = []
                    stalled = 0
                    if result.get("verified") is True and result.get("status") == "completed":
                        no_business_progress = 0
                metadata.update(
                    tool_no_business_progress=no_business_progress,
                    tool_observation_history=history,
                    tool_observation_answers=answers,
                    tool_observation_stalled=stalled,
                )
                return
            history = (history + [record])[-_TOOL_OBSERVATION_WINDOW:]
            stop_msg = _TOOL_STOP_MESSAGES["tool_loop_detected"]
            if pattern := ToolStuckDetector(events_from_history(history)).detect():
                record_loop_stop(run, metadata, history, {"signal": pattern}, stop_msg)
                return
            seen = list(metadata.get("tool_observation_seen") or [])
            stalled = stalled + 1 if outcome in seen else 0
            execution = name in {"execute_action", "execute_read"}
            verified = (
                execution
                and result.get("success") is True
                and (result.get("verified") is True or result.get("contract_checked") is True)
                and result.get("status") == "completed"
            )
            if (verified or screen) and outcome not in seen:
                no_business_progress = 0
            elif execution or name in {"capability_search", "capability_describe"}:
                # A matching describe + verified replay is one stalled attempt.
                # Both calls still count against the budget and loop detector.
                prior = history[-2] if len(history) > 1 and isinstance(history[-2], dict) else {}
                observation = prior.get("observation")
                described = observation.get("capability") if isinstance(observation, dict) else None
                if not (
                    verified and isinstance(described, dict)
                    and (prior.get("action") or {}).get("tool") == "capability_describe"
                    and described.get("schema_digest")
                    and all(
                        described.get(k) == arguments.get(k) for k in ("tool_id", "action", "schema_digest")
                    )
                ):
                    no_business_progress += 1
            if outcome not in seen:
                seen.append(outcome)
            metadata.update(
                tool_observation_history=history,
                tool_observation_answers=answers,
                tool_observation_seen=seen[-_TOOL_OBSERVATION_SEEN:],
                tool_no_business_progress=no_business_progress,
                tool_observation_stalled=stalled,
            )
            # Three unrelated lookups can discover separate contracts for one
            # report. New contracts are useful for planning, never business progress.
            def contracts(entry):
                return {
                    spec["schema_digest"] for spec in entry["observation"].get("capabilities", [])
                    if isinstance(spec, dict) and isinstance(spec.get("schema_digest"), str)
                    and spec["schema_digest"]
                }

            search_stalled = (
                run.metadata.get(INTERACTIVE_BUDGET_KEY) is not None and len(history) >= 3
                and all(isinstance(h, dict) and h.get("action", {}).get("tool") == "capability_search"
                        for h in history[-3:])
                and not contracts(record).difference(contracts(history[-2]), contracts(history[-3]))
            )
            if search_stalled or no_business_progress >= _MAX_NO_BUSINESS_PROGRESS:
                record_loop_stop(
                    run, metadata, history,
                    {
                        "signal": "no_progress",
                        "consecutive_without_business_progress": no_business_progress,
                    },
                    stop_msg,
                )
            elif stalled >= _TOOL_NO_PROGRESS_REPETITIONS:
                record_loop_stop(run, metadata, history, {"signal": "no_progress"}, stop_msg)

        # Unchanged polls keep admission accounting and the generation fence.
        self.update(
            run_id, observe, generation=generation, check_budget=False, skip_unchanged=True
        )

    @contextmanager
    def scope(self, token: str, audience: str = "mcp") -> Iterator[XiaoxBinding]:
        """Rebuild request context for every callback, including reused HTTP connections."""
        from app.domain.aiopen.principal import ScreenPrincipal
        from app.http.request_context import reset_current_http_request, set_current_http_request
        from app.infrastructure.aiopen.principal_context import screen_principal_scope
        from app.infrastructure.auth.agent_mod_scope import agent_mod_execution_scope
        from app.infrastructure.llm.model_admission import model_rate_limit_scope
        from app.infrastructure.request_context import reset_current_request, set_current_request
        from app.infrastructure.tenant_scope import (
            owned_tenant_id,
            owned_tenant_scope,
            tenant_scope,
        )
        from app.request_active_mod_ctx import (
            reset_request_active_mod_id,
            set_request_active_mod_id,
        )

        binding = self.authenticate(token, audience)
        context = binding.context
        tenant = str(context.get("tenant_id") or "")
        if not (tenant.isdigit() and int(tenant) > 0) and owned_tenant_id() is not None:
            raise XiaoxBindingError("scope_conflict", "无租户运行不能继承其他企业上下文")
        with ExitStack() as stack:
            stack.callback(reset_current_http_request, set_current_http_request(None))
            stack.callback(reset_current_request, set_current_request(None))
            stack.callback(reset_request_active_mod_id, set_request_active_mod_id(""))
            stack.enter_context(agent_mod_execution_scope(context.get("_mod_authorization")))
            stack.enter_context(
                owned_tenant_scope(int(tenant))
                if tenant.isdigit() and int(tenant) > 0
                else tenant_scope(None)
            )
            stack.enter_context(
                screen_principal_scope(ScreenPrincipal.from_ids(binding.run.user_id, tenant))
            )
            stack.enter_context(
                model_rate_limit_scope({**context, "tenant_id": tenant or "unscoped"})
            )
            yield binding

    def record_thread(
        self, run_id: str, thread_id: str, *, generation: int | None = None
    ) -> XiaoxBinding:
        if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 256:
            raise XiaoxBindingError("invalid_thread", "Xiaox 会话标识无效")

        def record(run: AgentRun, metadata: dict[str, Any]) -> None:
            if metadata.get("thread_id") not in (None, "", thread_id):
                raise XiaoxBindingError("binding_conflict", "任务已绑定到另一 Xiaox 会话")
            metadata["thread_id"] = thread_id

        return self.update(run_id, record, generation=generation)

    def record_runtime_event(
        self,
        run_id: str,
        event: dict[str, Any],
        *,
        generation: int,
        host_attempt: int,
    ) -> RunEvent | None:
        """Return the committed original event, never a second feedback identity."""
        from app.infrastructure.xiaox.lifecycle import RuntimeEventUnchanged, reduce_runtime_event

        event_id = ""

        def record(run: AgentRun, metadata: dict[str, Any]) -> None:
            nonlocal event_id
            event_id = reduce_runtime_event(
                run, metadata, event, generation=generation, host_attempt=host_attempt
            ).event_id

        try:
            committed = self.update(run_id, record, generation=generation)
        except RuntimeEventUnchanged:
            return None
        for row in reversed(committed.run.events):
            if row.event_id == event_id:
                return row
        raise XiaoxBindingError("runtime_persistence_uncertain", "运行事件提交后无法读回原件")

    def begin_runtime_attempt(
        self,
        run_id: str,
        *,
        generation: int,
        host_attempt: int,
        admit: Callable[[AgentRun, dict[str, Any]], None] | None = None,
    ) -> None:
        from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt
        from app.infrastructure.xiaox.queued_runtime import bind_worker_feedback_window

        def begin(run: AgentRun, metadata: dict[str, Any]) -> None:
            begin_runtime_attempt(run, metadata, generation=generation, host_attempt=host_attempt)
            if admit is not None:
                admit(run, metadata)
            bind_worker_feedback_window(self.repository, metadata, generation, host_attempt)

        self.update(run_id, begin, generation=generation)

    def revise_hierarchy(
        self,
        run_id: str,
        proposal: dict[str, Any],
        *,
        generation: int,
        validator: Callable[[XiaoxBinding, dict[str, Any]], None] | None = None,
    ) -> XiaoxBinding:
        from app.infrastructure.xiaox.plan_migrations import apply_plan_revision

        return cast(
            "XiaoxBinding",
            apply_plan_revision(self, run_id, proposal, generation=generation, validator=validator),
        )

    def claim_call(
        self,
        run_id: str,
        call_id: str,
        *,
        tool_id: str,
        action: str,
        params: dict[str, Any],
        read_only: bool,
        generation: int,
        cost_units: int = 0,
        isolated_artifact: bool = False,
        parallel_read: bool = False,
        goal_node_id: str = "",
        schema_digest: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        from app.infrastructure.xiaox.lifecycle import claim_call_in_store

        return claim_call_in_store(
            self,
            run_id,
            call_id,
            tool_id=tool_id,
            action=action,
            params=params,
            read_only=read_only,
            generation=generation,
            cost_units=cost_units,
            isolated_artifact=isolated_artifact,
            parallel_read=parallel_read,
            goal_node_id=goal_node_id,
            schema_digest=schema_digest,
        )

    def record_call(
        self,
        run_id: str,
        call_id: str,
        *,
        child_run_id: str = "",
        receipt: dict[str, Any] | None = None,
    ) -> XiaoxBinding:
        from app.infrastructure.xiaox.qualification import apply_record_call

        binding = self.update(
            run_id,
            lambda run, metadata: apply_record_call(
                self, run, metadata, call_id, child_run_id=child_run_id, receipt=receipt
            ),
            skip_unchanged=True,
        )
        if binding is not None and (receipt is not None or child_run_id):
            from app.infrastructure.xiaox.receipts import sync_child_artifacts

            calls = binding.run.metadata[_KEY].get("calls") or {}
            observed = calls.get(call_id) or {}
            original_child = observed.get("child_run_id") or child_run_id
            # Only receipts with artifact candidates trigger the fresh CAS.
            if original_child and any(
                row.get("child_run_id") == original_child
                and (row.get("receipt") or {}).get("artifacts")
                for row in calls.values()
            ):
                sync_child_artifacts(self, run_id, original_child)
        return binding

    def receipt_snapshot(self, run_id: str) -> list[dict[str, Any]]:
        from app.domain.task_lifecycle.subtask_contract import schema_check_scope
        from app.infrastructure.xiaox.receipts import refresh_receipt_snapshot

        with schema_check_scope():
            return refresh_receipt_snapshot(self, run_id)

    def close(
        self,
        run_id: str,
        reason: str = "cancelled",
        *,
        generation: int | None = None,
        release_coordinator: bool = True,
    ) -> XiaoxBinding:
        def revoke(run: AgentRun, metadata: dict[str, Any]) -> None:
            if generation is not None and metadata.get("generation") != generation:
                return
            metadata.update(
                revoked=True,
                coordinator_active=False
                if release_coordinator
                else bool(metadata.get("coordinator_active")),
                token_hashes={},
                close_reason=reason,
                closed_at=utc_now_iso(),
            )

        return self.update(run_id, revoke)
