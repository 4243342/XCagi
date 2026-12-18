"""测试 web_search/service 模块 - 联网搜索服务。"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

import pytest

from app.infrastructure.web_search.service import (
    WebSearchHit,
    _rate_allow,
    _truncate,
    kitten_web_search,
)


class TestWebSearchHit:
    """测试 WebSearchHit 数据类。"""

    def test_create_hit(self):
        hit = WebSearchHit(title="Test", url="https://example.com", snippet="A snippet")
        assert hit.title == "Test"
        assert hit.url == "https://example.com"
        assert hit.snippet == "A snippet"

    def test_frozen(self):
        hit = WebSearchHit(title="T", url="U", snippet="S")
        with pytest.raises(AttributeError):
            hit.title = "new"


class TestTruncate:
    """测试 _truncate 辅助函数。"""

    def test_short_string_unchanged(self):
        assert _truncate("hello", 10) == "hello"

    def test_exact_length_unchanged(self):
        assert _truncate("12345", 5) == "12345"

    def test_long_string_truncated(self):
        result = _truncate("1234567890", 5)
        assert len(result) == 5
        assert result.endswith("…")

    def test_none_input(self):
        assert _truncate(None, 10) == ""

    def test_empty_string(self):
        assert _truncate("", 10) == ""

    def test_strips_whitespace(self):
        assert _truncate("  hello  ", 10) == "hello"

    def test_truncate_after_strip(self):
        assert _truncate("  hello world  ", 6) == "hello…"


class TestRateAllow:
    """测试速率限制。"""

    def test_first_request_allowed(self):
        from app.infrastructure.web_search import service as mod

        old = mod._rate_buckets.copy()
        mod._rate_buckets.clear()
        try:
            assert _rate_allow("user1") is True
        finally:
            mod._rate_buckets = old

    def test_rate_limit_enforced(self):
        from app.infrastructure.web_search import service as mod

        old = mod._rate_buckets.copy()
        mod._rate_buckets.clear()
        try:
            for _ in range(mod._RATE_MAX_PER_USER):
                assert _rate_allow("user2") is True
            assert _rate_allow("user2") is False
        finally:
            mod._rate_buckets = old

    def test_different_users_independent(self):
        from app.infrastructure.web_search import service as mod

        old = mod._rate_buckets.copy()
        mod._rate_buckets.clear()
        try:
            for _ in range(mod._RATE_MAX_PER_USER):
                _rate_allow("user_a")
            assert _rate_allow("user_b") is True
        finally:
            mod._rate_buckets = old


class TestKittenWebSearch:
    """测试 kitten_web_search 主函数。"""

    @pytest.mark.asyncio
    async def test_unconfigured_provider(self):
        with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": ""}, clear=False):
            result = await kitten_web_search("test query")
            assert result["success"] is False
            assert "未配置" in result["message"]

    @pytest.mark.asyncio
    async def test_disabled_provider(self):
        for val in ("none", "off", "0", "false"):
            with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": val}, clear=False):
                result = await kitten_web_search("test query")
                assert result["success"] is False

    @pytest.mark.asyncio
    async def test_empty_query(self):
        with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": "tavily"}, clear=False):
            result = await kitten_web_search("")
            assert result["success"] is False
            assert "查询为空" in result["message"]

    @pytest.mark.asyncio
    async def test_blank_query(self):
        with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": "tavily"}, clear=False):
            result = await kitten_web_search("   ")
            assert result["success"] is False
            assert "查询为空" in result["message"]

    @pytest.mark.asyncio
    async def test_tavily_missing_key(self):
        with patch.dict(
            os.environ, {"WEB_SEARCH_PROVIDER": "tavily", "TAVILY_API_KEY": ""}, clear=False
        ):
            result = await kitten_web_search("test")
            assert result["success"] is False
            assert "TAVILY_API_KEY" in result["message"]

    @pytest.mark.asyncio
    async def test_serpapi_missing_key(self):
        with patch.dict(
            os.environ, {"WEB_SEARCH_PROVIDER": "serpapi", "SERPAPI_API_KEY": ""}, clear=False
        ):
            result = await kitten_web_search("test")
            assert result["success"] is False
            assert "SERPAPI_API_KEY" in result["message"]

    @pytest.mark.asyncio
    async def test_auto_mode_no_keys(self):
        with patch.dict(
            os.environ,
            {"WEB_SEARCH_PROVIDER": "auto", "TAVILY_API_KEY": "", "SERPAPI_API_KEY": ""},
            clear=False,
        ):
            result = await kitten_web_search("test")
            assert result["success"] is False
            assert "auto" in result["message"]

    @pytest.mark.asyncio
    async def test_unknown_provider(self):
        with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": "bing"}, clear=False):
            result = await kitten_web_search("test")
            assert result["success"] is False
            assert "未知" in result["message"]

    @pytest.mark.asyncio
    async def test_query_truncation(self):
        long_query = "x" * 500
        with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": ""}, clear=False):
            result = await kitten_web_search(long_query)
            assert result["success"] is False

    @pytest.mark.asyncio
    async def test_tavily_search_success(self):
        mock_hits = [WebSearchHit(title="T", url="https://example.com", snippet="S")]
        with patch.dict(
            os.environ,
            {"WEB_SEARCH_PROVIDER": "tavily", "TAVILY_API_KEY": "test-key"},
            clear=False,
        ):
            with patch(
                "app.infrastructure.web_search.service._tavily_search",
                new_callable=AsyncMock,
                return_value=mock_hits,
            ):
                result = await kitten_web_search("test query")
                assert result["success"] is True
                assert len(result["hits"]) == 1
                assert result["provider"] == "tavily"

    @pytest.mark.asyncio
    async def test_serpapi_search_success(self):
        mock_hits = [WebSearchHit(title="T", url="https://example.com", snippet="S")]
        with patch.dict(
            os.environ,
            {"WEB_SEARCH_PROVIDER": "serpapi", "SERPAPI_API_KEY": "test-key"},
            clear=False,
        ):
            with patch(
                "app.infrastructure.web_search.service._serpapi_search",
                new_callable=AsyncMock,
                return_value=mock_hits,
            ):
                result = await kitten_web_search("test query")
                assert result["success"] is True
                assert result["provider"] == "serpapi"

    @pytest.mark.asyncio
    async def test_auto_prefers_tavily(self):
        mock_hits = [WebSearchHit(title="T", url="https://example.com", snippet="S")]
        with patch.dict(
            os.environ,
            {"WEB_SEARCH_PROVIDER": "auto", "TAVILY_API_KEY": "key", "SERPAPI_API_KEY": "key"},
            clear=False,
        ):
            with patch(
                "app.infrastructure.web_search.service._tavily_search",
                new_callable=AsyncMock,
                return_value=mock_hits,
            ):
                result = await kitten_web_search("test")
                assert result["success"] is True
                assert result["provider"] == "tavily"

    @pytest.mark.asyncio
    async def test_auto_falls_back_to_serpapi(self):
        mock_hits = [WebSearchHit(title="T", url="https://example.com", snippet="S")]
        with patch.dict(
            os.environ,
            {"WEB_SEARCH_PROVIDER": "auto", "TAVILY_API_KEY": "", "SERPAPI_API_KEY": "key"},
            clear=False,
        ):
            with patch(
                "app.infrastructure.web_search.service._serpapi_search",
                new_callable=AsyncMock,
                return_value=mock_hits,
            ):
                result = await kitten_web_search("test")
                assert result["success"] is True
                assert result["provider"] == "serpapi"

    @pytest.mark.asyncio
    async def test_max_results_clamped(self):
        with patch.dict(os.environ, {"WEB_SEARCH_PROVIDER": ""}, clear=False):
            result = await kitten_web_search("test", max_results=100)
            assert result["success"] is False

    @pytest.mark.asyncio
    async def test_search_exception_handled(self):
        with patch.dict(
            os.environ,
            {"WEB_SEARCH_PROVIDER": "tavily", "TAVILY_API_KEY": "key"},
            clear=False,
        ):
            with patch(
                "app.infrastructure.web_search.service._tavily_search",
                new_callable=AsyncMock,
                side_effect=ConnectionError("network error"),
            ):
                result = await kitten_web_search("test")
                assert result["success"] is False
                assert "network error" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "bad", "2.5", "x" * 5000])
@pytest.mark.parametrize("scoped", [False, True])
async def test_invalid_result_limit_returns_failure_without_search(monkeypatch, bad, scoped):
    from app.infrastructure.web_search import service

    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "fixture")
    monkeypatch.setenv("WEB_SEARCH_MAX_RESULTS", bad)
    provider = AsyncMock()
    monkeypatch.setattr(service, "_tavily_search", provider)
    kwargs = {"include_domains": ["example.org"]} if scoped else {}
    result = await kitten_web_search("query", **kwargs)
    assert not result["success"] and result["hits"] == []
    assert result["message"] == "WEB_SEARCH_MAX_RESULTS 配置无效，未执行联网检索。"
    if scoped:
        assert result["scope"] == {
            "status": "unavailable",
            "requested": ["example.org"],
            "used": [],
        }
    provider.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError("invalid receipt"), ConnectionError("offline")])
async def test_auto_serpapi_failure_identifies_selected_provider(monkeypatch, error):
    from app.infrastructure.web_search import service

    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "auto")
    monkeypatch.setenv("TAVILY_API_KEY", "")
    monkeypatch.setenv("SERPAPI_API_KEY", "fixture")
    monkeypatch.delenv("WEB_SEARCH_MAX_RESULTS", raising=False)
    monkeypatch.setattr(service, "_rate_buckets", {})
    provider = AsyncMock(side_effect=error)
    monkeypatch.setattr(service, "_serpapi_search", provider)
    result = await kitten_web_search("query")
    assert not result["success"] and result["hits"] == []
    assert result["provider"] == "serpapi"
    provider.assert_awaited_once_with("query", "fixture", 5)


@pytest.mark.asyncio
async def test_explicit_result_limit_still_overrides_environment(monkeypatch):
    from app.infrastructure.web_search import service

    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "fixture")
    monkeypatch.setenv("WEB_SEARCH_MAX_RESULTS", "bad")
    monkeypatch.setattr(service, "_rate_buckets", {})
    provider = AsyncMock(return_value=[])
    monkeypatch.setattr(service, "_tavily_search", provider)
    result = await kitten_web_search("query", max_results=2)
    assert result["success"]
    provider.assert_awaited_once_with("query", "fixture", 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [401, 429, 503, "connect", "timeout"])
async def test_serpapi_http_failure_receipt_omits_request_details(monkeypatch, caplog, failure):
    import httpx

    from app.infrastructure.web_search import service

    fixture_key = "synthetic-fixture-key"
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "serpapi")
    monkeypatch.setenv("SERPAPI_API_KEY", fixture_key)
    monkeypatch.delenv("WEB_SEARCH_MAX_RESULTS", raising=False)
    monkeypatch.setattr(service, "_rate_buckets", {})
    real_client = httpx.AsyncClient

    def handler(request):
        assert request.url.params["api_key"] == fixture_key
        if failure == "connect":
            raise httpx.ConnectError("synthetic " + fixture_key, request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic " + fixture_key, request=request)
        return httpx.Response(failure, json={"error": "synthetic"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    result = await kitten_web_search("query")
    assert not result["success"] and result["hits"] == []
    assert result["provider"] == "serpapi"
    assert fixture_key not in result["message"]
    assert all(
        fixture_key not in record.getMessage()
        for record in caplog.records
        if record.name == service.__name__
    )
    if isinstance(failure, int):
        assert str(failure) in result["message"]


@pytest.fixture
def provider_text_rows(monkeypatch):
    import json

    import httpx

    from app.infrastructure.web_search import service

    real_client = httpx.AsyncClient

    def setup(name, rows):
        key = "results" if name == "tavily" else "organic_results"

        def handler(request):
            # Escaped JSON can carry isolated surrogates that httpx json= rejects locally.
            return httpx.Response(
                200,
                content=json.dumps({key: rows}, ensure_ascii=True).encode("ascii"),
                headers={"Content-Type": "application/json"},
            )

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
        )
        return getattr(service, f"_{name}_search")

    return setup


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,field",
    [
        ("tavily", "title"),
        ("tavily", "content"),
        ("tavily", "raw_content"),
        ("serpapi", "title"),
        ("serpapi", "snippet"),
    ],
)
@pytest.mark.parametrize("value", [{"unexpected": "text"}, ["text"], False, 0])
async def test_non_text_provider_member_is_not_evidence(provider_text_rows, name, field, value):
    key = "url" if name == "tavily" else "link"
    call = provider_text_rows(name, [{key: "https://example.org/bad", field: value}])
    with pytest.raises(ValueError, match="未取得可核对的结果"):
        await call("q", "fixture", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,field", [("tavily", "content"), ("serpapi", "snippet")])
async def test_malformed_text_does_not_consume_hit_limit(provider_text_rows, name, field, caplog):
    key = "url" if name == "tavily" else "link"
    call = provider_text_rows(
        name,
        [
            {key: "https://example.org/bad", field: ["bad"]},
            {key: "https://example.org/good", field: "good"},
        ],
    )
    hits = await call("q", "fixture", 1)
    assert len(hits) == 1 and hits[0].snippet == "good"
    assert "discarded 1 malformed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name,field", [("tavily", "content"), ("serpapi", "snippet")])
async def test_optional_text_remains_compatible(provider_text_rows, name, field):
    key = "url" if name == "tavily" else "link"
    call = provider_text_rows(
        name,
        [
            {key: "https://example.org/a", "title": None, field: None},
            {key: "https://example.org/b", "title": " title ", field: " text "},
        ],
    )
    hits = await call("q", "fixture", 5)
    assert [(h.title, h.snippet) for h in hits] == [
        ("https://example.org/a", ""),
        ("title", "text"),
    ]


@pytest.mark.asyncio
async def test_text_fallback_preserves_source_scope(provider_text_rows):
    call = provider_text_rows(
        "tavily",
        [
            {"url": "https://other.org", "content": "outside"},
            {"url": "https://example.org", "content": "", "raw_content": "raw"},
        ],
    )
    hits = await call("q", "fixture", 5, include_domains=("example.org",))
    assert len(hits) == 1 and hits[0].snippet == "raw"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,scoped", [("tavily", False), ("tavily", True), ("serpapi", False)])
async def test_overlong_provider_url_is_not_truncated_evidence(provider_text_rows, name, scoped):
    key = "url" if name == "tavily" else "link"
    prefix = "https://example.org/?record="
    exact = prefix + "x" * (500 - len(prefix))
    overlong = exact + "y"
    options = {"include_domains": ("example.org",)} if scoped else {}
    call = provider_text_rows(name, [{key: overlong}])
    with pytest.raises(ValueError, match="未取得可核对的结果"):
        await call("q", "fixture", 5, **options)

    call = provider_text_rows(name, [{key: overlong}, {key: exact}])
    hits = await call("q", "fixture", 1, **options)
    assert [hit.url for hit in hits] == [exact]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,field",
    [
        ("tavily", "url"),
        ("tavily", "title"),
        ("tavily", "content"),
        ("tavily", "raw_content"),
        ("serpapi", "link"),
        ("serpapi", "title"),
        ("serpapi", "snippet"),
    ],
)
@pytest.mark.parametrize("bad", ["\ud800", "\udfff"])
async def test_invalid_unicode_provider_member_is_not_evidence(provider_text_rows, name, field, bad):
    key = "url" if name == "tavily" else "link"
    row = {key: "https://example.org/a"}
    row[field] = "https://example.org/" + bad if field == key else bad
    call = provider_text_rows(name, [row])
    options = {"include_domains": ("example.org",)} if name == "tavily" else {}
    with pytest.raises(ValueError, match="未取得可核对的结果"):
        await call("q", "fixture", 5, **options)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,field", [("tavily", "content"), ("serpapi", "snippet")])
async def test_invalid_unicode_does_not_consume_hit_limit(provider_text_rows, name, field):
    from dataclasses import asdict

    from starlette.responses import JSONResponse

    key = "url" if name == "tavily" else "link"
    call = provider_text_rows(
        name,
        [
            {key: "https://example.org/bad", field: "\ud800"},
            {key: "https://example.org/正", "title": "中文🙂", field: "有效🧪"},
        ],
    )
    hits = await call("q", "fixture", 1)
    assert [hit.url for hit in hits] == ["https://example.org/正"]
    assert "有效🧪" in JSONResponse([asdict(hit) for hit in hits]).body.decode("utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("name,field", [("tavily", "content"), ("serpapi", "snippet")])
async def test_valid_unicode_and_empty_provider_text_remain_compatible(provider_text_rows, name, field):
    from dataclasses import asdict

    from starlette.responses import JSONResponse

    key = "url" if name == "tavily" else "link"
    call = provider_text_rows(
        name,
        [
            {key: "https://example.org/中文", field: "文字🙂", "title": None},
            {key: "https://example.org/empty"},
        ],
    )
    hits = await call("q", "fixture", 5)
    assert len(hits) == 2
    assert hits[0].snippet == "文字🙂" and hits[1].snippet == ""
    assert JSONResponse([asdict(hit) for hit in hits]).body.decode("utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("name,key", [("tavily", "url"), ("serpapi", "link")])
async def test_invalid_unicode_provider_url_query_is_not_evidence(provider_text_rows, name, key):
    call = provider_text_rows(name, [{key: "https://example.org/a?q=\ud800"}])
    with pytest.raises(ValueError, match="未取得可核对的结果"):
        await call("q", "fixture", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,scoped", [("tavily", False), ("tavily", True), ("serpapi", False)])
@pytest.mark.parametrize("decoder_failure", [False, True])
async def test_provider_json_recursion_is_classified_at_decode_boundary(
    monkeypatch, provider, scoped, decoder_failure
):
    import httpx

    from app.infrastructure.web_search import service

    monkeypatch.setenv("WEB_SEARCH_PROVIDER", provider)
    monkeypatch.setenv("TAVILY_API_KEY", "fixture")
    monkeypatch.setenv("SERPAPI_API_KEY", "fixture")
    monkeypatch.delenv("WEB_SEARCH_MAX_RESULTS", raising=False)
    monkeypatch.setattr(service, "_rate_buckets", {})
    field = "results" if provider == "tavily" else "organic_results"
    key = "url" if provider == "tavily" else "link"
    real_client = httpx.AsyncClient

    def handler(request):
        return httpx.Response(200, json={field: [{key: "https://example.org/ok"}]})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    if decoder_failure:
        # Decoder depth limits vary by Python version. Inject the specific
        # failure at the HTTP JSON boundary, without changing the global limit.
        def fail_decode(self):
            raise RecursionError("synthetic upstream decoder failure")

        monkeypatch.setattr(httpx.Response, "json", fail_decode)

    options = {"include_domains": ["example.org"]} if scoped else {}
    result = await kitten_web_search("query", **options)
    assert result["provider"] == provider
    if decoder_failure:
        assert not result["success"] and result["hits"] == []
        assert result["message"] == "搜索服务返回异常，未取得可核对的结果。"
    else:
        assert result["success"]
        assert [hit["url"] for hit in result["hits"]] == ["https://example.org/ok"]
    if scoped:
        assert result["scope"]["status"] == ("unavailable" if decoder_failure else "matched")


@pytest.mark.asyncio
async def test_search_non_decoder_recursion_still_propagates(monkeypatch):
    from app.infrastructure.web_search import service

    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "fixture")
    monkeypatch.delenv("WEB_SEARCH_MAX_RESULTS", raising=False)
    monkeypatch.setattr(service, "_rate_buckets", {})
    monkeypatch.setattr(
        service, "_tavily_search", AsyncMock(side_effect=RecursionError("programming failure"))
    )
    with pytest.raises(RecursionError, match="programming failure"):
        await kitten_web_search("query")

