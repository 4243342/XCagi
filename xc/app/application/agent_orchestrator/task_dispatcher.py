"""Concurrent background dispatcher for durable Agent task executions."""

from __future__ import annotations

import contextvars
import importlib
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from itertools import islice
from typing import Callable

from sqlalchemy.exc import InterfaceError as SQLAlchemyInterfaceError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import utc_now_iso
from app.application.agent_orchestrator.run_repository import (
    AgentRunRepository,
    get_agent_run_repository,
)
from app.application.agent_orchestrator.task_execution_models import (
    cross_module_queue_outcome,
    dispatched_run_state,
    same_execution_run,
    xiaox_queue_outcome,
)
from app.application.agent_orchestrator.task_execution_repository import (
    AgentTaskExecution,
    TaskExecutionRepository,
    get_task_execution_repository,
)
from app.application.agent_orchestrator.worker_repository import assert_shared_task_storage
from app.utils.operational_errors import BOUNDARY_ERRORS, INFRA_TRANSIENT, RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_DRIVER_ERRORS = (SQLAlchemyTimeoutError, SQLAlchemyInterfaceError)
_HEARTBEAT_ERRORS = INFRA_TRANSIENT + _DRIVER_ERRORS
_DISPATCH_CYCLE_ERRORS = RECOVERABLE_ERRORS + _DRIVER_ERRORS
_open_effect: contextvars.ContextVar[tuple[TaskExecutionRepository, str, str, int] | None] = (
    contextvars.ContextVar("task_open_effect", default=None)
)


def current_worker_execution_repository() -> TaskExecutionRepository | None:
    """Read the queue captured by the dispatcher, never caller-supplied runtime fields."""
    claim = _open_effect.get()
    return claim[0] if claim is not None else None


def note_open_effect(run_id: str, effect_id: str) -> None:
    """Record a side effect only while a worker is inside a real tool call."""
    from app.application.agent_orchestrator.business_write_guard import capture_worker_claim

    worker = capture_worker_claim()
    claim = _open_effect.get()
    if claim is None and worker is not None:
        from app.application.agent_orchestrator.task_execution_sql_repository import (
            SQLAlchemyTaskExecutionRepository,
        )

        # Spawn restores only the server-captured HOST claim, never a caller's
        # runtime fields or the independently routed Mod business database.
        claim = (
            SQLAlchemyTaskExecutionRepository(auto_create=False),
            worker[0],
            worker[1],
            worker[2],
        )
    if claim is None:
        return
    repo, claimed_run_id, owner_id, execution_count = claim
    marker = getattr(repo, "mark_open_effect", None)
    if marker is not None:
        effect = effect_id if run_id == claimed_run_id else f"child:{run_id}:{effect_id}"
        if (
            marker(claimed_run_id, effect, owner_id=owner_id, execution_count=execution_count)
            is False
        ):
            from app.application.agent_orchestrator.worker_repository import WorkerLeaseLost

            raise WorkerLeaseLost("worker lease expired before opening a side effect")


@dataclass
class _ActiveWorker:
    execution: AgentTaskExecution
    owner_id: str
    thread: threading.Thread
    next_heartbeat_at: float


@dataclass
class _RecoveryObserver:
    """Process-local scan health; business recovery stays in the SQL ledger."""

    thread: threading.Thread | None = None
    started_at: float = 0.0
    finished_at: float = float("-inf")
    outcome: str = "pending"
    error_type: str = ""


def _configured_worker_count() -> int:
    raw = os.environ.get("XCAGI_AGENT_TASK_WORKERS", "4").strip()
    try:
        return max(1, min(16, int(raw)))
    except ValueError:
        return 4


_HANDOFF_RETRY_SECONDS = 30.0


