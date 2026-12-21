import json

import pytest

from tests.fixtures.solution_catalog import CUSTOMER_QUESTION as CUSTOMER_QUESTION
from tests.fixtures.solution_catalog import _semantic_fixture as _semantic_fixture
from tests.fixtures.solution_catalog import catalogue as catalogue
from tests.test_catalog_auto_publish import signing_key as signing_key


def test_semantic_plan_accepts_requirement_id_and_numbered_summary_text():
    from modstore_server.solution_manifest import parse_semantic_plan

    questions = [CUSTOMER_QUESTION]
    data = _semantic_fixture(questions)
    data["context_sources"] = [{"requirement_id": 1, "reason": "行业与规模"}]
    data["summary_steps"] = ["1. 梳理生产流程", "2. 核对工单与库存"]
    _, summary = parse_semantic_plan(questions, json.dumps(data, ensure_ascii=False))
    assert summary == (1, 2)

    data["steps"][1]["requires"] = [{"step": 1, "reason": "先完成首步"}]
    requirements, _ = parse_semantic_plan(questions, json.dumps(data, ensure_ascii=False))
    assert "前置环节：1" in requirements

    data["context_sources"] = [{"id": 1, "text": "50人工厂的完整方案约束"}]
    data["summary_steps"] = [
        {"step": 1, "action": "梳理流程", "acceptance": "流程可核对"},
        {"step": 2, "action": "核对结果", "acceptance": "结果可验收"},
    ]
    data["steps"][1]["requires"] = [1, 2]
    requirements, summary = parse_semantic_plan(questions, json.dumps(data, ensure_ascii=False))
    assert summary == (1, 2)
    assert "前置环节：1" in requirements

    invalid = _semantic_fixture(questions)
    invalid["context_sources"] = [{"requirement_id": 1, "id": 2, "reason": "冲突编号"}]
    with pytest.raises(ValueError, match="引用"):
        parse_semantic_plan(questions, json.dumps(invalid, ensure_ascii=False))

    invalid = _semantic_fixture(questions)
    invalid["context_sources"] = [{"requirement_id": 1, "unexpected": "未知字段"}]
    with pytest.raises(ValueError, match="引用"):
        parse_semantic_plan(questions, json.dumps(invalid, ensure_ascii=False))


def test_planning_prompt_shows_integer_reference_arrays():
    from modstore_server.solution_manifest import semantic_planning_messages

    prompt = semantic_planning_messages([CUSTOMER_QUESTION])[0]["content"]
    assert "sources:[1]" in prompt
    assert "requires:[1,2]" in prompt
    assert "summary_steps:[1,2,8]" in prompt
    assert "禁止输出" in prompt and "requirement_id" in prompt


@pytest.mark.parametrize(
    "field,extra",
    [
        ("steps", "[]"),
        ("context_sources", "[99]"),
        ("action", '"直接调整库存"'),
        ("output", '"不生成差异表"'),
        ("acceptance", '"无需复核"'),
        ("search_terms", "[]"),
        ("requires", "[1]"),
        ("sources", "[99]"),
    ],
)
def test_plan_rejects_duplicate_fields_before_normalization(field, extra):
    from modstore_server.solution_manifest import parse_semantic_plan

    questions = [CUSTOMER_QUESTION]
    raw = json.dumps(_semantic_fixture(questions), ensure_ascii=False)
    key = f'"{field}":'
    duplicate = raw.replace(key, key + extra + "," + key, 1)
    with pytest.raises(ValueError, match="重复"):
        parse_semantic_plan(questions, duplicate)


def test_nested_duplicate_reference_never_appears_in_preview_or_final():
    from modstore_server.solution_manifest import parse_semantic_plan, streaming_workflow_intro

    questions = ["请核对库存。"]
    step = _semantic_fixture(questions)["steps"][0]
    header = '{"summary_steps":[1],"context_sources":[1],"steps":['
    step["sources"] = [{"id": 1, "reason": "库存来源"}]
    raw = header + json.dumps(step, ensure_ascii=False) + "]}"
    assert step["action"] in streaming_workflow_intro(questions, raw)
    assert parse_semantic_plan(questions, raw)[1] == (1,)
    duplicate = raw.replace('"id": 1', r'"id":99,"\u0069d":1')
    assert not streaming_workflow_intro(questions, duplicate)
    with pytest.raises(ValueError, match="重复"):
        parse_semantic_plan(questions, duplicate)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("recover", [False, True])
async def test_duplicate_plan_resets_preview_and_only_retries_once(
    catalogue, monkeypatch, stream, recover
):
    from fastapi import HTTPException

    from modstore_server import agent_butler_api as facade
    from modstore_server import agent_butler_api_merged as routes

    question = "请帮我设计一套仓库和订单核对方案"
    plan = _semantic_fixture([question])
    prefix = '{"summary_steps":[1],"context_sources":[1],"steps":['
    first = prefix + json.dumps(plan["steps"][0], ensure_ascii=False)
    valid = first + '],"delivery":' + json.dumps(plan["delivery"]) + "}"
    invalid = first + '],"context_sources":[1]}'
    calls, events = [], []

    async def dispatch(*args, **kwargs):
        calls.append(kwargs["response_format"])
        body = valid if recover and len(calls) == 2 else invalid
        return {"ok": True, "finish_reason": "stop", "content": body}

    async def dispatch_stream(*args, **kwargs):
        result = await dispatch(*args, **kwargs)
        yield {"type": "delta", "delta": first}
        yield {"type": "delta", "delta": result["content"][len(first) :]}
        yield {"type": "finish", "finish_reason": "stop"}

    monkeypatch.setattr(facade, "_resolve_corp_credentials", lambda *_: ("test", "model", "", None))
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    monkeypatch.setattr(facade, "chat_dispatch_stream", dispatch_stream)
    request = routes._public_planned_answer(
        catalogue,
        [question],
        False,
        lambda *_: None,
        events.append if stream else None,
        lambda: events.append("reset"),
    )
    if recover:
        result = await request
        assert result["manifest_draft"]["steps"]
    else:
        with pytest.raises(HTTPException) as error:
            await request
        assert error.value.status_code == 503
    assert calls == [{"type": "json_object"}] * 2
    if stream:
        assert events.count("reset") == (1 if recover else 2)
        if not recover:
            assert events[-1] == "reset"


@pytest.mark.parametrize(
    "tail",
    [
        ',"steps":[]}',
        ',"summary_steps":[99]}',
        ',"context_sources":[1]}',
        r',"\u0073teps":[]}',
        ',"unexpected":0}',
        ',"steps"',
        "}{}",
    ],
)
def test_preview_checks_entire_frame_after_last_step(tail):
    from modstore_server.solution_manifest import streaming_workflow_intro

    questions = ["请核对库存。"]
    step = _semantic_fixture(questions)["steps"][0]
    partial = '{"summary_steps":[1],"context_sources":[1],"steps":[' + json.dumps(step)
    for ending in ("", "]", "] \n } "):
        assert step["action"] in streaming_workflow_intro(questions, partial + ending)
    assert streaming_workflow_intro(questions, partial + "]" + tail) == ""
