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


def _model_response(content: str):
    return {"choices": [{"message": {"content": content}}]}


def test_decision_routes_raw_tool_call_markup_to_enterprise():
    raw = "<tool_call><function=enterprise><parameter=task>查询模块和员工</parameter></function></tool_call>"
    decision = lane._decision(_model_response(raw))
    assert decision and decision["action"] == "enterprise"


def test_decision_routes_lookup_promise_to_enterprise():
    decision = lane._decision(_model_response(json.dumps({"action": "reply", "reply": "我这就去查，稍等。"}, ensure_ascii=False)))
    assert decision and decision["action"] == "enterprise"


def test_decision_keeps_normal_reply():
    decision = lane._decision(_model_response(json.dumps({"action": "reply", "reply": "好的，收到。"}, ensure_ascii=False)))
    assert decision == {"action": "reply", "reply": "好的，收到。"}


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


@pytest.mark.parametrize(
    "message, expected",
    [
        ("58 占 198 的百分之多少", "29.29%"),
        ("198 的 30% 是多少", "59.4"),
        ("计算 1+2*3", "1+2*3 = 7"),
        ("58 比 198 少百分之多少", "少约 70.71%"),
    ],
)
async def test_simple_math_answers_without_model_or_runtime(monkeypatch, message, expected):
    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    payload = await lane.direct_reply(Mock(), _body(message), _context())
    assert payload is not None and payload["success"] is True
    assert expected in payload["response"]
    assert payload["data"]["model_called"] is False
    call.assert_not_awaited()


async def test_local_admin_generate_image_returns_markdown_image(monkeypatch):
    from app.application import media_companion

    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    monkeypatch.setattr(
        media_companion,
        "generate_images",
        lambda context, prompt: (["data:image/png;base64,AAAA"], None),
    )
    payload = await lane.direct_reply(
        Mock(),
        _body("生成一张蓝色方块图片"),
        _context(_local_admin_request=True, local_user_id="1", tenant_id=1),
    )
    assert payload is not None and payload["success"] is True
    assert "![生成图片](data:image/png;base64,AAAA)" in payload["response"]
    assert payload["data"]["model_called"] is False
    call.assert_not_awaited()


async def test_local_admin_saves_and_sends_sticker(monkeypatch, tmp_path):
    import base64
    import io

    from PIL import Image

    from app.application import media_companion

    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    monkeypatch.setattr(media_companion, "get_app_data_dir", lambda: str(tmp_path))
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    saved = await lane.direct_reply(
        Mock(),
        _body("存表情包"),
        _context(
            _local_admin_request=True,
            local_user_id="1",
            tenant_id=1,
            multimodal_attachments=[{"kind": "image", "data_url": data_url}],
        ),
    )
    assert saved is not None and "已存为表情包" in saved["response"]
    sent = await lane.direct_reply(
        Mock(),
        _body("发表情包"),
        _context(_local_admin_request=True, local_user_id="1", tenant_id=1),
    )
    assert sent is not None and "![表情包](data:image/png;base64," in sent["response"]
    call.assert_not_awaited()


async def test_local_admin_saves_and_sends_video(monkeypatch, tmp_path):
    import base64

    from app.application import media_companion

    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    monkeypatch.setattr(media_companion, "get_app_data_dir", lambda: str(tmp_path))
    data_url = "data:video/mp4;base64," + base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode()
    saved = await lane.direct_reply(
        Mock(),
        _body("存视频"),
        _context(
            _local_admin_request=True,
            local_user_id="1",
            tenant_id=1,
            multimodal_attachments=[{"kind": "video", "data_url": data_url}],
        ),
    )
    assert saved is not None and "已存为视频" in saved["response"]
    sent = await lane.direct_reply(
        Mock(),
        _body("发视频"),
        _context(_local_admin_request=True, local_user_id="1", tenant_id=1),
    )
    assert sent is not None and "![视频](data:video/mp4;base64," in sent["response"]
    call.assert_not_awaited()


def test_generated_image_url_is_materialized_for_sending(monkeypatch):
    from app.application import media_companion
    from app.application.tools.workflow_tools import dispatch

    monkeypatch.setattr(
        dispatch,
        "execute_registered_workflow_tool",
        lambda name, action, params: {"success": True, "images": ["https://cdn.example/a.png"]},
    )
    monkeypatch.setattr(
        media_companion,
        "_fetch_image_data_url",
        lambda url: "data:image/png;base64,AAAA",
    )
    urls, error = media_companion.generate_images({"idempotency_key": "turn-1"}, "蓝色方块")
    assert error is None and urls == ["data:image/png;base64,AAAA"]


