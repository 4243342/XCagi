"""认知全栈：因果 / 技能契约 / 软约束 / 学习反馈 / 自我反思。"""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app.domain.neuro.cognition.causal_graph import (
    explain_relatedness,
    get_order_fulfillment_graph,
    reset_causal_graph_cache,
)
from app.domain.neuro.cognition.cognitive_orchestrator import (
    CognitiveOrchestrator,
    reset_cognitive_orchestrator,
)
from app.domain.neuro.cognition.counterfactual import CounterfactualProbe
from app.domain.neuro.cognition.plan_constraints import (
    SoftConstraints,
    is_sla_hit_soft,
    save_soft_constraints,
    select_processor_by_cost,
)
from app.domain.neuro.cognition.skill_contract import (
    SkillRouter,
    reset_skill_router,
)
from app.domain.neuro.evolution.learning_feedback import FeedbackEvent
from app.domain.neuro.evolution.self_reflection import (
    REFLECT_DENYLIST,
    SelfReflectionEngine,
    reset_self_reflection_engine,
)


@pytest.fixture(autouse=True)
def _reset_singletons(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_REFLECTION_LEDGER", str(tmp_path / "reflection.jsonl"))
    monkeypatch.setenv("XCAGI_PLAN_GRAPH_LOG", str(tmp_path / "plans.jsonl"))
    monkeypatch.setenv("XCAGI_ROUTING_LOG_PATH", str(tmp_path / "routing.jsonl"))
    monkeypatch.setenv("XCAGI_SOFT_CONSTRAINTS_PATH", str(tmp_path / "soft.json"))
    reset_causal_graph_cache()
    reset_skill_router()
    reset_cognitive_orchestrator()
    reset_self_reflection_engine()
    yield
    reset_causal_graph_cache()
    reset_skill_router()
    reset_cognitive_orchestrator()
    reset_self_reflection_engine()


def test_causal_graph_distinguishes_intervenable_from_correlation():
    g = get_order_fulfillment_graph()
    assert g.graph_id == "order_fulfillment_scm_lite"
    assert any(e.is_intervenable for e in g.edges)
    causal = explain_relatedness("inventory.shortage", "delivery.delay", graph=g)
    assert causal["kind"] == "causal"
    assert causal["intervenable"] is True
    corr = explain_relatedness("payment.received", "customer.satisfaction", graph=g)
    assert corr["kind"] == "correlational"
    assert corr["intervenable"] is False


def test_counterfactual_probe_on_shortage():
    report = CounterfactualProbe().probe("补货", observed={"inventory.shortage": True})
    assert report.do_node == "inventory.shortage"
    assert report.effects
    assert any(e.kind == "causal" for e in report.effects)
    assert "可干预" in report.narrative or "inventory" in report.narrative


def test_skill_router_open_world_and_bootstrap():
    router = SkillRouter()
    hit = router.match("帮我开一张发货单", intent="shipment_generate")
    assert hit
    assert hit[0].skill.skill_id == "ship.generate"
    assert hit[0].reason == "bootstrap_intent"

    open_route = router.route_open_world("帮我做一套从没见过的合规审计流程", confidence=0.1)
    assert open_route["status"] == "skill_proposal"
    assert open_route["proposal"]["proposed_skill_id"].startswith("open.")


def test_soft_constraints_select_and_sla_slack(tmp_path, monkeypatch):
    path = tmp_path / "soft.json"
    monkeypatch.setenv("XCAGI_SOFT_CONSTRAINTS_PATH", str(path))
    save_soft_constraints(SoftConstraints(), path=path)
    decision = select_processor_by_cost(prefer="reflex")
    assert decision["mode"] == "soft_constraint"
    assert decision["selected"] in {"reflex", "subconscious", "conscious"}
    assert is_sla_hit_soft("conscious", 240.0, slack=1.25) is True
    assert is_sla_hit_soft("conscious", 900.0, slack=1.25) is False


def test_learning_feedback_reward_bounds():
    low = FeedbackEvent(kind="user_correction", success=False).reward()
    high = FeedbackEvent(kind="task_outcome", success=True, confidence=0.9).reward()
    assert 0.0 <= low <= 0.3
    assert high >= 0.8


def test_self_reflection_whitelist_and_promotion(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_REFLECTION_LEDGER", str(tmp_path / "reflection.jsonl"))
    monkeypatch.setenv("XCAGI_SOFT_CONSTRAINTS_PATH", str(tmp_path / "soft.json"))
    engine = SelfReflectionEngine()

    denied = engine.critique_and_propose(
        target="cognitive_architecture",
        critique="想重写处理器拓扑",
        proposal={"action": "rewrite"},
    )
    assert denied.stage == "rejected"
    assert "cognitive_architecture" in REFLECT_DENYLIST

    patch = engine.critique_and_propose(
        target="soft_constraints",
        critique="conscious 太慢，提高 latency 权重",
        proposal={"w_latency": 0.55},
    )
    assert patch.stage == "proposed"
    assert engine.advance(patch.patch_id, to_stage="shadow") is not None
    assert engine.advance(patch.patch_id, to_stage="canary") is not None
    promoted = engine.advance(patch.patch_id, to_stage="promoted")
    assert promoted is not None
    assert promoted.stage == "promoted"
    soft = json.loads(Path(tmp_path / "soft.json").read_text(encoding="utf-8"))
    assert soft["w_latency"] == pytest.approx(0.55)


def test_reflection_promotion_retries_only_unapplied_policy(tmp_path):
    from app.domain.neuro.evolution.evolution_handler import EvolutionHandler
    from app.neuro_bus.events.events_base import NeuroEvent

    handler = EvolutionHandler()

    def reflect(**payload):
        return asyncio.run(handler.handle(NeuroEvent("evolution.reflect", payload)))

    patch = reflect(
        target="soft_constraints", proposal={"w_cost": 0.37, "sla_ms": {"conscious": 150}}
    )["reflection"]
    patch_id = patch["patch_id"]
    for stage in ("shadow", "canary"):
        assert reflect(action="advance", patch_id=patch_id, to_stage=stage)["advanced"]

    # The real policy destination cannot accept a file until the operator repairs it.
    policy = tmp_path / "soft.json"
    policy.mkdir()
    promotion = {"action": "advance", "patch_id": patch_id, "to_stage": "promoted"}
    assert reflect(**promotion).get("advanced", False) is False
    assert SelfReflectionEngine().get_patch(patch_id).stage == "canary"
    policy.rmdir()

    assert reflect(**promotion)["advanced"] is True
    assert json.loads(policy.read_text(encoding="utf-8"))["w_cost"] == pytest.approx(0.37)
    assert json.loads(policy.read_text(encoding="utf-8"))["sla_ms"]["conscious"] == 150
    assert SelfReflectionEngine().get_patch(patch_id).stage == "promoted"
    # A late redelivery of the same event cannot overwrite a later policy decision.
    save_soft_constraints(SoftConstraints(w_cost=0.52), path=policy)
    ledger = tmp_path / "reflection.jsonl"
    before = ledger.read_bytes()
    assert reflect(**promotion)["reflection"]["stage"] == "promoted"
    assert json.loads(policy.read_text(encoding="utf-8"))["w_cost"] == pytest.approx(0.52)
    assert ledger.read_bytes() == before


def test_legacy_promotion_without_write_receipt_is_never_replayed(tmp_path):
    engine = SelfReflectionEngine()
    patch = engine.critique_and_propose(
        target="soft_constraints", critique="", proposal={"w_cost": 0.7}
    )
    legacy = {**patch.to_dict(), "stage": "promoted"}
    legacy.pop("policy_write_state")
    with (tmp_path / "reflection.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(legacy) + "\n")
    assert engine.advance(patch.patch_id, to_stage="promoted") is None
    assert not (tmp_path / "soft.json").exists()


def test_incomplete_promotion_cannot_overwrite_a_later_policy(tmp_path, monkeypatch):
    engine = SelfReflectionEngine()
    patch = engine.critique_and_propose(
        target="soft_constraints", critique="", proposal={"w_cost": 0.6}
    )
    for stage in ("shadow", "canary"):
        assert engine.advance(patch.patch_id, to_stage=stage)
    append = engine._append

    def interrupt_before_final_receipt(record):
        if record.stage == "promoted":
            raise OSError("final ledger write unavailable")
        append(record)

    monkeypatch.setattr(engine, "_append", interrupt_before_final_receipt)
    with pytest.raises(OSError):
        engine.advance(patch.patch_id, to_stage="promoted")
    reopened = SelfReflectionEngine()
    assert reopened.get_patch(patch.patch_id).policy_write_state == "pending"
    policy = tmp_path / "soft.json"
    assert json.loads(policy.read_text())["w_cost"] == pytest.approx(0.6)
    save_soft_constraints(SoftConstraints(w_cost=0.9), path=policy)
    assert reopened.advance(patch.patch_id, to_stage="promoted") is None
    assert json.loads(policy.read_text())["w_cost"] == pytest.approx(0.9)


@pytest.mark.parametrize(
    "damage", ["invalid_json", "torn_tail", "non_object", "no_identity", "no_delimiter", "middle"]
)
def test_damaged_reflection_ledger_never_replays_an_earlier_promotion(tmp_path, damage):
    engine = SelfReflectionEngine()
    patch = engine.critique_and_propose(
        target="soft_constraints", critique="", proposal={"w_cost": 0.6}
    )
    for stage in ("shadow", "canary"):
        assert engine.advance(patch.patch_id, to_stage=stage)
    ledger = tmp_path / "reflection.jsonl"
    policy = tmp_path / "soft.json"
    # A subsequent verified decision has changed the policy. The damaged
    # record may have contained a rejection or an already applied promotion.
    save_soft_constraints(SoftConstraints(w_cost=0.9), path=policy)
    rejected = json.dumps({**patch.to_dict(), "stage": "rejected"})
    rows = {
        "invalid_json": rejected[:-1] + "\n",
        "torn_tail": rejected[:30],
        "non_object": "[]\n",
        "no_identity": "{}\n",
        "no_delimiter": rejected,
        "middle": "{bad}\n" + rejected + "\n",
    }
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(rows[damage])
    originals = ledger.read_bytes(), policy.read_bytes()
    reopened = SelfReflectionEngine()
    assert reopened.get_patch(patch.patch_id) is None
    assert reopened.advance(patch.patch_id, to_stage="promoted") is None
    assert (ledger.read_bytes(), policy.read_bytes()) == originals


@pytest.mark.parametrize("original", ["{", '["future"]', '{"w_cost":"invalid"}', '{"future":3}'])
def test_invalid_existing_policy_is_preserved_during_promotion(tmp_path, original):
    engine = SelfReflectionEngine()
    patch = engine.critique_and_propose(
        target="soft_constraints", critique="", proposal={"w_cost": 0.7}
    )
    for stage in ("shadow", "canary"):
        assert engine.advance(patch.patch_id, to_stage=stage)
    policy = tmp_path / "soft.json"
    policy.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError):
        engine.advance(patch.patch_id, to_stage="promoted")
    assert policy.read_text(encoding="utf-8") == original
    assert SelfReflectionEngine().get_patch(patch.patch_id).policy_write_state == ""


@pytest.mark.parametrize(
    "proposal",
    [
        {},
        {"kind": "candidate_plan_selection", "acceptance": "BLOCKED"},
        {"w_cost": 0.5, "unexpected": "unused"},
        {"w_cost": True},
        {"w_cost": "0.5"},
        {"w_cost": -1},
        {"w_cost": float("inf")},
        {"w_cost": float("nan")},
        {"sla_ms": []},
        {"sla_ms": {}},
        {"sla_ms": {"nonexistent": 30}},
        {"sla_ms": {"conscious": 0}},
    ],
)
def test_only_executable_policy_updates_can_enter_the_write_journal(tmp_path, proposal):
    engine = SelfReflectionEngine()
    patch = engine.critique_and_propose(target="soft_constraints", critique="", proposal=proposal)
    for stage in ("shadow", "canary"):
        assert engine.advance(patch.patch_id, to_stage=stage)
    with pytest.raises(ValueError):
        engine.advance(patch.patch_id, to_stage="promoted")
    assert not (tmp_path / "soft.json").exists()
    assert SelfReflectionEngine().get_patch(patch.patch_id).policy_write_state == ""


def test_desktop_reflections_use_owner_data_and_ignore_packaged_history(tmp_path, monkeypatch):
    from app.domain.neuro.evolution import self_reflection
    from app.neuro_bus.routing import policy_paths

    bundle = tmp_path / "application"
    resources = bundle / "resources" / "routing_policies"
    resources.mkdir(parents=True)
    module = bundle / "app" / "domain" / "neuro" / "evolution" / "self_reflection.py"
    monkeypatch.setattr(self_reflection, "__file__", str(module))
    monkeypatch.setattr(policy_paths, "BUNDLED_POLICIES_DIR", resources)
    legacy = resources / "reflection_ledger.jsonl"
    monkeypatch.setenv("XCAGI_REFLECTION_LEDGER", str(legacy))
    packaged = SelfReflectionEngine().critique_and_propose(target="routing_policy", critique="seed")
    originals = {p.name: p.read_bytes() for p in resources.iterdir()}
    monkeypatch.delenv("XCAGI_REFLECTION_LEDGER")
    monkeypatch.delenv("XCAGI_ROUTING_POLICIES_DIR", raising=False)
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    data = tmp_path / "profile-a"
    monkeypatch.setenv("XCAGI_DATA_DIR", str(data))

    assert SelfReflectionEngine().get_patch(packaged.patch_id) is None
    assert not data.exists()

    def start(name):
        return SelfReflectionEngine().critique_and_propose(target="routing_policy", critique=name)

    with ThreadPoolExecutor(max_workers=2) as workers:
        patches = list(workers.map(start, ["first event", "second event"]))
    ledger = data / "data" / "routing_policies" / legacy.name
    ids = {p.patch_id for p in patches}
    assert {json.loads(row)["patch_id"] for row in ledger.read_text().splitlines()} == ids
    assert len(ids) == 2
    assert SelfReflectionEngine().advance(patches[0].patch_id, to_stage="shadow").stage == "shadow"

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "profile-b"))
    assert SelfReflectionEngine().get_patch(patches[0].patch_id) is None
    monkeypatch.setenv("XCAGI_DATA_DIR", str(data))
    assert SelfReflectionEngine().get_patch(patches[0].patch_id).stage == "shadow"
    assert {p.name: p.read_bytes() for p in resources.iterdir()} == originals
    # An explicitly selected historical file is still readable without any automatic import.
    monkeypatch.setenv("XCAGI_REFLECTION_LEDGER", str(legacy))
    assert SelfReflectionEngine().get_patch(packaged.patch_id).critique == "seed"


