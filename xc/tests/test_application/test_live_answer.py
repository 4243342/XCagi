import asyncio
import json

import pytest

from app.application import live_answer as live


def respond(monkeypatch, answer, question="手写订单怎么整理？"):
    async def completion(request, context, messages, **options):
        payload = json.loads(messages[1]["content"])
        assert "手写订单" in payload["公开资料"]
        assert "工具" not in options
        raw = json.dumps({"reply": answer}) if answer is not None else "invalid JSON"
        return {"choices": [{"message": {"content": raw}}]}

    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    monkeypatch.setattr(live, "_quick_completion", completion)
    return asyncio.run(live.live_answer(None, {}, question, []))


def test_spoken_text_and_citation_are_separate(monkeypatch):
    result = respond(monkeypatch, "数量不清楚请先核对[1]。")
    assert result == {"reply": "数量不清楚请先核对。", "sources": ["办公助手"]}


@pytest.mark.parametrize(
    "text",
    [
        None,
        "不带依据",
        "不存在的资料[98]",
        "特价九十九元[1]",
        "保证当天完成[1]",
        "请访问https://example.org[1]",
    ],
)
def test_invalid_or_unsafe_reply_never_spoken(monkeypatch, text):
    assert respond(monkeypatch, text) == {"skip": True}


def test_configured_empty_knowledge_does_not_fall_back(monkeypatch):
    async def empty(query):
        assert "之前的问题" in query
        return live.CitationTracker([])

    monkeypatch.setenv("XCAGI_ENTERPRISE_CS_KB_KEY", "configured")
    monkeypatch.setattr(live, "retrieve_product_knowledge", empty)
    assert asyncio.run(live.live_answer(None, {}, "这个呢", [("之前的问题", "答复")])) == {
        "skip": True
    }


def test_desktop_route_is_local_and_bounds_viewer_history(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.fastapi_routes import desktop_automation as routes
    from app.middleware.csrf import CSRFMiddleware

    api = FastAPI()
    api.add_middleware(CSRFMiddleware)
    api.include_router(routes.router)
    api.dependency_overrides[routes.get_logged_in_user] = lambda: {"id": 7}
    monkeypatch.setattr(routes, "request_runtime_context", lambda _: {"tenant_id": 9})

    async def answer(request, context, question, history):
        assert context == {"tenant_id": 9}
        assert question == "看不清呢" and history == [("手写单", "核对")]
        return {"reply": "请交人核对。", "sources": ["办公助手"]}

    monkeypatch.setattr(live, "live_answer", answer)

    async def post(ip, history, token="test-csrf"):
        transport = httpx.ASGITransport(app=api, client=(ip, 4321))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            return await client.post(
                "/api/desktop/automation/live-answer",
                json={"question": "看不清呢", "history": history},
                headers={"X-CSRF-Token": token} if token is not None else {},
                cookies={"csrf_token": "test-csrf"},
            )

    turns = [["手写单", "核对"]]
    assert asyncio.run(post("127.0.0.1", turns, None)).status_code == 403
    assert asyncio.run(post("127.0.0.1", turns, "wrong")).status_code == 403
    assert asyncio.run(post("192.0.2.1", turns)).status_code == 403
    assert asyncio.run(post("127.0.0.1", turns * 3)).status_code == 422
    assert asyncio.run(post("127.0.0.1", turns)).json()["sources"] == ["办公助手"]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("你们软件多少钱？", ("基础功能免费", "99元", "3000元", "999元起", "另计")),
        ("那定制呢", ("999元起", "总价")),
        ("是6800元吗", ("3000元",)),
        ("试用多少钱", ("99元", "30天", "100元AI")),
        ("AI怎么计费", ("用量", "另计")),
        ("标准版加上定制多少钱", ("3000元", "999元起", "另算")),
    ],
)
def test_public_prices_never_quote_chat(monkeypatch, query, expected):
    result = respond(monkeypatch, "特价6800元[1]", query)
    assert result["sources"] == ["XCAGI 商城公开价目表"]
    assert "6800" not in result["reply"] and len(result["reply"]) <= 80
    assert all(part in result["reply"] for part in expected)


def test_price_follows_custom_context_and_tracks_catalog(monkeypatch):
    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    data = dict(live.load_saas_plans_config())
    data["commercial_terms"] = dict(data["commercial_terms"], customization_from_cents=123450)
    monkeypatch.setattr(live, "load_saas_plans_config", lambda: data)
    history = [("能做定制吗", "可以。")]
    answer = asyncio.run(live.live_answer(None, {}, "多少钱", history))
    assert "1234.5元起" in answer["reply"] and "3000元" not in answer["reply"]
    data["plans"] = []
    assert asyncio.run(live.live_answer(None, {}, "多少钱", [])) == {"skip": True}