class AgentTaskDispatcher:
    def __init__(
        self,
        *,
        execution_repository: TaskExecutionRepository | None = None,
        run_repository: AgentRunRepository | None = None,
        max_workers: int | None = None,
        poll_seconds: float = 0.2,
        lease_seconds: float = 15.0,
        heartbeat_seconds: float = 4.0,
        recovery_timeout_seconds: float = 30.0,
        orchestrator_factory: Callable[[AgentRunRepository], AgentOrchestrator] | None = None,
    ) -> None:
        self._execution_repo = execution_repository or get_task_execution_repository()
        self._run_repo = run_repository or get_agent_run_repository()
        assert_shared_task_storage(self._run_repo, self._execution_repo)
        self._max_workers = max(1, int(max_workers or _configured_worker_count()))
        self._poll_seconds = max(0.02, float(poll_seconds))
        self._lease_seconds = max(3.0, float(lease_seconds))
        self._heartbeat_seconds = min(
            max(0.5, float(heartbeat_seconds)),
            self._lease_seconds / 2,
        )
        self._recovery_timeout_seconds = max(0.01, min(120.0, float(recovery_timeout_seconds)))
        self._orchestrator_factory = orchestrator_factory or (
            lambda repository: AgentOrchestrator(repository=repository)
        )
        self._instance_id = f"task-dispatcher-{uuid.uuid4().hex}"
        self._active: dict[str, _ActiveWorker] = {}
        self._retired: dict[tuple[str, str, int], _ActiveWorker] = {}
        self._active_lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._coordinator: threading.Thread | None = None
        self._restart_requested = False
        self._outcome_workers: dict[str, _RecoveryObserver] = {}
        self._deferred_handoffs: dict[str, str] = {}
        self._startup_handoff_cutoff: str | None = None
        self._recovery_reads: dict[tuple[str, str], threading.Thread] = {}
        self._xiaox_resume_cursor: dict[str, str] = {}
        self._chat_delivery_cursor: dict[str, str] = {}
        self._diagnostic_worker: threading.Thread | None = None
        self._last_diagnostic_scan = float("-inf")
        self._diagnostic_cursor: dict = {}
        self._diagnostic_continue = False
        self._goal_verification_cursor: dict[str, str] = {}
        self._inventory_review_cursor: dict[str, str] = {}
        self._file_review_cursor: dict[str, str] = {}
        self._cron_failure_notice_cursor: dict[str, str] = {}
        self._purchase_notice_cursor: dict[str, str] = {}
        self._owner_reply_cursor: dict[str, str] = {}
        self._input_deadline_cursor: dict[str, str] = {}
        self._cancel_propagation_cursor: dict[str, str] = {}
        self._feedback_status: dict[str, object] = {}
        self._feedback_started_at = 0.0
        self._feedback_completed_at = 0.0
        self._recovery_learning_cursor: dict[str, str] = {}
        self._billing_refund_cursor: dict[str, str] = {}
        self._terminal_memory_cursor: dict[str, str] = {}
        self._selection_learning_cursor: dict[str, str] = {}

    @property
    def instance_id(self) -> str:
        return self._instance_id

    def start(self) -> None:
        with self._active_lock:
            if self._coordinator is not None and self._coordinator.is_alive():
                if self._stop.is_set():
                    self._restart_requested = True
                    self._wake.set()
                return
            self._restart_requested = False
            # Older observers retain their stopped event after a timed-out stop.
            self._stop = threading.Event()
            coordinator = threading.Thread(
                target=self._run_loop,
                name=f"{self._instance_id}-coordinator",
                daemon=True,
            )
            coordinator.start()
            self._coordinator = coordinator

    def stop(self, *, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._active_lock:
            self._restart_requested = False
            self._stop.set()
            self._wake.set()
            coordinator = self._coordinator
        if coordinator is not None:
            coordinator.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._active_lock:
            workers = [item.thread for item in (*self._active.values(), *self._retired.values())]
            workers.extend(
                item.thread for item in self._outcome_workers.values() if item.thread is not None
            )
            workers.extend(self._recovery_reads.values())
            if self._diagnostic_worker is not None:
                workers.append(self._diagnostic_worker)
        for worker in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            worker.join(timeout=remaining)

    def notify(self) -> None:
        self._wake.set()

    def snapshot(self) -> dict[str, object]:
        with self._active_lock:
            active = [
                {
                    "run_id": item.execution.run_id,
                    "task_id": item.execution.task_id,
                    "owner_id": item.owner_id,
                    "execution_count": item.execution.execution_count,
                }
                for item in (*self._active.values(), *self._retired.values())
            ]
            recovery = {
                name: {
                    "running": bool(item.thread and item.thread.is_alive()),
                    "outcome": item.outcome,
                    "deadline_exceeded": bool(
                        item.thread
                        and item.thread.is_alive()
                        and time.monotonic() - item.started_at >= self._recovery_timeout_seconds
                    ),
                    "error_type": item.error_type,
                    "elapsed_seconds": max(
                        0.0,
                        (time.monotonic() if item.outcome == "running" else item.finished_at)
                        - item.started_at,
                    ),
                }
                for name, item in self._outcome_workers.items()
            }
        return {
            "instance_id": self._instance_id,
            "max_workers": self._max_workers,
            "active_count": len(active),
            "active": active,
            "running": bool(
                self._coordinator and self._coordinator.is_alive() and not self._stop.is_set()
            ),
            "draining": self._stop.is_set() and bool(active),
            "recovery_observers": recovery,
            "recovery_readbacks": len(self._recovery_reads),
            "feedback": {
                **self._feedback_status,
                "started_at": self._feedback_started_at,
                "completed_at": self._feedback_completed_at,
                "worker_running": recovery.get("feedback", {}).get("running", False),
            },
        }

    def _run_loop(self) -> None:
        while True:
            # Serialize retirement with start/stop. A restart requested during
            # drain belongs to this coordinator, never to a second claim loop.
            with self._active_lock:
                if self._stop.is_set() and not self._active_count():
                    if not self._restart_requested:
                        self._coordinator = None
                        return
                    self._restart_requested = False
                    # Old observers must retain their cancelled event.
                    self._stop = threading.Event()
            try:
                if self._stop.is_set():
                    # Keep admitted workers alive until their execution completes.
                    self._prune_and_heartbeat()
                else:
                    self._dispatch_available()
            except _DISPATCH_CYCLE_ERRORS:
                # Database startup, migration, or a transient outage must not
                # escape the daemon thread as an unhandled exception.
                logger.exception("agent task dispatcher cycle failed; retrying")
                # Keep a small backoff even when storage fails before renewal.
                delay = max(0.02, self._renewal_budget(max(1.0, self._poll_seconds)))
            else:
                delay = self._renewal_budget(self._poll_seconds)
            if self._stop.is_set() and not self._active_count():
                continue
            self._wake.wait(timeout=delay)
            self._wake.clear()

    def _renewal_budget(self, delay: float) -> float:
        with self._active_lock:
            if not self._active:
                return delay
            due = min(worker.next_heartbeat_at for worker in self._active.values())
        return min(delay, max(0.0, due - time.monotonic()))

    def _dispatch_available(self) -> None:
        assert_shared_task_storage(self._run_repo, self._execution_repo)
        self._prune_and_heartbeat()
        self._recover_outcomes()
        self._diagnose_runs()
        # Fast tasks can finish while this loop is admitting new work. Bound
        # each sweep even when slots refill immediately, so a sustained backlog
        # cannot monopolize the coordinator and delay other workers' renewals.
        for _ in range(self._max_workers):
            if self._stop.is_set() or self._active_count() >= self._max_workers:
                break
            # Earlier claims can become due while the next SQL preflight runs.
            # Renew before spending another claim's latency on the same sweep.
            if self._renewal_budget(self._poll_seconds) == 0:
                self._prune_and_heartbeat()
            assert_shared_task_storage(self._run_repo, self._execution_repo)
            owner_id = f"{self._instance_id}:{uuid.uuid4().hex}"
            execution = self._execution_repo.claim(
                owner_id,
                lease_seconds=self._lease_seconds,
            )
            if execution is None:
                break
            worker = threading.Thread(
                target=self._execute_claim,
                args=(execution, owner_id),
                name=f"agent-task-{execution.run_id[-10:]}",
                daemon=True,
            )
            with self._active_lock:
                if self._stop.is_set():
                    # The claim remains fenced and recoverable; no worker ran.
                    break
                previous = self._active.get(execution.run_id)
                if previous is not None and previous.thread.is_alive():
                    # A reclaimed lease does not terminate the previous Python thread.
                    # Keep counting and joining it, but never renew its replaced claim.
                    key = (execution.run_id, previous.owner_id, previous.execution.execution_count)
                    self._retired[key] = previous
                self._active[execution.run_id] = _ActiveWorker(
                    execution=execution,
                    owner_id=owner_id,
                    thread=worker,
                    next_heartbeat_at=time.monotonic() + self._heartbeat_seconds,
                )
                try:
                    # Publish and start under the same lock so stop() never
                    # observes a registered but unstarted thread.
                    worker.start()
                except (RuntimeError, OSError):
                    self._active.pop(execution.run_id, None)
                    # Leave the original lease to the existing recovery policy.
                    logger.exception("agent task worker could not start for %s", execution.run_id)
                    break
        else:
            if not self._stop.is_set() and self._active_count() < self._max_workers:
                # Continue without the idle polling delay after a full sweep.
                self._wake.set()

    def _diagnose_runs(self) -> None:
        """Observe independently; a slow support service cannot delay heartbeats or QC."""
        now = time.monotonic()
        if (
            self._stop.is_set()
            or (self._diagnostic_worker is not None and self._diagnostic_worker.is_alive())
            or now - self._last_diagnostic_scan < (1.0 if self._diagnostic_continue else 30.0)
        ):
            return
        self._last_diagnostic_scan = now
        stopped = self._stop
        try:

            def observe() -> None:
                before = self._diagnostic_cursor.get("after")
                progressed = False
                try:
                    if stopped.is_set():
                        return
                    from app.application.agent_orchestrator.run_diagnostics import (
                        scan_agent_diagnostics,
                    )

                    # A cold import or import-lock wait belongs to this observer.
                    # Completing it after stop never revives the old scan.
                    if stopped.is_set():
                        return
                    scan_agent_diagnostics(
                        repository=self._run_repo,
                        cursor=self._diagnostic_cursor,
                        stopped=stopped.is_set,
                    )
                    progressed = bool(
                        self._diagnostic_cursor and self._diagnostic_cursor.get("after") != before
                    )
                except BOUNDARY_ERRORS as exc:
                    logger.warning(
                        "agent diagnostic observer remains pending (%s)", type(exc).__name__
                    )
                    try:
                        from app.infrastructure.observability.metrics import observe_diagnostic_scan

                        observe_diagnostic_scan(outcome="error")
                    except BOUNDARY_ERRORS:
                        logger.warning("agent diagnostic observer metric unavailable")
                finally:
                    # Continue a bounded unfinished sweep promptly. Idle/error
                    # retries wait from completion, not from a slow scan's start.
                    self._diagnostic_continue = progressed
                    self._last_diagnostic_scan = time.monotonic()

            self._diagnostic_worker = threading.Thread(
                target=observe,
                name=f"{self._instance_id}-diagnostics",
                daemon=True,
            )
            self._diagnostic_worker.start()
        except BOUNDARY_ERRORS as exc:
            # Optional observer startup is an isolation boundary. In particular,
            # thread exhaustion must not kill the business coordinator/leases.
            self._diagnostic_worker = None
            self._diagnostic_continue = False
            logger.warning("agent diagnostic observer unavailable (%s)", type(exc).__name__)
            try:
                from app.infrastructure.observability.metrics import observe_diagnostic_scan

                observe_diagnostic_scan(outcome="error")
            except BOUNDARY_ERRORS:
                logger.warning("agent diagnostic startup metric unavailable")

    def _recover_outcomes(self) -> None:
        """Isolate existing recovery, feedback and telemetry in the same dispatcher.

        One bounded worker per kind prevents a stuck readback from starving other
        recovery paths or leases. Never abandon/replace a live thread: its original
        SQL observation token still owns any outstanding reconciliation.
        """
        if self._stop.is_set():
            return
        scans = (
            (
                "cancel_propagation",
                "app.application.agent_orchestrator.run_lifecycle",
                "reconcile_cancelled_subtasks",
                self._cancel_propagation_cursor,
            ),
            (
                "goal_verification",
                "app.application.agent_runtime.goal_verification_task",
                "enqueue_pending_goal_verifications",
                self._goal_verification_cursor,
            ),
            (
                "verification",
                "app.application.agent_orchestrator.verification_recovery",
                "reconcile_pending_verifications",
                None,
            ),
            (
                "recovery_learning",
                "app.application.agent_orchestrator.recovery_learning",
                "reconcile_recovery_learning",
                self._recovery_learning_cursor,
            ),
            (
                "billing_refund",
                "app.application.agent_orchestrator.run_usage",
                "reconcile_pending_tool_refunds",
                self._billing_refund_cursor,
            ),
            (
                "terminal_memory",
                "app.application.agent_orchestrator.run_knowledge",
                "reconcile_unavailable_terminal_memory",
                self._terminal_memory_cursor,
            ),
            (
                "selection_learning",
                "app.application.agent_orchestrator.plan_selection_feedback",
                "reconcile_selection_learning",
                self._selection_learning_cursor,
            ),
            (
                "outcome",
                "app.application.enterprise_cognition.outcomes",
                "reconcile_pending_outcomes",
                None,
            ),
            (
                "continuation",
                "app.infrastructure.xiaox.receipt_projection",
                "resume_ready_xiaox_runs",
                self._xiaox_resume_cursor,
            ),
            (
                "delivery",
                "app.application.ai_chat.queued_chat_delivery",
                "reconcile_pending_chat_replies",
                self._chat_delivery_cursor,
            ),
            (
                "inventory_review",
                "app.application.employee_runtime.inventory_review",
                "replay_inventory_reviews",
                self._inventory_review_cursor,
            ),
            ("feedback", None, "_recover_feedback", None),
            (
                "telemetry",
                "app.infrastructure.llm.trace_store",
                "maintain_trace_delivery",
                None,
            ),
        )
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )

        if isinstance(self._run_repo, SQLAlchemyAgentRunRepository):
            scans += (
                (
                    "file_review",
                    "app.application.employee_runtime.file_review",
                    "replay_file_reviews",
                    self._file_review_cursor,
                ),
                (
                    "cron_failure_notice",
                    "app.application.employee_runtime.scheduler_failure_notice",
                    "reconcile_cron_failure_notices",
                    self._cron_failure_notice_cursor,
                ),
                (
                    "purchase_notification",
                    "app.application.agent_orchestrator.purchase_recovery",
                    "reconcile_purchase_notifications",
                    self._purchase_notice_cursor,
                ),
                (
                    "input_deadline",
                    "app.application.agent_orchestrator.clarification_deadlines",
                    "reconcile_input_deadlines",
                    self._input_deadline_cursor,
                ),
                (
                    "owner_reply",
                    "app.application.agent_orchestrator.kellai_reply_observer",
                    "reconcile_owner_replies",
                    self._owner_reply_cursor,
                ),
            )
        with self._active_lock:
            if self._deferred_handoffs or self._startup_handoff_cutoff is not None:
                scans += (("handoff", None, "_retry_deferred_handoffs", None),)
            for kind, module, function, cursor in scans:
                observer = self._outcome_workers.setdefault(kind, _RecoveryObserver())
                if (
                    self._stop.is_set()
                    or observer.thread is not None
                    and observer.thread.is_alive()
                    or time.monotonic() - observer.finished_at
                    < (_HANDOFF_RETRY_SECONDS if kind == "handoff" else 30.0)
                ):
                    continue
                observer.started_at = time.monotonic()
                observer.outcome, observer.error_type = "running", ""
                observer.thread = threading.Thread(
                    target=self._recover_outcome,
                    args=(kind, module, function, cursor, observer, self._stop),
                    name=f"{self._instance_id}-recover-{kind}",
                    daemon=True,
                )
                try:
                    observer.thread.start()
                except BOUNDARY_ERRORS as exc:
                    observer.thread = None
                    observer.finished_at = time.monotonic()
                    observer.outcome, observer.error_type = "error", type(exc).__name__
                    logger.warning(
                        "agent recovery observer %s could not start (%s)", kind, type(exc).__name__
                    )

    def remember_deferred_handoffs(self, pending: dict[str, str]) -> None:
        with self._active_lock:
            self._deferred_handoffs.update(pending)
            self._outcome_workers.setdefault(
                "handoff", _RecoveryObserver(finished_at=time.monotonic())
            )

    def remember_startup_handoff_retry(self, cutoff: str) -> None:
        """Keep the original startup boundary until its missed handoffs are observed."""
        with self._active_lock:
            if self._startup_handoff_cutoff is None:
                self._startup_handoff_cutoff = cutoff

    def _retry_deferred_handoffs(
        self, *, repository: AgentRunRepository, stopped: Callable[[], bool]
    ) -> None:
        from app.application.agent_orchestrator.stale_run_reconciler import (
            collect_startup_handoff_witnesses,
            reconcile_stale_running_runs,
        )

        with self._active_lock:
            cutoff = self._startup_handoff_cutoff
        if cutoff is not None and not stopped():
            observed = collect_startup_handoff_witnesses(
                repository=repository, cutoff=cutoff, stopped=stopped
            )
            with self._active_lock:
                if not stopped() and self._startup_handoff_cutoff == cutoff:
                    for run_id, witness in observed.items():
                        self._deferred_handoffs.setdefault(run_id, witness)
                    self._startup_handoff_cutoff = None
        with self._active_lock:
            batch = list(islice(self._deferred_handoffs.items(), 8))
        for run_id, witness in batch:
            if stopped():
                break
            with self._active_lock:
                if self._deferred_handoffs.get(run_id) != witness:
                    continue
                # Rotate before the DB read so an outage on one row cannot monopolize a batch.
                del self._deferred_handoffs[run_id]
                self._deferred_handoffs[run_id] = witness
            pending: dict[str, str] = {}
            reconcile_stale_running_runs(
                repository=repository,
                retry_handoff=(run_id, witness),
                deferred_handoffs=pending,
                stopped=stopped,
            )
            with self._active_lock:
                if not stopped() and not pending and self._deferred_handoffs.get(run_id) == witness:
                    del self._deferred_handoffs[run_id]

    def _recover_outcome(
        self,
        kind: str,
        module: str | None,
        function: str,
        cursor: dict[str, str] | None,
        observer: _RecoveryObserver,
        stopped: threading.Event,
    ) -> None:
        outcome, error_type = "stopped", ""
        deadline = observer.started_at + self._recovery_timeout_seconds

        def cancelled() -> bool:
            return stopped.is_set() or time.monotonic() >= deadline

        try:
            if not cancelled():
                # Import failures belong to this observer, not its peers or the
                # business coordinator. These are fixed host modules, not input.
                callback = getattr(
                    self if module is None else importlib.import_module(module), function
                )
                if cancelled():
                    return
                kwargs: dict[str, object] = {} if cursor is None else {"cursor": cursor}
                if kind in {"verification", "outcome"}:
                    kwargs["submit"] = lambda run_id, operation: self._submit_recovery_read(
                        kind, run_id, operation, stopped
                    )
                if kind == "telemetry":
                    callback()
                elif kind == "feedback":
                    callback(stopped=cancelled)
                else:
                    callback(repository=self._run_repo, stopped=cancelled, **kwargs)
                outcome = "stopped" if stopped.is_set() else "ok"
        except BOUNDARY_ERRORS as exc:
            # Observer isolation only: do not classify a programming defect as
            # permission to retry a model/tool or change a business task state.
            outcome, error_type = "error", type(exc).__name__
            logger.warning("agent recovery observer %s remains pending (%s)", kind, error_type)
        finally:
            with self._active_lock:
                observer.finished_at = time.monotonic()
                if not stopped.is_set() and observer.finished_at >= deadline and outcome != "error":
                    outcome = "timeout"
                observer.outcome, observer.error_type = outcome, error_type
            try:
                from app.infrastructure.observability.metrics import observe_recovery_scan

                observe_recovery_scan(
                    kind=kind,
                    outcome=outcome,
                    duration_ms=(observer.finished_at - observer.started_at) * 1000,
                )
            except BOUNDARY_ERRORS:
                logger.warning("agent recovery observer metric unavailable")
            self._wake.set()

    def _submit_recovery_read(
        self,
        kind: str,
        run_id: str,
        operation: Callable[[], object],
        stopped: threading.Event,
    ) -> bool:
        """Bound readback concurrency inside this dispatcher, using original SQL claims.

        A live thread keeps its slot even if the readback stalls. The local map
        records only thread lifetime; the original run/queue CAS and observation
        lease still decide whether a result may be accepted across processes.
        """
        key = (kind, run_id)

        def read() -> None:
            try:
                if not stopped.is_set():
                    operation()
            except BOUNDARY_ERRORS as exc:
                logger.warning(
                    "agent %s original readback remains pending (%s)", kind, type(exc).__name__
                )
            finally:
                with self._active_lock:
                    self._recovery_reads.pop(key, None)
                self._wake.set()

        with self._active_lock:
            if (
                stopped.is_set()
                or key in self._recovery_reads
                or sum(label == kind for label, _ in self._recovery_reads)
                >= max(2, min(self._max_workers, 4))
            ):
                return False
            worker = threading.Thread(
                target=read, name=f"{self._instance_id}-read-{kind}", daemon=True
            )
            self._recovery_reads[key] = worker
            try:
                worker.start()
            except BOUNDARY_ERRORS as exc:
                self._recovery_reads.pop(key, None)
                logger.warning(
                    "agent %s readback worker unavailable (%s)", kind, type(exc).__name__
                )
                return False
        return True

    def _recover_feedback(self, *, stopped: Callable[[], bool] | None = None) -> None:
        """Use the existing observer cadence for durable feedback and discovery."""
        stopped = self._stop.is_set if stopped is None else stopped
        if stopped():
            return
        self._feedback_started_at = time.time()
        status: dict[str, object] = {}
        try:
            from app.application.agent_orchestrator.observation_contract import (
                reconcile_pending_observations,
            )

            if stopped():
                return
            status["observations"] = reconcile_pending_observations(
                repository=self._run_repo, stopped=stopped
            )
        except RECOVERABLE_ERRORS as exc:
            status["observations"] = {"status": "error", "error": type(exc).__name__}
            logger.warning("observation feedback remains pending (%s)", type(exc).__name__)
        if stopped():
            self._feedback_status = status
            return
        try:
            from app.application.neuro_learning import maybe_trigger_online_learner

            if stopped():
                return
            learning = maybe_trigger_online_learner()
            learning_status: dict[str, object] = {
                name: learning[name]
                for name in (
                    "status",
                    "reason",
                    "updated",
                    "backlog",
                    "window_size",
                    "error",
                    "verified_samples",
                    "blocked_missing_routing_decision",
                    "blocked_independent_result_unavailable",
                    "unverified_observations",
                )
                if name in learning
            }
            scope_issues = sorted(
                {
                    str(scope.get("reason") or "consumer_error")
                    for scope in learning.get("scopes", [])
                    if isinstance(scope, dict)
                    and (
                        scope.get("error")
                        or scope.get("reason")
                        in {
                            "torch_unavailable",
                            "baseline_policy_unavailable",
                            "missing_policy_scope",
                            "candidate_update_failed",
                            "consumer_error",
                            "empty_window",
                            "policy_release_authorization_unavailable",
                        }
                    )
                }
            )
            if scope_issues:
                learning_status["scope_issues"] = scope_issues
            status["learning"] = learning_status
        except RECOVERABLE_ERRORS as exc:
            status["learning"] = {"status": "error", "error": type(exc).__name__}
            logger.warning("learning feedback remains pending (%s)", type(exc).__name__)
        try:
            from app.application.local_file_access.indexer import schedule_local_file_observations

            if stopped():
                self._feedback_status = status
                return
            status["files"] = schedule_local_file_observations()
        except RECOVERABLE_ERRORS as exc:
            status["files"] = {"status": "error", "error": type(exc).__name__}
            logger.warning("file observation discovery pending (%s)", type(exc).__name__)
        if stopped():
            self._feedback_status = status
            return
        try:
            from app.application.dataset_rag.auto_sync_scheduler import ensure_source_observer

            if stopped():
                return
            status["external"] = ensure_source_observer()
        except RECOVERABLE_ERRORS as exc:
            status["external"] = {"status": "error", "error": type(exc).__name__}
            logger.warning("external observation discovery pending (%s)", type(exc).__name__)
        try:
            from app.application.enterprise_cognition.projection import (
                register_enterprise_subscriptions,
            )
            from app.neuro_bus.bus import get_neuro_bus

            if stopped():
                self._feedback_status = status
                return
            bus = get_neuro_bus()
            if bus.is_running:
                status["sources"] = register_enterprise_subscriptions(bus)
                from app.application.local_file_access.indexer import (
                    register_file_observation_consumer,
                )

                if stopped():
                    self._feedback_status = status
                    return
                register_file_observation_consumer(bus)
        except RECOVERABLE_ERRORS as exc:
            status["source_error"] = type(exc).__name__
            logger.warning("observation source discovery pending (%s)", type(exc).__name__)
        self._feedback_status = status
        if stopped():
            return
        self._feedback_completed_at = time.time()
        try:
            from app.infrastructure.observability.genai_spans import get_tracer

            tracer = get_tracer()
            if tracer is not None:
                with tracer.start_as_current_span("agent.observation_feedback") as span:
                    span.set_attribute("xcagi.feedback.completed_at", self._feedback_completed_at)
                    for name in ("observations", "learning", "files", "external"):
                        component = status.get(name)
                        if isinstance(component, dict):
                            for metric in (
                                "pending",
                                "recovered",
                                "errors",
                                "backlog",
                                "processed",
                                "failed",
                                "blocked",
                                "deferred",
                                "queued",
                            ):
                                value = component.get(metric)
                                if isinstance(value, int) and not isinstance(value, bool):
                                    span.set_attribute(f"xcagi.feedback.{name}.{metric}", value)
        except BOUNDARY_ERRORS:
            logger.warning("feedback telemetry unavailable")

    def _active_count(self) -> int:
        with self._active_lock:
            return len(self._active) + len(self._retired)

    def _prune_and_heartbeat(self) -> None:
        now = time.monotonic()
        with self._active_lock:
            for key, worker in list(self._retired.items()):
                if not worker.thread.is_alive():
                    self._retired.pop(key, None)
            active = list(self._active.items())
        for run_id, item in active:
            if not item.thread.is_alive():
                with self._active_lock:
                    if self._active.get(run_id) is item:
                        self._active.pop(run_id, None)
                continue
            if now < item.next_heartbeat_at:
                continue
            next_heartbeat_at = time.monotonic() + self._heartbeat_seconds
            try:
                renewed = self._execution_repo.heartbeat(
                    run_id,
                    item.owner_id,
                    execution_count=item.execution.execution_count,
                    lease_seconds=self._lease_seconds,
                )
            except _HEARTBEAT_ERRORS:
                logger.warning("worker heartbeat unavailable for %s", run_id, exc_info=True)
                renewed = False
            if not renewed:
                # A locked row is skipped, never treated as a renewed or transferable lease.
                next_heartbeat_at = time.monotonic() + min(1.0, self._heartbeat_seconds / 2)
            with self._active_lock:
                if self._active.get(run_id) is item:
                    item.next_heartbeat_at = next_heartbeat_at

    def _execute_claim(self, execution: AgentTaskExecution, owner_id: str) -> None:
        from contextlib import nullcontext

        from app.application.agent_orchestrator.business_write_guard import worker_claim_scope
        from app.application.agent_orchestrator.cross_module_chain import (
            InjectedTransactionFault,
            cross_module_ready,
            execute_claimed_cross_module,
        )
        from app.application.agent_orchestrator.elt_checkpoint_recovery import (
            EltCheckpointWorkerExited,
        )
        from app.application.agent_orchestrator.run_sql_repository import (
            SQLAlchemyAgentRunRepository,
        )
        from app.application.agent_orchestrator.worker_repository import (
            ClaimedRunRepository,
            WorkerLeaseLost,
        )

        repository = self._run_repo
        if isinstance(repository, SQLAlchemyAgentRunRepository):
            repository = ClaimedRunRepository(repository, execution, owner_id)
        error_code = ""
        state = "failed"
        abandon = False
        xiaox_run = False
        effect_token = _open_effect.set(
            (self._execution_repo, execution.run_id, owner_id, execution.execution_count)
        )
        try:
            from app.infrastructure.xiaox.binding import has_legacy_runtime_binding
            from app.node_role import company_platform_host

            preview = self._run_repo.get(execution.run_id)
            if not same_execution_run(preview, execution):
                state, error_code = "unknown", "needs_verification"
                return
            if company_platform_host():
                from app.infrastructure.auth.agent_mod_scope import (
                    AgentModAuthorizationError,
                    _bound_actor,
                    company_control_session,
                )

                context = (preview.metadata.get("runtime_context") if preview else None) or {}
                try:
                    _bound_actor(context)
                except AgentModAuthorizationError:
                    state, error_code = "blocked", "desktop_host_required"
                    return
                if not company_control_session(context["_actor_authorization"]):
                    state, error_code = "blocked", "desktop_host_required"
                    return
            if preview is not None and has_legacy_runtime_binding(preview):
                # Never send an old runtime request to the generic step executor.
                # Preserve its signed output and ledger for explicit reconciliation.
                xiaox_run = True
                state, error_code = "unknown", "needs_verification"
                return
            orchestrator = self._orchestrator_factory(repository)
            if preview is not None and preview.metadata.get("runtime_type") == "xiaox":
                from app.infrastructure.xiaox.queued_runtime import execute_queued_runtime

                xiaox_run = True
                if not isinstance(self._run_repo, SQLAlchemyAgentRunRepository):
                    raise RuntimeError("queued Xiaox execution requires durable SQL storage")
                with worker_claim_scope(self._run_repo, execution, owner_id):
                    result = execute_queued_runtime(self._run_repo, execution, owner_id)
                state, error_code = xiaox_queue_outcome(result)
                return
            if preview is not None and cross_module_ready(preview):
                receipt = execute_claimed_cross_module(
                    orchestrator,
                    preview,
                    owner=owner_id,
                    execution=execution,
                    queue=self._execution_repo,
                    request_id=str(preview.metadata.get("approval_request_id") or ""),
                    finish=False,
                )
                state, error_code = cross_module_queue_outcome(preview, receipt)
                return
            scope = (
                worker_claim_scope(self._run_repo, execution, owner_id)
                if isinstance(self._run_repo, SQLAlchemyAgentRunRepository)
                else nullcontext()
            )
            with scope:
                run = orchestrator.execute_dispatched_run(
                    execution.run_id,
                    recovered=execution.recovery_count > 0,
                )
            if run is None:
                error_code = "worker_run_unavailable"
            else:
                state, error_code = dispatched_run_state(run)
        except EltCheckpointWorkerExited:
            abandon = True
            try:
                self._execution_repo.heartbeat(
                    execution.run_id,
                    owner_id,
                    execution_count=execution.execution_count,
                    lease_seconds=1.0,
                )
            except RECOVERABLE_ERRORS:
                logger.info("ELT worker claim will expire normally for %s", execution.run_id)
            logger.warning(
                "ELT checkpoint worker exited; leaving queue claim to expire for %s",
                execution.run_id,
            )
        except InjectedTransactionFault:
            abandon = True
            logger.warning("transaction fault abandoned lease for %s", execution.run_id)
        except WorkerLeaseLost:
            error_code = "worker_lease_lost"
            logger.info("worker stopped after lease loss for run %s", execution.run_id)
        except BOUNDARY_ERRORS:  # Includes timeout; settle the original run before the queue.
            logger.exception("agent task worker failed for run %s", execution.run_id)
            error_code = "needs_verification" if xiaox_run else "worker_execution_failed"
            if xiaox_run:
                state = "unknown"
            else:
                try:
                    lifecycle = self._execution_repo.lifecycle(execution.run_id)
                    failed_run = self._orchestrator_factory(repository).fail_dispatched_run(
                        execution.run_id, open_effects=bool(lifecycle.get("effects"))
                    )
                    if failed_run is not None:
                        state, code = dispatched_run_state(failed_run)
                        error_code = code or (error_code if state == "failed" else "")
                except WorkerLeaseLost:
                    abandon = True
                except BOUNDARY_ERRORS:
                    # Keep the lease recoverable when the durable projection failed.
                    abandon = True
                    logger.exception("agent task failure receipt could not be persisted")
        finally:
            _open_effect.reset(effect_token)
            try:
                if not abandon:
                    finished = self._finish_claim(execution, owner_id, state, error_code)
                    if finished is not None:
                        self._observe_settled(finished)
            finally:
                with self._active_lock:
                    self._retired.pop((execution.run_id, owner_id, execution.execution_count), None)
                    current = self._active.get(execution.run_id)
                    if current is not None and (
                        current.owner_id,
                        current.execution.execution_count,
                    ) == (owner_id, execution.execution_count):
                        self._active.pop(execution.run_id, None)
                self._wake.set()

    def _finish_claim(
        self, execution: AgentTaskExecution, owner_id: str, state: str, error_code: str
    ) -> AgentTaskExecution | None:
        # Retry only the fenced queue transition. A lost commit acknowledgement,
        # cancellation or replaced lease makes finish return None on the retry.
        for attempt in range(2):
            try:
                return self._execution_repo.finish(
                    execution.run_id,
                    owner_id,
                    state,
                    execution_count=execution.execution_count,
                    error_code=error_code,
                )
            except _HEARTBEAT_ERRORS as exc:
                logger.warning(
                    "queue settlement unavailable for %s (attempt %d, %s)",
                    execution.run_id,
                    attempt + 1,
                    type(exc).__name__,
                )
        # Leave the original lease for recovery against the durable run receipt.
        return None

    def _observe_settled(self, finished: AgentTaskExecution) -> None:
        """Never hold a business worker while evaluating an already committed receipt.

        Reuse the bounded readback slots. The periodic learning and outcome
        scans still discover the original SQL rows after saturation or stop.
        """

        def learn() -> None:
            from app.application.agent_orchestrator.recovery_learning import (
                observe_recovery_learning,
            )

            committed = self._run_repo.get(finished.run_id)
            if same_execution_run(committed, finished):
                observe_recovery_learning(self._run_repo, committed)

        def outcome() -> None:
            from app.application.enterprise_cognition.outcomes import recover_terminal_outcome

            recover_terminal_outcome(finished.run_id, repository=self._run_repo)

        def observe(kind: str, operation: Callable[[], None]) -> None:
            if self._coordinator is not None:
                self._submit_recovery_read(kind, finished.run_id, operation, self._stop)
                return
            # A single-claim caller owns the repository only until it returns.
            # There is no coordinator to drain background reads before disposal.
            try:
                operation()
            except BOUNDARY_ERRORS as exc:
                logger.warning("agent %s readback remains pending (%s)", kind, type(exc).__name__)

        observe("recovery_learning", learn)
        if finished.state == "succeeded":
            observe("outcome", outcome)