def test_existing_development_and_configured_reflection_ledgers_remain_in_place(
    tmp_path, monkeypatch
):
    from app.domain.neuro.evolution import self_reflection
    from app.neuro_bus.routing import policy_paths

    bundle = tmp_path / "development"
    policies = bundle / "resources" / "routing_policies"
    module = bundle / "app" / "domain" / "neuro" / "evolution" / "self_reflection.py"
    monkeypatch.setattr(self_reflection, "__file__", str(module))
    monkeypatch.setattr(policy_paths, "BUNDLED_POLICIES_DIR", policies)
    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "0")
    monkeypatch.delenv("XCAGI_ROUTING_POLICIES_DIR", raising=False)
    ledger = policies / "reflection_ledger.jsonl"
    monkeypatch.setenv("XCAGI_REFLECTION_LEDGER", str(ledger))
    patch = SelfReflectionEngine().critique_and_propose(target="routing_policy", critique="legacy")
    original = ledger.read_bytes()
    monkeypatch.delenv("XCAGI_REFLECTION_LEDGER")
    assert SelfReflectionEngine().get_patch(patch.patch_id).critique == "legacy"
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "configured"))
    found = SelfReflectionEngine().critique_and_propose(target="routing_policy", critique="new")
    assert SelfReflectionEngine().get_patch(found.patch_id).critique == "new"
    assert SelfReflectionEngine().get_patch(patch.patch_id) is None
    assert ledger.read_bytes() == original


