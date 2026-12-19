from __future__ import annotations

from tests.test_application.test_xiaox_binding import (
    AgentRun,
    _binding_with_observed_time,
    binding_error,
    copy,
    pytest,
    trusted_actor,
)

@pytest.mark.parametrize("save_kind", ["save", "save_if_unchanged"])
@pytest.mark.parametrize("archive", ["move", "mixed", "foreign", "empty", "null", "marker"])
def test_historical_time_and_calls_remain_quarantined_across_sql_saves(
    trusted_actor, save_kind, archive
):
    from app.application.agent_runtime.verification_budget import time_budget_write

    store, run, grant = _binding_with_observed_time(trusted_actor())
    store.claim_call(
        run.run_id,
        "original",
        tool_id="customers",
        action="list",
        params={},
        read_only=True,
        generation=grant.binding.metadata["generation"],
    )
    original = store.repository.get(run.run_id)

    def persist(candidate, expected):
        if save_kind == "save":
            store.repository.save(candidate)
        else:
            assert store.repository.save_if_unchanged(candidate, expected)

    # Namespace changes cannot discard the original call even before quarantine.
    damaged = copy.deepcopy(original)
    damaged.metadata["codex_runtime"] = damaged.metadata.pop("xiaox_runtime")
    damaged.metadata["codex_runtime"]["calls"].clear()
    with pytest.raises(ValueError):
        persist(damaged, original)
    assert store.repository.get(run.run_id).to_dict() == original.to_dict()

    saved = copy.deepcopy(original)
    if archive == "marker":
        saved.intent = "codex.runtime"
        saved.metadata.update(runtime_type="codex", _codex_history=[])
        saved.final_output["codex_result"] = {"original": "receipt"}
    else:
        saved.metadata["codex_runtime"] = copy.deepcopy(saved.metadata["xiaox_runtime"])
        if archive == "move":
            saved.metadata.pop("xiaox_runtime")
        elif archive == "foreign":
            saved.metadata["codex_runtime"] = {"calls": {"old": {"state": "unknown"}}}
        elif archive == "empty":
            saved.metadata["codex_runtime"] = {}
        elif archive == "null":
            saved.metadata["codex_runtime"] = None
    persist(saved, original)
    saved = store.repository.get(run.run_id)
    ledger_key = "xiaox_runtime" if "xiaox_runtime" in saved.metadata else "codex_runtime"
    assert saved.metadata[ledger_key] == original.metadata["xiaox_runtime"]
    assert saved.metadata[ledger_key]["active_seconds"] == 7.0

    # Unrelated metadata may advance without altering either original ledger.
    saved.metadata["archive_note"] = "awaiting reconciliation"
    persist(saved, store.repository.get(run.run_id))
    before = store.repository.get(run.run_id)
    for damage in ("erase", "usage", "calls", "child", "alias", "activate"):
        changed = copy.deepcopy(before)
        if damage == "erase":
            changed.metadata.pop(ledger_key)
        elif damage == "usage":
            changed.metadata[ledger_key]["active_seconds"] = 0.0
        elif damage == "calls":
            changed.metadata[ledger_key]["calls"].clear()
        elif damage == "child":
            changed.metadata[ledger_key]["calls"]["original"]["child_task_id"] = "another-task"
        elif damage == "alias":
            changed.metadata["codex_runtime"] = {"replacement": True}
        else:
            changed.metadata.pop("codex_runtime", None)
            changed.metadata.pop("_codex_history", None)
            changed.final_output.pop("codex_result", None)
            changed.intent = "xiaox.runtime"
            changed.metadata["runtime_type"] = "xiaox"
            changed.metadata["xiaox_runtime"] = copy.deepcopy(original.metadata["xiaox_runtime"])
        with pytest.raises(ValueError):
            persist(changed, before)
        assert store.repository.get(run.run_id).to_dict() == before.to_dict()
    # A host time transaction also cannot authorize a protocol migration.
    with time_budget_write(run.run_id), pytest.raises(ValueError):
        persist(changed, before)
    assert store.repository.get(run.run_id).to_dict() == before.to_dict()
    for operation in (
        lambda: store.get(run.run_id),
        lambda: store.authenticate(grant.mcp_token),
        lambda: store.create(run.run_id),
        lambda: store.close(run.run_id),
    ):
        with binding_error("runtime_migration_required"):
            operation()
        assert store.repository.get(run.run_id).to_dict() == before.to_dict()


@pytest.mark.parametrize("peer_state", ["failed", "cancelled", "rejected"])
def test_contract_checked_read_stays_continuation_ready_after_peer_failure(peer_state):
    from app.domain.task_lifecycle.agent_runtime_results import read_failure_message
    from app.infrastructure.xiaox.receipt_projection import _continuation_ready

    verification = {
        "protocol": "xcagi.result-verification.v1",
        "status": "not_required",
        "accepted": True,
        "code": "read_only_output_contract_checked",
        "checks": [
            {
                "check_id": "output_schema",
                "status": "passed",
                "source": "host_tool_contract",
                "evidence": {"schema_sha256": "a" * 64},
            }
        ],
    }
    read_row = {
        "call_id": "status",
        "tool_id": "desktop_automation",
        "action": "computer_status",
        "state": "completed",
        "read_only": True,
        "receipt": {"status": "completed", "success": True, "verified": False, "verification": verification},
    }
    failed_row = {
        "call_id": "observe",
        "tool_id": "desktop_automation",
        "action": "computer_observe",
        "state": peer_state,
        "read_only": True,
        "receipt": {"status": peer_state, "success": False, "message": "需要屏幕录制权限"},
    }
    prior = [
        {**row, "state": "running", "receipt": {**row["receipt"], "status": "running"}}
        for row in (read_row, failed_row)
    ]
    run = AgentRun(user_id="u", message="看看现在本机前台是什么窗口", status="running", intent="xiaox.runtime")
    run.final_output["xiaox_result"] = {"exit_status": "running", "business_receipts": prior}
    assert _continuation_ready(run, [read_row, failed_row]) is True
    if peer_state == "cancelled":
        assert read_failure_message([read_row, failed_row]) == "操作已取消，未执行。"


def test_contract_checked_read_counts_as_complete_except_desktop_observation():
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.agent_runtime_results import receipt_read_complete

    verification = {
        "protocol": "xcagi.result-verification.v1",
        "status": "not_required",
        "accepted": True,
        "code": "read_only_output_contract_checked",
        "checks": [
            {
                "check_id": "output_schema",
                "status": "passed",
                "source": "host_tool_contract",
                "evidence": {"schema_sha256": "a" * 64},
            }
        ],
    }

    def row(tool_id, action, *, read_only=True):
        params = {"limit": 1}
        return {
            "call_id": "c1",
            "tool_id": tool_id,
            "action": action,
            "params": params,
            "read_only": read_only,
            "state": "completed",
            "fingerprint": canonical_digest({"tool_id": tool_id, "action": action, "params": params}),
            "child_run_id": "r1",
            "child_task_id": "t1",
            "receipt": {
                "status": "completed",
                "success": True,
                "verified": False,
                "run_id": "r1",
                "task_id": "t1",
                "verification": verification,
            },
        }

    assert receipt_read_complete(row("enterprise_cognition", "catalog"))
    assert not receipt_read_complete(row("desktop_automation", "computer_status"))
    assert not receipt_read_complete(row("customers", "create", read_only=False))