_dispatcher: AgentTaskDispatcher | None = None
_dispatcher_lock = threading.RLock()


def get_agent_task_dispatcher() -> AgentTaskDispatcher:
    global _dispatcher
    with _dispatcher_lock:
        if _dispatcher is None:
            _dispatcher = AgentTaskDispatcher()
        return _dispatcher


def reconcile_interrupted_runs(
    *,
    deferred_handoffs: dict[str, str] | None = None,
    on_failure: Callable[[], None] | None = None,
) -> int:
    """启动对账：收敛上一进程遗留的 running 任务（M15）。"""
    from app.application.agent_orchestrator.stale_run_reconciler import reconcile_stale_running_runs

    try:
        observed: dict[str, str] = {}
        result = reconcile_stale_running_runs(deferred_handoffs=observed)
        if deferred_handoffs is not None:
            deferred_handoffs.update(observed)
        return result
    except _DISPATCH_CYCLE_ERRORS as exc:
        logger.warning("agent run startup reconciliation skipped: %s", exc)
        if on_failure is not None:
            on_failure()
        return 0


def start_agent_task_dispatcher() -> AgentTaskDispatcher:
    from app.node_role import passive_node_enabled

    if passive_node_enabled():
        raise RuntimeError("a passive node cannot recover or dispatch host tasks")
    dispatcher = get_agent_task_dispatcher()
    # Business state stays in SQL. Startup rediscovers these exact snapshots after restart.
    pending: dict[str, str] = {}
    cutoff = utc_now_iso()
    reconciled = reconcile_interrupted_runs(
        deferred_handoffs=pending,
        on_failure=lambda: dispatcher.remember_startup_handoff_retry(cutoff),
    )
    if pending:
        dispatcher.remember_deferred_handoffs(pending)
    if reconciled:
        logger.info("agent run startup reconciliation converged %s run(s)", reconciled)
    dispatcher.start()
    return dispatcher


