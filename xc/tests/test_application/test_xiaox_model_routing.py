"""Actual account setup and frozen-route continuity with synthetic qualifications."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.application.agent_runtime import configuration
from app.application.agent_runtime import model_feedback as routing
from app.infrastructure.llm.model_router import RoutingRequest, get_model_router, reset_model_router
from app.infrastructure.xiaox.policy import RuntimePolicyError
from tests.test_application.test_xiaox_account_configuration import account as account
from tests.test_application.test_xiaox_model_gateway import gateway as gateway
from tests.test_application.test_xiaox_model_gateway import post


@pytest.fixture(autouse=True)
def routing_config(monkeypatch):
    monkeypatch.delenv("FHD_MODEL_ROUTING_ENABLED", raising=False)
    monkeypatch.delenv("FHD_MODEL_SMALL", raising=False)
    monkeypatch.delenv("FHD_MODEL_LARGE", raising=False)
    reset_model_router()
    yield
    reset_model_router()


def test_task_routing_binds_qualified_alternates_only_and_resumes_same_order(account, monkeypatch):
    routes = [
        ("litellm", "team-model"),
        ("litellm", "qualified-alternate"),
        ("litellm", "unqualified"),
    ]
    discovery = Mock(return_value=routes)
    monkeypatch.setattr(routing.FailoverDiscovery, "candidates", discovery)
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "qualified-alternate", "platform"),
    )
    alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    primary = configuration.get_account_runtime_settings("41")
    staged = configuration.get_account_runtime_settings("41", qualify=False, task_routing=True)
    assert staged.route.identity == primary.route.identity
    assert staged.authorized_route_identities() == [
        primary.route.identity,
        alternate.route.identity,
    ]
    assert len(account.attempts) == 2
    previous = {
        **staged.route.runtime_identity(),
        "fallback_routes": [alternate.route.runtime_identity()],
    }
    discovery.reset_mock(side_effect=True)
    discovery.side_effect = AssertionError("continuation must not discover replacement models")
    resumed = configuration.get_account_runtime_settings("41", previous=previous, task_routing=True)
    assert [
        route.identity for route in resumed.qualified_routes()
    ] == staged.authorized_route_identities()


def qualified_routes(account, monkeypatch):
    original = configuration.resolve_account_route

    def resolve(*args, **kwargs):
        result = original(*args, **kwargs)
        if result["model"] == "large-qualified":
            result = copy.deepcopy(result)
            result["model_capabilities"]["context_window"] = 64000
        return result

    monkeypatch.setattr(configuration, "resolve_account_route", resolve)
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "large-qualified", "platform"),
    )
    alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    primary = configuration.get_account_runtime_settings("41")
    discovery = Mock(return_value=[("litellm", "team-model"), ("litellm", "large-qualified")])
    monkeypatch.setattr(routing.FailoverDiscovery, "candidates", discovery)
    return primary, alternate, discovery


@pytest.mark.parametrize("opening,closing", [("[", "]"), ('{"x":', "}")])
@pytest.mark.parametrize("enabled", ["0", "1"])
def test_deep_local_routing_json_preserves_defaults_and_env(
    tmp_path, monkeypatch, opening, closing, enabled
):
    from app.infrastructure.llm.model_router import ModelRouter

    config = tmp_path / "routing.json"
    payload = '{"small_model":"ignored","unused":' + opening * 10000 + "0" + closing * 10000 + "}"
    config.write_text(payload, encoding="utf-8")
    original = config.read_bytes()
    monkeypatch.setenv("FHD_MODEL_ROUTING_ENABLED", enabled)
    monkeypatch.setenv("FHD_MODEL_LARGE", "env-large")

    status = ModelRouter(str(config)).status()

    assert status["enabled"] is (enabled == "1")
    assert status["small_model"] == "deepseek-chat"
    assert status["large_model"] == "env-large"
    assert status["default_tier"] == "small"
    assert status["qualified_selections"] == 0
    assert config.read_bytes() == original


def test_routing_programming_recursion_is_not_config_decode_failure(tmp_path, monkeypatch):
    from app.infrastructure.llm.model_router import ModelRouter

    config = tmp_path / "routing.json"
    config.write_text("{}", encoding="utf-8")

    def fail(*args):
        raise RecursionError("programming error")

    monkeypatch.setattr(ModelRouter, "_validate_tier", fail)
    with pytest.raises(RecursionError, match="programming error"):
        ModelRouter(str(config))


@pytest.mark.parametrize("literal", ["1e309", "-1e309"])
def test_nonfinite_model_routing_counts_use_existing_defaults(tmp_path, literal):
    from app.infrastructure.llm.model_router import ModelRouter

    config = tmp_path / "routing.json"
    config.write_text(
        f'{{"rules":{{"large_message_length":{literal},"large_tool_count":{literal},'
        f'"large_history_turns":{literal}}}}}',
        encoding="utf-8",
    )
    router = ModelRouter(str(config))
    assert (
        router.config.large_message_length,
        router.config.large_tool_count,
        router.config.large_history_turns,
    ) == (2000, 3, 10)
    value = float(literal)
    request = RoutingRequest(
        "hello",
        tool_count=value,
        conversation_history_len=value,  # type: ignore[arg-type]
    )
    assert (request.tool_count, request.conversation_history_len) == (0, 0)


def test_capability_filter_records_original_primary_switch(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    original_capabilities = type(primary).qualification_capabilities

    def capabilities(settings):
        matrix = original_capabilities(settings)
        matrix["vision"] = "PASS" if settings.route.identity == alternate.route.identity else "FAIL"
        return matrix

    monkeypatch.setattr(type(primary), "qualification_capabilities", capabilities)
    router = get_model_router()
    before = router.status()["primary_changes"]
    assert (
        router.select_qualified(
            RoutingRequest("read image", required_capabilities=("vision",)), [primary, alternate]
        )
        is alternate
    )
    assert router.status()["primary_changes"] == before + 1


def test_capability_matching_uses_existing_evidence_without_new_probe(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    router = get_model_router()
    assert router.select_qualified(
        RoutingRequest("hello", required_capabilities=("tools",)), [primary, alternate]
    ) in (primary, alternate)
    with pytest.raises(RuntimePolicyError, match="capabilities"):
        router.select_qualified(
            RoutingRequest("hello", required_capabilities=("vision",)), [primary, alternate]
        )
    assert len(account.attempts) == 2


@pytest.mark.parametrize(
    "body,required",
    [
        (
            {
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": "data:image/png;base64,fixture"}
                        ],
                    }
                ]
            },
            ("vision",),
        ),
        (
            {
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "fixture",
                        "schema": {"type": "object"},
                    }
                }
            },
            ("schema",),
        ),
        (
            {
                "tools": [
                    {
                        "type": "function",
                        "name": "mcp__xcmax__execute_action",
                        "parameters": {"type": "object"},
                    }
                ]
            },
            ("tools",),
        ),
    ],
)
def test_actual_model_capability_denial_precedes_io_and_billing(gateway, body, required):
    from app.infrastructure.billing import model_usage as ledger

    client, store, calls, _, app = gateway
    checked = []

    def deny(route, requirements):
        checked.append((route.identity, requirements))
        raise RuntimePolicyError("No independent capability evidence")

    app.state.xiaox_require_model_capabilities = deny
    response = post(client, **body)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "model_capability_unverified"
    assert checked == [(app.state.xiaox_model_route.identity, required)]
    assert not calls and not store.binding.metadata.get("model_requests")
    assert ledger.get_model_wallet("71")["balance_units"] == 100
    # Plain text mentioning a capability is not a structured image/schema input.
    assert post(client, input="Discuss image_url and JSON schema in plain text.").status_code == 200
    assert len(calls) == 1 and len(checked) == 1


@pytest.mark.parametrize("message,large", [("请分析本月销售", True), ("你好", False)])
def test_default_auto_routing_selects_only_qualified_capacity(account, monkeypatch, message, large):
    primary, alternate, discovery = qualified_routes(account, monkeypatch)
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest(message)
    )
    assert selected.route.identity == (alternate if large else primary).route.identity
    assert len(account.attempts) == 2
    assert discovery.call_count == 1
    assert get_model_router().status()["qualified_selections"] == 1
    assert get_model_router().status()["primary_changes"] == int(large)
    assert selected.authorized_route_identities() == (
        [alternate.route.identity] if large else [primary.route.identity, alternate.route.identity]
    )


@pytest.mark.parametrize(
    "samples,alternate_score,explicit_model,expected_alternate",
    [
        (5, 0.8, False, True),
        (4, 1.0, False, False),
        (5, float("nan"), False, False),
        (5, 0.8, True, False),
    ],
)
def test_task_feedback_only_breaks_qualified_capacity_ties_in_trusted_scope(
    account, monkeypatch, samples, alternate_score, explicit_model, expected_alternate
):
    from app.application.agent_orchestrator.run_repository import AgentRunRepository
    from app.application.agent_runtime import model_feedback

    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "quality-qualified", "platform"),
    )
    alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    primary = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(
        routing.FailoverDiscovery,
        "candidates",
        Mock(return_value=[("litellm", "team-model"), ("litellm", "quality-qualified")]),
    )
    feedback = Mock(
        return_value={
            primary.route.identity: {"samples": 5, "pass_rate": 0.4, "observed": True},
            alternate.route.identity: {
                "samples": samples,
                "pass_rate": alternate_score,
                "observed": True,
            },
        }
    )
    monkeypatch.setattr(model_feedback, "model_quality_feedback", feedback)
    if explicit_model:
        monkeypatch.setenv("FHD_MODEL_SMALL", "team-model")
        reset_model_router()
    repository = Mock(spec=AgentRunRepository)
    scope = routing.RoutingScope(repository, "trusted-tenant", "trusted-mod")
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest("你好"), routing_scope=scope
    )
    assert selected.route.identity == (alternate if expected_alternate else primary).route.identity
    assert set(selected.authorized_route_identities()) == {
        primary.route.identity,
        alternate.route.identity,
    }
    feedback.assert_called_once_with(
        repository,
        user_id="41",
        tenant_id="trusted-tenant",
        mod_id="trusted-mod",
        route_identities=[primary.route.identity, alternate.route.identity],
    )
    assert len(account.attempts) == 2  # Reading feedback never qualifies or calls a model.
    feedback.reset_mock()
    previous = {
        **selected.route.runtime_identity(),
        "fallback_routes": [
            item.route.runtime_identity() for item in selected.authorized_fallbacks
        ],
    }
    resumed = configuration.get_account_runtime_settings(
        "41",
        previous=previous,
        task_routing=True,
        routing_request=RoutingRequest("请分析"),
        routing_scope=scope,
    )
    assert resumed.authorized_route_identities() == selected.authorized_route_identities()
    feedback.assert_not_called()


def test_explicit_disable_stops_new_discovery_but_keeps_frozen_recovery(account, monkeypatch):
    primary, alternate, discovery = qualified_routes(account, monkeypatch)
    frozen = configuration.get_account_runtime_settings("41", qualify=False, task_routing=True)
    previous = {
        **frozen.route.runtime_identity(),
        "fallback_routes": [item.route.runtime_identity() for item in frozen.authorized_fallbacks],
    }
    monkeypatch.setenv("FHD_MODEL_ROUTING_ENABLED", "0")
    reset_model_router()
    discovery.side_effect = AssertionError("No new route discovery is authorized")
    selected = configuration.get_account_runtime_settings("41", task_routing=True)
    assert selected.route.identity == primary.route.identity
    assert selected.authorized_fallbacks == ()
    resumed = configuration.get_account_runtime_settings("41", previous=previous, task_routing=True)
    assert resumed.authorized_route_identities() == [
        primary.route.identity,
        alternate.route.identity,
    ]
    assert len(account.attempts) == 2


def test_explicit_model_preference_is_not_replaced_by_automatic_routing(account, monkeypatch):
    _, alternate, discovery = qualified_routes(account, monkeypatch)
    lookup = Mock(return_value=("litellm", "large-qualified", "platform"))
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lookup)
    discovery.side_effect = AssertionError("Explicit model choice is exact")
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest("你好")
    )
    lookup.assert_called_once_with("41")
    assert selected.route.identity == alternate.route.identity
    assert selected.authorized_fallbacks == ()
    assert len(account.attempts) == 2


def test_account_qualification_is_never_borrowed_or_automatically_probed(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    selected = configuration.get_account_runtime_settings("42", qualify=False, task_routing=True)
    assert selected.runtime_root != primary.runtime_root
    assert selected.authorized_fallbacks == ()
    assert len(account.attempts) == 2


def _refuse_new_primary_revision(account, monkeypatch, error_code="runtime_model_quota_exhausted"):
    # A new signed revision invalidates only the default route's earlier evidence.
    original = configuration.resolve_account_route

    def resolve(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        if snapshot["model"] == "team-model":
            snapshot["config_revision"] = "8"
        return snapshot

    monkeypatch.setattr(configuration, "resolve_account_route", resolve)
    account.succeeds = False
    account.error_code = error_code
    with pytest.raises(configuration.RuntimeSetupError):
        configuration.get_account_runtime_settings("41")
    return configuration.get_account_runtime_settings("41", qualify=False)


@pytest.mark.parametrize(
    "error_code", ["runtime_model_quota_exhausted", "runtime_model_account_overdue"]
)
def test_new_task_can_use_qualified_backup_after_confirmed_provider_refusal(
    account, monkeypatch, error_code
):
    _, alternate, _ = qualified_routes(account, monkeypatch)
    original_request = _refuse_new_primary_revision(account, monkeypatch, error_code)
    selected = configuration.get_account_runtime_settings("41", task_routing=True)
    assert selected.route.identity == alternate.route.identity
    with pytest.raises(configuration.RuntimeSetupError):
        configuration.get_account_runtime_settings(
            "41", previous=original_request.route.runtime_identity(), task_routing=True
        )
    assert len(account.attempts) == 3


@pytest.mark.parametrize("queued", [False, True])
def test_first_setup_can_qualify_same_account_backup_on_refusal(account, monkeypatch, queued):
    from app.infrastructure.xiaox import qualification

    primary = configuration.get_account_runtime_settings("41", qualify=False)
    monkeypatch.setattr(routing.FailoverDiscovery, "candidates",
                        lambda *_: [("litellm", "team-model"), ("litellm", "backup")])
    qualify = qualification.qualify_runtime

    def probe(settings, **kwargs):
        account.succeeds = settings.route.model == "litellm/backup"
        account.error_code = None if account.succeeds else "runtime_model_quota_exhausted"
        return qualify(settings, **kwargs)

    monkeypatch.setattr(qualification, "qualify_runtime", probe)
    selected = configuration.get_account_runtime_settings(
        "41", previous=primary.route.runtime_identity() if queued else None,
        initial_queue_claim=queued, task_routing=True,
    )
    assert selected.require_qualified().model == "litellm/backup"
    assert len(account.attempts) == 2


def _pending_primary(account, monkeypatch):
    account.pending_request_id = "a" * 32
    account.receipt = {"client_request_id": account.pending_request_id, "state": "settling"}
    return _refuse_new_primary_revision(
        account, monkeypatch, error_code="runtime_qualification_receipt_pending"
    )


@pytest.mark.parametrize("expired", [False, True])
def test_independent_new_task_avoids_unsettled_primary_and_preserves_original(
    account, monkeypatch, expired
):
    _, alternate, discovery = qualified_routes(account, monkeypatch)
    failed = _pending_primary(account, monkeypatch)
    journal = failed.qualification_file.with_name("setup-attempt.json")
    if expired:
        attempt = json.loads(journal.read_text())
        attempt["pending_receipt_until"] = 0
        journal.write_text(json.dumps(attempt))
    original = journal.read_bytes()
    calls = len(account.calls)
    request = RoutingRequest("查市场商品数量和客户交付中心统计")
    staged = configuration.get_account_runtime_settings(
        "41", qualify=False, task_routing=True, routing_request=request
    )
    assert staged.authorized_route_identities() == [alternate.route.identity]
    frozen = staged.route.runtime_identity()
    discovery.side_effect = AssertionError("A frozen task must not rediscover models")
    resumed = configuration.get_account_runtime_settings(
        "41", previous=frozen, task_routing=True, routing_request=request
    )
    assert resumed.authorized_route_identities() == [alternate.route.identity]
    assert len(account.attempts) == 3
    assert journal.read_bytes() == original
    assert not any("/chat/requests/" in call.url.path for call in account.calls[calls:])
    with pytest.raises(configuration.RuntimeSetupError) as blocked:
        configuration.get_account_runtime_settings(
            "41", previous=failed.route.runtime_identity(), task_routing=True
        )
    assert blocked.value.code == (
        "runtime_qualification_receipt_unknown"
        if expired
        else "runtime_qualification_receipt_pending"
    )
    assert json.loads(journal.read_text())["pending_request_id"] == account.pending_request_id
    assert len(account.attempts) == 3


@pytest.mark.parametrize("restriction", ["pinned", "disabled", "stale_alternate"])
def test_unsettled_primary_does_not_relax_new_task_authorization(account, monkeypatch, restriction):
    _, alternate, _ = qualified_routes(account, monkeypatch)
    failed = _pending_primary(account, monkeypatch)
    journal = failed.qualification_file.with_name("setup-attempt.json")
    original = journal.read_bytes()
    if restriction == "pinned":
        monkeypatch.setattr(
            configuration,
            "enterprise_model_for_actor",
            lambda _owner: ("litellm", "team-model", "platform"),
        )
    elif restriction == "disabled":
        monkeypatch.setenv("FHD_MODEL_ROUTING_ENABLED", "0")
        reset_model_router()
    else:
        expire_qualification(alternate)
    with pytest.raises(configuration.RuntimeSetupError) as blocked:
        configuration.get_account_runtime_settings(
            "41", task_routing=True, routing_request=RoutingRequest("你好")
        )
    assert blocked.value.code == "runtime_qualification_receipt_pending"
    assert journal.read_bytes() == original
    assert len(account.attempts) == 3


@pytest.mark.parametrize("blocked_primary", [False, True])
def test_old_pass_cannot_put_unsettled_route_back_into_new_pool(
    account, monkeypatch, blocked_primary
):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    failed, healthy = (primary, alternate) if blocked_primary else (alternate, primary)
    journal = failed.qualification_file.with_name("setup-attempt.json")
    attempt = json.loads(journal.read_text())
    attempt.update(
        state="failed",
        error_code="runtime_qualification_receipt_pending",
        pending_request_id="a" * 32,
        qualified_at=None,
    )
    journal.write_text(json.dumps(attempt))
    original = journal.read_bytes()
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    staged = configuration.get_account_runtime_settings(
        "41", qualify=False, task_routing=True, routing_request=RoutingRequest("你好")
    )
    assert staged.authorized_route_identities() == [healthy.route.identity]
    assert journal.read_bytes() == original
    assert len(account.attempts) == 2


@pytest.mark.parametrize("backup_state", ["missing", "pending"])
@pytest.mark.parametrize("qualify", [False, True])
def test_unsettled_primary_without_eligible_backup_blocks_new_task(
    account, monkeypatch, backup_state, qualify
):
    primary, alternate, discovery = qualified_routes(account, monkeypatch)
    unavailable = (primary, alternate) if backup_state == "pending" else (primary,)
    if backup_state == "missing":
        discovery.return_value = [("litellm", "team-model")]
    for index, settings in enumerate(unavailable):
        journal = settings.qualification_file.with_name("setup-attempt.json")
        attempt = json.loads(journal.read_text())
        attempt.update(
            state="failed",
            error_code="runtime_qualification_receipt_pending",
            pending_request_id=("a" if index == 0 else "b") * 32,
            pending_receipt_until=10_000_000_000,
            qualified_at=None,
        )
        journal.write_text(json.dumps(attempt))
        settings.require_qualified()  # The original PASS still exists.
    account.receipt = {"client_request_id": "a" * 32, "state": "settling"}
    originals = {
        path: path.read_bytes()
        for settings in (primary, alternate)
        for path in (
            settings.qualification_file,
            settings.qualification_file.with_name("setup-attempt.json"),
        )
    }
    calls = len(account.calls)
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    with pytest.raises(configuration.RuntimeSetupError) as blocked:
        configuration.get_account_runtime_settings(
            "41", qualify=qualify, task_routing=True, routing_request=RoutingRequest("你好")
        )
    assert blocked.value.code == "runtime_qualification_receipt_pending"
    assert {path: path.read_bytes() for path in originals} == originals
    assert len(account.attempts) == 2
    assert all(call.method == "GET" for call in account.calls[calls:])
    receipt_calls = [call for call in account.calls[calls:] if "/chat/requests/" in call.url.path]
    assert [(call.method, call.url.path) for call in receipt_calls] == (
        [("GET", "/api/llm/chat/requests/" + "a" * 32)] if qualify else []
    )


def test_unsettled_primary_does_not_authorize_an_unaffordable_backup(account, monkeypatch):
    qualified_routes(account, monkeypatch)
    failed = _pending_primary(account, monkeypatch)
    journal = failed.qualification_file.with_name("setup-attempt.json")
    original = journal.read_bytes()
    with pytest.raises(RuntimePolicyError, match="budget"):
        configuration.get_account_runtime_settings(
            "41",
            task_routing=True,
            routing_request=RoutingRequest("你好", cost_budget_units=0),
        )
    assert journal.read_bytes() == original
    assert len(account.attempts) == 3


@pytest.mark.parametrize("capable", [True, False])
def test_quota_fallback_selects_only_capable_routes_and_preserves_original_on_resume(
    account, monkeypatch, capable
):
    primary, first_alternate, discovery = qualified_routes(account, monkeypatch)
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "second-alternate", "platform"),
    )
    second_alternate = configuration.get_account_runtime_settings("41")
    monkeypatch.setattr(configuration, "enterprise_model_for_actor", lambda _owner: None)
    discovery.return_value = [
        ("litellm", name) for name in ("team-model", "large-qualified", "second-alternate")
    ]
    original_capabilities = type(primary).qualification_capabilities

    def capabilities(settings):
        matrix = original_capabilities(settings)
        if capable and settings.route.identity == second_alternate.route.identity:
            matrix["vision"] = "PASS"
        return matrix

    monkeypatch.setattr(type(primary), "qualification_capabilities", capabilities)
    assert first_alternate.qualification_capabilities()["vision"] != "PASS"
    failed_primary = _refuse_new_primary_revision(account, monkeypatch)
    request = RoutingRequest("read this image", required_capabilities=("vision",))
    if capable:
        selected = configuration.get_account_runtime_settings(
            "41", task_routing=True, routing_request=request
        )
        assert selected.authorized_route_identities() == [second_alternate.route.identity]
        selected.require_capabilities(("vision",))
    else:
        with pytest.raises((configuration.RuntimeSetupError, RuntimePolicyError)):
            configuration.get_account_runtime_settings(
                "41", task_routing=True, routing_request=request
            )
    discovery.side_effect = AssertionError(
        "an existing task must retain its failed original binding"
    )
    with pytest.raises(configuration.RuntimeSetupError):
        configuration.get_account_runtime_settings(
            "41",
            previous=failed_primary.route.runtime_identity(),
            task_routing=True,
            routing_request=request,
        )
    assert len(account.attempts) == 4


@pytest.mark.parametrize(
    "field,value",
    [
        ("credential", "other-account"),
        ("base_url", "https://other.test/v1"),
        ("key_source", "user_override"),
    ],
)
def test_fallback_cannot_change_authorized_account_or_funding(account, monkeypatch, field, value):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    changed = replace(alternate, route=replace(alternate.route, **{field: value}))
    with pytest.raises(RuntimePolicyError, match="authorized platform account"):
        replace(primary, authorized_fallbacks=(changed,))


def test_larger_output_cannot_shrink_original_input_budget(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    changed = replace(
        alternate, route=replace(alternate.route, context_window=32000, max_output_tokens=8000)
    )
    with pytest.raises(RuntimePolicyError, match="capacity cannot shrink"):
        replace(primary, authorized_fallbacks=(changed,))


def expire_qualification(settings):
    import json

    path = settings.qualification_file.with_name("setup-attempt.json")
    attempt = json.loads(path.read_text())
    attempt["qualified_at"] -= 86401
    path.write_text(json.dumps(attempt))


def test_expired_qualification_refreshes_once_for_new_task_and_never_on_resume(
    account, monkeypatch
):
    primary, _, _ = qualified_routes(account, monkeypatch)
    expire_qualification(primary)
    before = len(account.attempts)
    status = configuration.get_account_runtime_status("41")
    assert status["qualification"] == "required"
    assert status["refresh_due"] is True and status["automatic_refresh"] is True
    assert len(account.attempts) == before
    configuration.get_account_runtime_settings(
        "41", previous=primary.route.runtime_identity(), task_routing=True
    )
    assert len(account.attempts) == before
    configuration.get_account_runtime_settings("41", task_routing=True)
    configuration.get_account_runtime_settings("41", task_routing=True)
    assert len(account.attempts) == before + 1
    assert configuration.get_account_runtime_status("41")["qualification"] == "passed"


def test_failed_automatic_refresh_does_not_repeat_paid_probe(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    expire_qualification(primary)
    before = len(account.attempts)
    account.succeeds = False
    for _ in range(2):
        with pytest.raises(configuration.RuntimeSetupError):
            configuration.get_account_runtime_settings("41", task_routing=True)
    assert len(account.attempts) == before + 1
    assert configuration.get_account_runtime_status("41")["qualification"] == "failed"


def test_explicit_freshness_opt_out_prevents_automatic_paid_revalidation(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    expire_qualification(primary)
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    before = len(account.attempts)
    configuration.get_account_runtime_settings("41", task_routing=True)
    assert len(account.attempts) == before


def test_unqualified_named_model_does_not_override_account_candidates(account, monkeypatch):
    primary, _, _ = qualified_routes(account, monkeypatch)
    monkeypatch.setenv("FHD_MODEL_SMALL", "unqualified-private-model")
    reset_model_router()
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=RoutingRequest("hello")
    )
    assert selected.route.identity == primary.route.identity
    assert len(account.attempts) == 2


def test_stale_standby_is_not_frozen_as_fresh_authorization(account, monkeypatch):
    primary, alternate, _ = qualified_routes(account, monkeypatch)
    expire_qualification(alternate)
    selected = configuration.get_account_runtime_settings("41", task_routing=True)
    assert selected.route.identity == primary.route.identity
    assert selected.authorized_fallbacks == ()
    assert len(account.attempts) == 2


def test_auto_routing_respects_original_cost_ceiling(account, monkeypatch):
    from app.infrastructure.billing.model_usage import estimate_llm_cost_units

    monkeypatch.setenv("FHD_LLM_TOKENS_PER_COST_UNIT", "1000")
    small, large, _ = qualified_routes(account, monkeypatch)
    cap = 2 * estimate_llm_cost_units(total_tokens=small.route.context_window)
    request = RoutingRequest("分析本月销售", cost_budget_units=cap)
    router = get_model_router()
    assert router.select_qualified(request, [small, large]) is small
    assert router.status()["last_selection"].endswith("_within_task_budget")
    with pytest.raises(RuntimePolicyError, match="budget"):
        router.select_qualified(replace(request, cost_budget_units=cap - 1), [small, large])

    # The default is now the larger model. The smaller route may become the
    # primary, but the task cannot freeze an unaffordable larger standby.
    account.snapshot["model"] = "large-qualified"
    selected = configuration.get_account_runtime_settings(
        "41", task_routing=True, routing_request=request
    )
    assert selected.authorized_route_identities() == [small.route.identity]
    assert len(account.attempts) == 2


def test_unaffordable_pinned_model_refuses_before_paid_qualification(account, monkeypatch):
    monkeypatch.setattr(
        configuration,
        "enterprise_model_for_actor",
        lambda _owner: ("litellm", "team-model", "platform"),
    )
    with pytest.raises(configuration.RuntimeSetupError, match="费用不足"):
        configuration.get_account_runtime_settings(
            "41", task_routing=True, routing_request=RoutingRequest("hello", cost_budget_units=0)
        )
    assert not account.attempts


def _unsettled_old_certificate(account, monkeypatch, expired):
    primary, alternate, discovery = qualified_routes(account, monkeypatch)
    journal = primary.qualification_file.with_name("setup-attempt.json")
    pending_key = "a" * 32
    code = (
        "runtime_qualification_receipt_unknown"
        if expired
        else "runtime_qualification_receipt_pending"
    )
    attempt = json.loads(journal.read_text())
    attempt.update(
        state="failed",
        error_code=code,
        pending_request_id=pending_key,
        pending_receipt_until=0 if expired else 10_000_000_000,
        qualified_at=None,
    )
    journal.write_text(json.dumps(attempt))
    account.receipt = {"client_request_id": pending_key, "state": "settling"}
    return primary, alternate, discovery, journal, code


@pytest.mark.parametrize("restriction", ["missing", "unqualified", "pinned", "disabled"])
@pytest.mark.parametrize("max_age", ["86400", "0"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("qualify", [False, True])
def test_unsettled_old_pass_cannot_freeze_when_no_backup_is_authorized(
    account, monkeypatch, restriction, max_age, expired, qualify
):
    _, alternate, discovery, journal, code = _unsettled_old_certificate(
        account, monkeypatch, expired
    )
    if restriction == "missing":
        discovery.return_value = [("litellm", "team-model")]
    elif restriction == "unqualified":
        alternate.qualification_file.write_text("{}")
    elif restriction == "pinned":
        monkeypatch.setattr(
            configuration,
            "enterprise_model_for_actor",
            lambda _owner: ("litellm", "team-model", "platform"),
        )
    else:
        monkeypatch.setenv("FHD_MODEL_ROUTING_ENABLED", "0")
        reset_model_router()
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", max_age)
    original = journal.read_bytes()
    calls = len(account.calls)
    with pytest.raises(configuration.RuntimeSetupError) as blocked:
        configuration.get_account_runtime_settings(
            "41", qualify=qualify, task_routing=True, routing_request=RoutingRequest("你好")
        )
    assert blocked.value.code == code
    assert journal.read_bytes() == original
    assert len(account.attempts) == 2
    assert all(call.method == "GET" for call in account.calls[calls:])
    assert {
        call.url.path for call in account.calls[calls:] if "/chat/requests/" in call.url.path
    } <= {"/api/llm/chat/requests/" + "a" * 32}


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("max_age", ["86400", "0"])
def test_frozen_old_pass_still_checks_its_original_unsettled_receipt(
    account, monkeypatch, expired, max_age
):
    primary, _, discovery, journal, code = _unsettled_old_certificate(account, monkeypatch, expired)
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", max_age)
    discovery.side_effect = AssertionError("Frozen tasks must not discover replacement models")
    original = journal.read_bytes()
    calls = len(account.calls)
    with pytest.raises(configuration.RuntimeSetupError) as blocked:
        configuration.get_account_runtime_settings(
            "41", previous=primary.route.runtime_identity(), task_routing=True
        )
    assert blocked.value.code == code
    assert journal.read_bytes() == original
    assert len(account.attempts) == 2
    receipt_calls = [call for call in account.calls[calls:] if "/chat/requests/" in call.url.path]
    assert len(receipt_calls) == 1
    assert receipt_calls[0].method == "GET"
    assert receipt_calls[0].url.path == "/api/llm/chat/requests/" + "a" * 32


@pytest.mark.parametrize(
    "code",
    [
        "runtime_model_quota_exhausted",
        "runtime_model_request_conflict",
        "runtime_model_rate_limited",
        "runtime_model_gateway_unavailable",
    ],
)
@pytest.mark.parametrize("retry", [False, True])
def test_current_failed_setup_cannot_reuse_old_pass_but_explicit_retry_can_requalify(
    account, monkeypatch, code, retry
):
    _, _, discovery, journal, _ = _unsettled_old_certificate(account, monkeypatch, False)
    discovery.return_value = [("litellm", "team-model")]
    attempt = json.loads(journal.read_text())
    attempt.update(error_code=code, pending_request_id=None)
    journal.write_text(json.dumps(attempt))
    original = journal.read_bytes()
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    if retry:
        settings = configuration.get_account_runtime_settings("41", task_routing=True, retry=True)
        assert settings.require_qualified() == settings.route
        assert len(account.attempts) == 3
        assert json.loads(journal.read_text())["state"] == "passed"
    else:
        with pytest.raises(configuration.RuntimeSetupError) as blocked:
            configuration.get_account_runtime_settings("41", task_routing=True)
        assert blocked.value.code == (
            code if code == "runtime_model_quota_exhausted" else "runtime_qualification_required"
        )
        assert len(account.attempts) == 2
        assert journal.read_bytes() == original


@pytest.mark.parametrize("foreign_binding", ["route_identity", "host_identity"])
def test_foreign_setup_journal_cannot_deny_current_exact_qualified_route(
    account, monkeypatch, foreign_binding
):
    primary, _, discovery, journal, _ = _unsettled_old_certificate(account, monkeypatch, False)
    discovery.return_value = [("litellm", "team-model")]
    attempt = json.loads(journal.read_text())
    attempt[foreign_binding] = (
        "b" * 64
        if foreign_binding == "route_identity"
        else {**attempt["host_identity"], "git_sha": "b" * 40}
    )
    journal.write_text(json.dumps(attempt))
    original = journal.read_bytes()
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    for qualify in (False, True):
        selected = configuration.get_account_runtime_settings(
            "41", task_routing=True, qualify=qualify
        )
        assert selected.route.identity == primary.route.identity
    assert journal.read_bytes() == original
    assert len(account.attempts) == 2


@pytest.mark.parametrize("invalid_binding", ["route_identity", "host_identity"])
def test_unidentified_pending_setup_does_not_allow_old_certificate_to_run(
    account, monkeypatch, invalid_binding
):
    _, _, discovery, journal, code = _unsettled_old_certificate(account, monkeypatch, False)
    discovery.return_value = [("litellm", "team-model")]
    attempt = json.loads(journal.read_text())
    attempt[invalid_binding] = "unidentified-history"
    journal.write_text(json.dumps(attempt))
    original = journal.read_bytes()
    monkeypatch.setenv("XCAGI_RUNTIME_QUALIFICATION_MAX_AGE_SEC", "0")
    with pytest.raises(configuration.RuntimeSetupError) as blocked:
        configuration.get_account_runtime_settings("41", task_routing=True)
    assert blocked.value.code == code
    assert journal.read_bytes() == original
    assert len(account.attempts) == 2