def test_router_prompt_keeps_pure_math_out_of_the_runtime():
    assert "纯算术" in lane._ROUTER_PROMPT
    assert "不转 enterprise" in lane._ROUTER_PROMPT


async def test_direct_model_retries_once_on_transient_timeout(monkeypatch):
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    _patch_answer(monkeypatch, "")
    call = AsyncMock(
        side_effect=[
            TimeoutError("slow"),
            {"choices": [{"message": {"content": '{"action":"reply","reply":"已经恢复。"}'}}]},
        ]
    )
    monkeypatch.setattr(PersonaLlmClient, "chat_completion", call)
    payload = await lane.direct_reply(Mock(), _body("你好"), _context())
    assert payload["success"] is True and payload["response"] == "已经恢复。"
    assert call.await_count == 2


async def test_direct_model_timeout_reports_after_one_retry(monkeypatch):
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    _patch_answer(monkeypatch, "")
    call = AsyncMock(side_effect=TimeoutError("slow"))
    monkeypatch.setattr(PersonaLlmClient, "chat_completion", call)
    payload = await lane.direct_reply(Mock(), _body("你好"), _context())
    assert payload["success"] is False
    assert payload["error_code"] == "model_request_timeout"
    assert "重试一次" in payload["response"]
    assert call.await_count == 2


async def test_direct_read_keeps_available_facts_when_another_read_fails(monkeypatch):
    from app.application.ai_chat.compat import direct_reply as lane

    async def observe(key, context):
        if key == "market":
            return {"counts": {"total": 3, "pending": 1, "listed": 2, "restricted": 0, "delisted": 0},
                    "source": "market_admin_catalog"}
        return {"error_code": "platform_read_timeout", "message": "交付接口长时间未响应，请稍后重试。"}

    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed",
                        lambda context: True)
    monkeypatch.setattr(lane, "_observe", observe)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
        lambda payload, **kwargs: {**payload, "run_id": "direct-run"},
    )
    payload = await lane._read_reply(
        _body("查一下交付情况"),
        _context(),
        {"action": "read", "queries": ["market", "delivery"]},
        None,
    )
    assert payload["success"] is False
    assert "商品总数 3" in payload["response"]
    assert "交付接口长时间未响应" in payload["response"]


async def test_direct_read_retries_once_on_transient_failure(monkeypatch):
    from app.application.tools.platform_read import valid_observation

    calls = []

    async def read(tool, action, params, context):
        calls.append(tool)
        if len(calls) == 1:
            raise TimeoutError("slow")
        result = {
            "success": True,
            "data": {
                "counts": {"total": 3, "pending": 1, "listed": 2, "restricted": 0, "delisted": 0},
                "source": "market_admin_catalog",
            },
        }
        assert valid_observation(tool, action, params, result)
        return result

    monkeypatch.setattr(
        "app.application.tools.platform_read.execute_platform_read", read
    )
    result = await lane._observe("market", {"user_id": "7", "local_user_id": 7})
    assert result["counts"]["total"] == 3
    assert calls == ["market", "market"]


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
        '{"action":"reply","reply":"   "}',
        '{"action":"reply","reply":"..."}',
        '{"action":"reply","reply":"…"}',
        '{"action":"reply","reply":"。。。 "}',
        '{"action":"reply","reply":"不超过80字的一句话回复"}',
        '{"action":"reply","reply":"这里填写真实回复正文"}',
        "...",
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
        '{"action":"reply","reply":NaN}',
        '{"action":"reply","reply":1e999}',
        '{"action":"reply","reply":"\\ud800"}',
        '{"action":"unknown","reply":"yes"}',
        None,
        {"action": "reply", "reply": "yes"},
    ],
)
async def test_direct_reply_rejects_broken_protocol(monkeypatch, content):
    _patch_answer(monkeypatch, content)
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