def stop_agent_task_dispatcher(*, timeout: float = 5.0) -> None:
    with _dispatcher_lock:
        dispatcher = _dispatcher
    if dispatcher is not None:
        dispatcher.stop(timeout=timeout)


def notify_agent_task_dispatcher() -> None:
    # Admission has already committed. Polling the durable queue remains
    # authoritative if the in-process wakeup is temporarily unavailable.
    try:
        get_agent_task_dispatcher().notify()
    except _DISPATCH_CYCLE_ERRORS:
        logger.warning("dispatcher wakeup unavailable after queue admission", exc_info=True)


def agent_feedback_status() -> dict[str, object]:
    with _dispatcher_lock:
        dispatcher = _dispatcher
    return dispatcher.snapshot() if dispatcher is not None else {"running": False, "feedback": {}}


def set_agent_task_dispatcher_for_tests(dispatcher: AgentTaskDispatcher | None) -> None:
    global _dispatcher
    with _dispatcher_lock:
        _dispatcher = dispatcher


__all__ = [
    "AgentTaskDispatcher",
    "get_agent_task_dispatcher",
    "notify_agent_task_dispatcher",
    "reconcile_interrupted_runs",
    "set_agent_task_dispatcher_for_tests",
    "start_agent_task_dispatcher",
    "stop_agent_task_dispatcher",
]