def test_first_policy_write_preserves_bundle_seed(tmp_path, monkeypatch):
    from app.domain.neuro.cognition.plan_constraints import load_soft_constraints
    from app.neuro_bus.routing import policy_paths

    monkeypatch.delenv("XCAGI_SOFT_CONSTRAINTS_PATH")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    seed = bundle / "soft_constraints.json"
    seed.write_text('{"w_cost": 0.25}', encoding="utf-8")
    monkeypatch.setattr(policy_paths, "BUNDLED_POLICIES_DIR", bundle)
    monkeypatch.setenv("XCAGI_ROUTING_POLICIES_DIR", str(tmp_path / "user"))
    constraints = load_soft_constraints()
    assert constraints.w_cost == pytest.approx(0.25)
    constraints.w_cost = 0.3
    assert save_soft_constraints(constraints) == tmp_path / "user" / seed.name
    assert load_soft_constraints().w_cost == pytest.approx(0.3)
    assert seed.read_text(encoding="utf-8") == '{"w_cost": 0.25}'


def test_orchestrator_enriches_unknown_intent():
    orch = CognitiveOrchestrator()
    out = orch.enrich_intent_result(
        {"intent": "unk", "confidence": 0.1, "text": "订单为什么延期了缺货吗"},
        text="订单为什么延期了缺货吗",
        risk_level="high",
    )
    assert out["skill_route"]["status"] in {"skill_candidate", "skill_proposal"}
    assert out["counterfactual"] is not None
    assert out["path_suggestion"]["mode"] == "soft_constraint"


def test_intent_confirmation_uses_skill_candidate():
    from app.domain.shared_services.intent_confirmation_service import IntentConfirmationService

    svc = IntentConfirmationService()
    result = svc.check_and_build_prompt(
        {
            "final_intent": "unk",
            "raw_input": "帮客户发货出一张发货单",
            "slots": {},
            "domain": "generic",
        }
    )
    assert result["status"] in {"missing_slots", "complete", "unclear"}
    assert "skill_route" in result
