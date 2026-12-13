"""IM group entry admits only work orders bound to the original session."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def group_entry(tmp_path, monkeypatch):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
    )
    from app.application.ai_group_chat_service import AiGroupChatService

    def create(actor):
        repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        queue = SQLAlchemyTaskExecutionRepository(session_factory=actor.factory)
        repo._ensure_schema()
        for path in ("orchestrator", "run_repository"):
            monkeypatch.setattr(
                f"app.application.agent_orchestrator.{path}.get_agent_run_repository", lambda: repo
            )
        monkeypatch.setattr(
            "app.application.agent_orchestrator.task_execution_repository.get_task_execution_repository",
            lambda: queue,
        )
        monkeypatch.setattr(
            "app.application.agent_orchestrator.task_dispatcher.notify_agent_task_dispatcher",
            lambda *a, **kw: None,
        )

        def service(**kwargs):
            return AiGroupChatService(
                storage_root=tmp_path / "groups",
                department_loader=lambda: {},
                employee_loader=lambda: [],
                **kwargs,
            )

        groups = service()
        group = groups.create_group(user_id=actor.user_id, name="合同复核")
        employee_id = "top-architect"
        groups.add_member(
            user_id=actor.user_id,
            group_id=group["id"],
            member={"employee_id": employee_id, "name": "顶级架构师员工"},
        )
        return SimpleNamespace(
            service=service, group=group, repo=repo, queue=queue, employee_id=employee_id
        )

    return create


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", [None, 7])
async def test_im_group_submits_only_the_original_scoped_task(
    trusted_actor, monkeypatch, group_entry, tenant
):
    from app.fastapi_routes import im_ai_group_routes as routes
    from app.infrastructure.tenant_scope import tenant_scope

    actor = trusted_actor(role="admin", tier="admin", tenant_id=tenant)
    entry = group_entry(actor)
    facade = routes._facade()
    monkeypatch.setattr(facade, "_ai_group_guard", lambda request: None)
    monkeypatch.setattr(facade, "AiGroupChatService", entry.service)
    result = await routes.admin_ai_group_post(
        actor.request,
        entry.group["id"],
        {
            "message": "请交付原工单",
            "mentions": [entry.employee_id],
            "dispatch": True,
            "context": {"tenant_id": "909", "_actor_authorization": {"role": "admin"}},
        },
        SimpleNamespace(user_id=actor.user_id),
    )
    assert result["success"], result
    [report] = result["work_orders"]
    assert report["employee_id"] == entry.employee_id
    if tenant is None:
        assert report["raw"]["error_code"] == "contract_scope_required"
        assert not entry.repo.list_recent()
    else:
        with tenant_scope(tenant):
            [run] = entry.repo.list_recent()
        assert run.user_id == str(actor.user_id) and not run.tool_calls
        assert (
            run.metadata["runtime_context"]["_actor_authorization"]
            == actor.context["_actor_authorization"]
        )
        assert run.status == report["status"] == "queued"


@pytest.mark.asyncio
async def test_im_group_dependency_user_cannot_replace_session(trusted_actor, monkeypatch):
    from app.fastapi_routes import im_ai_group_routes as routes

    actor = trusted_actor(role="admin", tier="admin", tenant_id=None)
    facade = routes._facade()
    monkeypatch.setattr(facade, "_ai_group_guard", lambda request: None)
    factory = MagicMock(side_effect=AssertionError("mismatched actor must not execute"))
    monkeypatch.setattr(facade, "AiGroupChatService", factory)
    result = await routes.admin_ai_group_post(
        actor.request, "group", {"message": "task"}, SimpleNamespace(user_id=actor.user_id + 1)
    )
    assert result.status_code == 403
    factory.assert_not_called()


def test_group_candidate_directory_can_retry_without_reporting_a_false_empty_list(
    tmp_path, monkeypatch
):
    from app.application.ai_group_chat_service import AiGroupChatService
    from app.fastapi_routes import im_ai_group_routes, im_routes

    load = MagicMock(
        side_effect=[OSError("internal directory detail"), [], [{"employee_id": "e1"}]]
    )
    service = AiGroupChatService(storage_root=tmp_path, employee_loader=load, mode="admin")
    monkeypatch.setattr(im_routes, "_ai_group_guard", lambda request: None)
    monkeypatch.setattr(im_routes, "AiGroupChatService", lambda: service)
    read = im_ai_group_routes.admin_ai_group_candidates
    failed = read(request=MagicMock(), user=MagicMock())
    assert failed.status_code == 500
    assert b"internal directory detail" not in failed.body
    assert read(request=MagicMock(), user=MagicMock()) == {"success": True, "candidates": []}
    result = read(request=MagicMock(), user=MagicMock())
    assert [item["employee_id"] for item in result["candidates"]] == ["e1"]
