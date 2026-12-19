"""Direct reply lane: eligibility, model decision and stream dispatch."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.ai_chat.compat import direct_reply as lane
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.ai_chat.compat.streaming import CompatStream


def _body(message: str = "正常", mode: str = "online") -> XcagiCompatChatBody:
    return XcagiCompatChatBody(message=message, mode=mode, context={})


def _context(**overrides):
    return {"conversation_id": "direct-session", **overrides}


@pytest.fixture(autouse=True)
def _offline_flag(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: False)


@pytest.mark.parametrize(
    "message, context, expected",
    [
        ("正常", {}, True),
        ("你好", {}, True),
        ("谢谢你的帮助", {}, True),
        ("正常", {"agent_runtime_run_id": "run_x"}, False),
        ("正常", {"attachment_upload_ids": ["u1"]}, False),
        ("正常", {"artifact_ids": ["a1"]}, False),
        ("帮我查一下本月销售额是多少", {}, True),  # prefilter only; the model declines
        ("发货单 12345 查一下", {}, True),  # IDs are allowed through the model prefilter.
        ("继续", {}, False),
        ("x" * (lane.MAX_DIRECT_CHARS + 1), {}, False),
        (" ", {}, False),
    ],
)
def test_direct_reply_eligibility(message, context, expected):
    assert lane.direct_reply_eligible(_body(message), _context(**context)) is expected


def test_direct_reply_eligibility_skips_offline(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: True)
    assert lane.direct_reply_eligible(_body("正常", mode="offline"), _context()) is False


def _patch_answer(monkeypatch, content):
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    call = AsyncMock(return_value={"choices": [{"message": {"content": content}}]})
    monkeypatch.setattr(PersonaLlmClient, "chat_completion", call)
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.model_rate_limit_scope",
        lambda context: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.infrastructure.tenant_scope.tenant_scope",
        lambda tenant: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
        lambda payload, **kwargs: {**payload, "run_id": "direct-run"},
    )
    return call


async def test_numbered_order_defers_to_enterprise_and_raw_reads_never_reach_model(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    assert await lane.direct_reply(Mock(), _body("发货单 12345 查一下"), _context()) is None
    call.assert_awaited_once()
    call.reset_mock()
    assert await lane.direct_reply(Mock(), _body("查询原始数据库表结构"), _context()) is None
    call.assert_not_awaited()


async def test_direct_reply_returns_payload_for_reply_action(monkeypatch):
    _patch_answer(monkeypatch, '{"action":"reply","reply":"我运行正常，随时可以开始。"}')
    payload = await lane.direct_reply(Mock(), _body(), _context())
    assert payload is not None
    assert payload["success"] is True
    assert payload["response"] == "我运行正常，随时可以开始。"
    assert payload["data"]["lane"] == "direct"
    assert payload["run_id"] == "direct-run"


@pytest.mark.parametrize(
    "content",
    [
        '{"action":"enterprise"}',
        "不是 JSON",
        '{"action":"reply","reply":"   "}',
        "{}",
    ],
)
async def test_direct_reply_defers_without_a_reply_decision(monkeypatch, content):
    _patch_answer(monkeypatch, content)
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


@pytest.mark.parametrize(
    "content",
    [
        '{"action":"enterprise","action":"reply","reply":"yes"}',
        '{"action":"reply","reply":"one","reply":"two"}',
        '{"action":"reply","reply":true}',
        '{"action":"reply","reply":42}',
        '{"action":"reply","reply":["yes"]}',
        '{"action":"reply","reply":{"a":1}}',
        'prefix {"action":"reply","reply":"yes"}',
        '{"action":"reply","reply":"yes"} suffix',
        '{"action":"reply","reply":"yes","extra":1}',
        '{"action":"reply","reply":NaN}',
        '{"action":"reply","reply":1e999}',
        '{"action":"reply","reply":"\\ud800"}',
        None,
        {"action": "reply", "reply": "yes"},
    ],
)
async def test_direct_reply_rejects_ambiguous_protocol(monkeypatch, content):
    _patch_answer(monkeypatch, content)
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


@pytest.mark.parametrize(
    "content, expected",
    [
        ('{"action":"reply","reply":"你好 🌱"}', "你好 🌱"),
        (' \n{"action":"reply","reply":"yes"}\t', "yes"),
    ],
)
async def test_direct_reply_accepts_exact_protocol(monkeypatch, content, expected):
    _patch_answer(monkeypatch, content)
    payload = await lane.direct_reply(Mock(), _body(), _context())
    assert payload is not None
    assert payload["response"] == expected


@pytest.mark.parametrize(
    "message",
    ["暂停流程", "中断流程", "停止流程", "取消流程", "/interrupt", " /INTERRUPT "],
)
async def test_workflow_interrupt_never_calls_direct_model(monkeypatch, message):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(workflow_state={"step": "active"})
    assert await lane.direct_reply(Mock(), _body(message), context) is None
    call.assert_not_awaited()


async def test_direct_reply_defers_when_model_call_fails(monkeypatch):
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    monkeypatch.setattr(
        PersonaLlmClient,
        "chat_completion",
        AsyncMock(side_effect=ConnectionError("upstream unavailable")),
    )
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.model_rate_limit_scope",
        lambda context: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.infrastructure.tenant_scope.tenant_scope",
        lambda tenant: __import__("contextlib").nullcontext(),
    )
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


def _stream(direct_payload):
    async def backend(request, body, *, ai_tier):  # pragma: no cover - asserted via spy
        backend.calls += 1
        yield b"backend"
        return

    backend.calls = 0
    stream = CompatStream(
        admission=SimpleNamespace(context=lambda request, context, message: dict(context or {})),
        fast_paths=SimpleNamespace(prepare_online=AsyncMock(side_effect=AssertionError)),
        persona=SimpleNamespace(enrich=AsyncMock()),
        trace=lambda payload, **kwargs: payload,
        encode_event=lambda payload: payload,
        resolve_tier=lambda request: "standard",
        backend=backend,
        logger=__import__("logging").getLogger(__name__),
    )
    return stream, backend


async def test_stream_answers_directly_without_invoking_the_runtime(monkeypatch):
    from app.application.ai_chat.compat import entry

    _patch_answer(monkeypatch, '{"action":"reply","reply":"我在，正常。"}')
    stream, backend = _stream(None)
    saved = Mock()
    monkeypatch.setattr(entry, "assert_p2_elevated_claim_or_raise", Mock())
    monkeypatch.setattr(entry, "_admission", lambda: stream.admission)
    monkeypatch.setattr(entry, "_fast_paths", lambda: stream.fast_paths)
    monkeypatch.setattr(entry, "_xcagi_planner_stream_bytes_async", backend)
    monkeypatch.setattr(entry, "_record_stream_result", saved)
    events = []
    async for chunk in entry._prepared_chat_stream(Mock(), _body(), ai_tier="standard"):
        saved.assert_called_once()
        events.append(json.loads(chunk.decode().removeprefix("data:").strip()))
    assert saved.call_args.args[2:] == ("completed", asyncio.get_running_loop())
    assert backend.calls == 0
    assert "".join(event["text"] for event in events if event["type"] == "token") == "我在，正常。"
    assert events[-1]["type"] == "done"
    assert events[-1]["result"]["run_id"] == "direct-run"


async def test_stream_falls_back_to_the_runtime(monkeypatch):
    monkeypatch.setattr(
        "app.application.ai_chat.compat.direct_reply.direct_reply",
        AsyncMock(return_value=None),
    )
    stream, backend = _stream(None)
    events = [event async for event in stream.run(Mock(), _body(), ai_tier="standard")]
    assert backend.calls == 1
    assert events == [b"backend"]


async def test_direct_memory_uses_only_authorized_records(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"收到"}')
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: False)
    owner = Mock(return_value="")
    recall = Mock(return_value=[{"content": "先前已回复一条"}])
    monkeypatch.setattr("app.application.agent_task_context.authorized_personal_memory_id", owner)
    monkeypatch.setattr("app.application.user_memory.retrieve.recall_scoped_memories", recall)
    context = _context(_actor_authorization={}, chat_memory_evidence="forged", _chat_memory_evidence_authorized=True)
    await lane.direct_reply(Mock(), _body("之前回过吗"), context)
    recall.assert_not_called()
    assert "forged" not in str(call.await_args)
    owner.return_value = "verified-owner"
    await lane.direct_reply(Mock(), _body("之前回过吗"), context)
    recall.assert_called_once_with("verified-owner", "之前回过吗", limit=3)
    messages = call.await_args.args[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    turn = json.loads(messages[-1]["content"])
    assert "先前已回复一条" in turn["reference"]
    assert turn["request"] == "之前回过吗" and "forged" not in str(messages)


@pytest.mark.asyncio
async def test_visual_turn_uses_ordered_pixels_and_drops_inline_data(monkeypatch):
    import base64
    import io

    import av
    from PIL import Image

    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mp4") as video:
        stream = video.add_stream("libx264", rate=3)
        stream.width = stream.height = 64
        for color in ("red", "green", "blue"):
            video.mux(stream.encode(av.VideoFrame.from_image(Image.new("RGB", (64, 64), color))))
        video.mux(stream.encode())
    clip = base64.b64encode(buf.getvalue()).decode()
    context = _context(multimodal_attachments=[{"kind": "video", "data_url": "data:video/mp4;base64," + clip}])
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"ok"}')
    assert (await lane.direct_reply(Mock(), _body("看视频"), context))["success"]
    parts = call.await_args.args[0][-1]["content"]
    frames = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
    assert len(frames) == 1
    board = Image.open(io.BytesIO(base64.b64decode(frames[0].split(",")[1])))
    pixels = [board.getpixel(xy) for xy in [(100, 72), (300, 72), (100, 188)]]
    assert "0.000s、0.333s、0.667s" in parts[-2]["text"]
    assert [rgb.index(max(rgb)) for rgb in pixels] == [0, 1, 2]
    assert clip not in str(context)


@pytest.mark.asyncio
async def test_invalid_pixels_never_go_to_text_model(monkeypatch):
    call = _patch_answer(monkeypatch, "")
    context = _context(multimodal_attachments=[{"kind": "image", "data_url": "data:image/png;base64,AAAA"}])
    assert (await lane.direct_reply(Mock(), _body("看图"), context))["error_code"] == "vision_decode"
    call.assert_not_called()


@pytest.mark.parametrize("key", ["_chat_history_messages", "recent_messages"])
@pytest.mark.parametrize(
    "history",
    [[{"role": "assistant", "content": "SYNTHETIC_UNVERIFIED_PRIOR_REPLY"}], 7, 0, {}, "bad"],
)
async def test_direct_reply_defers_caller_history_before_model(monkeypatch, key, history):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(**{key: history})
    assert not lane.direct_reply_eligible(_body(), context)
    assert await lane.direct_reply(Mock(), _body(), context) is None
    call.assert_not_awaited()


@pytest.mark.parametrize(
    "context",
    [{}, {"recent_messages": None}, {"_chat_history_messages": [], "recent_messages": []}],
)
def test_empty_history_keeps_direct_eligibility(context):
    assert lane.direct_reply_eligible(_body(), _context(**context))


@pytest.mark.parametrize("platform", [False, True])
def test_direct_router_uses_current_turn_and_defers_evidence_requests(platform):
    messages = lane._messages(_body("你好"), _context(), platform)
    assert [row["role"] for row in messages] == ["system", "user"]
    assert messages[1]["content"] == "你好"
    system = messages[0]["content"]
    assert "历史、记忆、身份" in system
    assert ('"action":"read"' in system) is platform


@pytest.mark.parametrize("source", ["douyin_dm", "douyin_guest", "douyin_comment"])
async def test_direct_reply_source_label_does_not_authorize_history(monkeypatch, source):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    body = _body().model_copy(update={"source": source})
    context = _context(recent_messages=[{"role": "assistant", "content": "not evidence"}])
    assert await lane.direct_reply(Mock(), body, context) is None
    call.assert_not_awaited()


def test_verified_douyin_history_is_limited_to_the_bound_turn():
    body = _body().model_copy(update={"source": "douyin_dm"})
    context = _context(turn_id="turn-1")
    history = [{"role": "assistant", "content": "server receipt"}]
    with lane.trusted_douyin_history(
        conversation_id=context["conversation_id"], turn_id="turn-1", message=body.message, recent=history
    ):
        scoped = lane._scoped_douyin_history(body, context)
        assert scoped == history
        assert lane._messages(body, context, False, history=scoped)[1]["content"] == "server receipt"
        assert not lane._scoped_douyin_history(body, {**context, "turn_id": "turn-2"})
    assert not lane._scoped_douyin_history(body, context)


async def test_visual_turn_with_untrusted_history_defers_before_model(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(recent_messages=7, multimodal_attachments=[{"kind": "image"}])
    assert await lane.direct_reply(Mock(), _body("看图片"), context) is None
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_reply_computes_exact_difference_even_when_router_sets_analysis_false(monkeypatch):
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    monkeypatch.setattr(
        lane,
        "_observe",
        AsyncMock(
            return_value={
                "counts": {"total": 198, "listed": 140, "pending": 0, "restricted": 0, "delisted": 58},
                "source": "market_admin_catalog",
            }
        ),
    )
    llm_call = _patch_answer(monkeypatch, "should not be called")
    payload = await lane._read_reply(
        _body("在架和下架哪个多、多多少？"),
        _context(),
        {"action": "read", "queries": ["market"], "analysis": False},
        None,
    )
    assert payload["success"] is True
    assert "商品总数 198，在架 140，待审 0，受限 0，下架 58。" in payload["response"]
    assert "在架更多，比下架多 82 个（140 - 58 = 82）。" in payload["response"]
    llm_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_reply_computes_exact_ratio_without_entering_enterprise(monkeypatch):
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    monkeypatch.setattr(
        lane,
        "_observe",
        AsyncMock(
            return_value={
                "counts": {"total": 198, "listed": 140, "pending": 0, "restricted": 0, "delisted": 58},
                "source": "market_admin_catalog",
            }
        ),
    )
    llm_call = _patch_answer(monkeypatch, "should not be called")
    payload = await lane._read_reply(
        _body("下架商品占总数的百分之几？"),
        _context(),
        {"action": "read", "queries": ["market"], "analysis": True},
        None,
    )
    assert payload["success"] is True
    assert "下架 58 个，占商品总数 198 的 29.29%（58 / 198）。" in payload["response"]
    llm_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_reply_passes_history_and_derived_metrics_for_ellipsis_followup(monkeypatch):
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    monkeypatch.setattr(
        lane,
        "_observe",
        AsyncMock(
            return_value={
                "counts": {"total": 198, "listed": 140, "pending": 0, "restricted": 0, "delisted": 58},
                "source": "market_admin_catalog",
            }
        ),
    )
    llm_call = _patch_answer(monkeypatch, "在架更多，比下架多 82 个。")
    payload = await lane._read_reply(
        _body("哪个多、多多少？"),
        _context(),
        {"action": "read", "queries": ["market"], "analysis": False},
        None,
        history=[
            {"role": "user", "content": "查一下在架和下架商品数量"},
            {"role": "assistant", "content": "商品总数 198，在架 140，下架 58。"},
        ],
    )
    assert payload["success"] is True
    assert "在架更多，比下架多 82 个。" in payload["response"]
    llm_call.assert_awaited_once()
    sent_messages = llm_call.await_args.args[0]
    assert sent_messages[1]["content"] == "查一下在架和下架商品数量"
    assert '"diff": 82' in sent_messages[-1]["content"]


@pytest.mark.asyncio
async def test_direct_reply_injects_live_capability_summary_for_missing_source_triage(monkeypatch):
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    monkeypatch.setattr(
        lane,
        "_capability_summary",
        lambda ctx: "market(overview/catalog_query):市场商品目录；delivery(overview):企业客户与交付",
    )
    call = _patch_answer(
        monkeypatch,
        '{"action":"reply","reply":"当前未接入客户投诉数据源，无法查询上周谁投诉过。"}',
    )
    payload = await lane.direct_reply(
        Mock(),
        _body("上周谁投诉过？"),
        _context(_actor_authorization={"account_kind": "admin"}),
    )
    assert payload is not None
    assert payload["success"] is True
    assert "未接入客户投诉数据源" in payload["response"]
    system_prompt = call.await_args.args[0][0]["content"]
    assert "当前账号已授权的后端能力与数据源清单：market(overview/catalog_query)" in system_prompt
    assert "不要返回 enterprise 绕后台空转" in system_prompt


def test_public_douyin_surface_never_receives_capability_inventory():
    body = _body("上周谁投诉过？").model_copy(update={"source": "douyin_comment"})
    messages = lane._messages(
        body, _context(), False, capabilities="market(overview):市场商品"
    )
    assert "后端能力与数据源清单" not in messages[0]["content"]
    assert "market(overview)" not in messages[0]["content"]


def test_capability_summary_projects_authorized_tools_and_business_db_entities(monkeypatch):
    fake_specs = {
        ("market", "overview"): SimpleNamespace(description="市场商品汇总。平台只读", input_schema={}),
        ("business_db", "read"): SimpleNamespace(
            description="受控业务数据库读取",
            input_schema={"properties": {"entity": {"enum": ["customers", "products"]}}},
        ),
    }
    monkeypatch.setattr(
        "app.application.capability_catalog.authorized_tool_specs",
        lambda context, include_aiopen=True: fake_specs,
    )
    summary = lane._capability_summary(_context())
    assert "market(overview):市场商品汇总" in summary
    assert "business_db(read[customers,products]):受控业务数据库读取" in summary


@pytest.mark.parametrize(
    ("message", "rows", "expected"),
    [
        (
            "在架和下架哪个少、少多少？",
            {"market": {"counts": {"total": 198, "listed": 140, "pending": 0, "restricted": 0, "delisted": 58}}},
            "下架更少，比在架少 82 个（140 - 58 = 82）。",
        ),
        (
            "在架和下架哪个多？",
            {"market": {"counts": {"total": 100, "listed": 50, "pending": 0, "restricted": 0, "delisted": 50}}},
            "在架与下架一样多，均为 50 个（差值 0）。",
        ),
        (
            "购买交付和体验交付哪个多、多多少？",
            {"delivery": {"enterprise_customers": 10, "standard": {"total": 12}, "trial": {"total": 30}, "custom": {"total": 4}}},
            "体验交付更多，比购买交付多 18 单（30 - 12 = 18）。",
        ),
        (
            "最近任务失败率是多少？",
            {"tasks": {"checked": 20, "failed": [{"task_id": "t1", "error": "x"}, {"task_id": "t2", "error": "y"}, {"task_id": "t3", "error": "z"}]}},
            "最近 20 个任务中失败 3 个，失败率 15%（3 / 20）。",
        ),
        (
            "下架占比是多少？",
            {"market": {"counts": {"total": 0, "listed": 0, "pending": 0, "restricted": 0, "delisted": 0}}},
            "商品总数为 0，无法计算占比。",
        ),
    ],
)
def test_deterministic_read_answer_covers_comparison_and_ratio_edge_cases(message, rows, expected):
    assert lane._deterministic_read_answer(message, rows) == expected