@pytest.mark.parametrize(
    "content, expected",
    [
        ('{"action":"reply","reply":"你好 🌱"}', "你好 🌱"),
        (' \n{"action":"reply","reply":"yes"}\t', "yes"),
        ('{"action":"reply","reply":"yes","extra":1}', "yes"),
        ('prefix {"action":"reply","reply":"yes"} suffix', "yes"),
        ('{"action":"reply","reply":"yes"} suffix', "yes"),
        ('```json\n{"action":"reply","reply":"yes"}\n```', "yes"),
        ('<think>先想想</think>```\n{"action":"reply","reply":"yes"}\n```', "yes"),
        ('{"reply":"yes"}', "yes"),
        ('{"content":"yes"}', "yes"),
        ("不是 JSON，直接回答", "不是 JSON，直接回答"),
        ("```\n纯文本答案\n```", "纯文本答案"),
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
@pytest.mark.parametrize("question", [
    "看视频", "看看我发的视频", "给我看看视频里有什么", "视频画面里发生了什么？", "收藏的视频里有什么？",
])
async def test_visual_turn_uses_ordered_pixels_and_drops_inline_data(monkeypatch, question):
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
    context = _context(_local_admin_request=True, local_user_id="1", tenant_id=1,
                       multimodal_attachments=[{"kind": "video", "data_url": "data:video/mp4;base64," + clip}])
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"ok"}')
    assert (await lane.direct_reply(Mock(), _body(question), context))["success"]
    parts = call.await_args.args[0][-1]["content"]
    frames = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
    assert len(frames) == 1
    board = Image.open(io.BytesIO(base64.b64decode(frames[0].split(",")[1])))
    pixels = [board.getpixel(xy) for xy in [(100, 72), (300, 72), (100, 188)]]
    assert "0.000s、0.333s、0.667s" in parts[-2]["text"]
    assert [rgb.index(max(rgb)) for rgb in pixels] == [0, 1, 2]
    assert clip not in str(context)


@pytest.mark.parametrize("command", ["存视频", "发视频"])
async def test_sampled_video_never_saved_or_sent_as_original(monkeypatch, command):
    call = _patch_answer(monkeypatch, "")
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    context = _context(_local_admin_request=True, local_user_id="1", tenant_id=1,
                       multimodal_attachments=[{"kind": "video", "analysis_only": True,
                                                "data_url": "data:video/webm;base64,AAAA"}])
    result = await lane.direct_reply(Mock(), _body(command), context)
    assert result["error_code"] == "video_preview_only"
    call.assert_not_called()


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


def _patch_market(monkeypatch, counts=None):
    if counts is None:
        counts = {"total": 198, "listed": 140, "pending": 0, "restricted": 0, "delisted": 58}
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    observe = AsyncMock(return_value={"counts": counts, "source": "market_admin_catalog"})
    monkeypatch.setattr(lane, "_observe", observe)
    return observe


async def _read_market(question, *, analysis=False, **kwargs):
    route = {"action": "read", "queries": ["market"], "analysis": analysis}
    return await lane._read_reply(_body(question), _context(), route, None, **kwargs)


@pytest.mark.asyncio
async def test_read_reply_computes_exact_difference_even_when_router_sets_analysis_false(monkeypatch):
    _patch_market(monkeypatch)
    llm_call = _patch_answer(monkeypatch, "should not be called")
    payload = await _read_market("在架和下架哪个多、多多少？", analysis=False)
    assert payload["success"] is True
    assert "商品总数 198，在架 140，待审 0，受限 0，下架 58。" in payload["response"]
    assert "在架更多，比下架多 82 个（140 - 58 = 82）。" in payload["response"]
    llm_call.assert_not_awaited()


@pytest.mark.parametrize(("question", "expected"), [
    ("非在架占比是多少？", "70%（70 / 100）"),
    ("在架和待审合起来占总数的百分之几？", "80%（80 / 100）"),
    ("在架和待审占比差多少个百分点？", "相差 20 个百分点"),
    ("在架商品数量是待审商品数量的百分之几？", "60%（30 / 50）"),
    ("审核中商品占上架商品的百分比是多少？", "166.67%（50 / 30）"),
    ("待审占受限的比例是多少？", "受限为 0，无法计算占比"),
    ("在架和待审分别占商品总数的百分之几？", "50%（50 / 100）"),
])
async def test_direct_market_ratio_uses_requested_denominator(monkeypatch, question, expected):
    counts = {"total": 100, "listed": 30, "pending": 50, "restricted": 0, "delisted": 20}
    call = _patch_answer(monkeypatch, '{"action":"read","queries":["market"],"analysis":true}')
    observe = _patch_market(monkeypatch, counts)
    monkeypatch.setattr(lane, "_capability_summary", lambda ctx: "")
    monkeypatch.setattr(lane, "_personal_recall", lambda *_: "")
    context = _context(_actor_authorization={"user_id": "7"})
    payload = await lane.direct_reply(Mock(), _body(question), context)
    assert payload["success"] and payload["data"]["lane"] == "direct_read"
    assert expected in payload["response"]
    observe.assert_awaited_once_with("market", context)
    call.assert_awaited_once()


@pytest.mark.parametrize(("question", "expected"), [
    ("失败任务是成功任务的百分之几", "66.67%（2 / 3）"),
    ("成功任务占失败任务的百分比", "150%（3 / 2）"),
    ("成功率和失败率相差多少个百分点", "相差 12.5 个百分点"),
    ("失败和成功任务的比例", ""),
    ("在架与上架合起来占比多少", ""),
    ("非在架和待审合计占比", ""),
    ("在架和待审占比比上月多多少个百分点", ""),
    ("在架和待审的占比是多少", ""),
])
def test_metric_operands_or_defer_to_analysis(question, expected):
    rows = {"tasks": {"checked": 8, "verified": 3, "failed": [{}, {}]},
            "market": {"counts": {"total": 200, "listed": 30, "pending": 50}}}
    answer = lane._deterministic_read_answer(question, rows)
    assert expected in answer if expected else not answer


async def test_task_rates_exclude_unfinished_and_unverified_success(monkeypatch):
    verified = {"status": "verified", "accepted": True}
    rows = [
        {"task_id": "ok", "status": "completed", "result_verification": verified},
        {"task_id": "legacy", "status": "completed"},
        {"task_id": "waiting", "status": "waiting_user"},
        {"task_id": "busy", "status": "running"},
        {"task_id": "lost", "status": "completed", "execution": {"state": "unknown"},
         "result_verification": verified},
        {"task_id": "failed", "status": "failed"},
    ]
    monkeypatch.setattr("app.application.tools.tasks.query_tasks",
                        lambda *_: {"success": True, "count": len(rows), "data": rows})
    monkeypatch.setattr("app.application.tools.platform_read.platform_read_allowed", lambda ctx: True)
    result = await lane._read_reply(_body("最近任务的成功率和失败率是多少？"), _context(),
                                    {"action": "read", "queries": ["tasks"]}, None)
    assert "已核验成功率 16.67%（1 / 6）" in result["response"]
    assert "失败率 16.67%（1 / 6）" in result["response"]


@pytest.mark.asyncio
async def test_read_reply_computes_exact_ratio_without_entering_enterprise(monkeypatch):
    _patch_market(monkeypatch)
    llm_call = _patch_answer(monkeypatch, "should not be called")
    payload = await _read_market("下架商品占总数的百分之几？", analysis=True)
    assert payload["success"] is True
    assert "下架 58 个，占商品总数 198 的 29.29%（58 / 198）。" in payload["response"]
    llm_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_reply_passes_history_and_derived_metrics_for_ellipsis_followup(monkeypatch):
    _patch_market(monkeypatch)
    llm_call = _patch_answer(monkeypatch, "在架更多，比下架多 82 个。")
    payload = await _read_market(
        "哪个多、多多少？",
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



async def test_trusted_local_admin_visual_uses_server_history_not_caller_payload(monkeypatch):
    import base64
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"图中是白色。"}')
    monkeypatch.setattr(
        "app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True
    )
    monkeypatch.setattr(
        "app.application.ai_chat.compat.persona.owned_recent_history",
        lambda owner, body: [{"role": "assistant", "content": "SERVER_HISTORY_MARK"}],
    )
    context = _context(
        recent_messages=[{"role": "user", "content": "CALLER_FORGED"}],
        _local_admin_request=True,
        local_user_id=1,
        multimodal_attachments=[{
            "kind": "image", "filename": "a.png", "mime_type": "image/png", "data_url": data_url
        }],
    )
    payload = await lane.direct_reply(Mock(), _body("图里有什么"), context)
    assert payload is not None and payload["success"] is True
    sent = str(call.await_args.args[0])
    assert "SERVER_HISTORY_MARK" in sent
    assert "CALLER_FORGED" not in sent

