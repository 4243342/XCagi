from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import idna

from app.domain.browser_policy import MAX_WEB_SEARCH_EVIDENCE_URL_LENGTH, canonical_origin
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

_MAX_QUERY_LEN = 400
_DEFAULT_MAX_RESULTS = 5
_DEFAULT_TIMEOUT_SEC = 12.0
_RATE_WINDOW_SEC = 60
_RATE_MAX_PER_USER = 12

_rate_buckets: dict[str, list[float]] = {}


@dataclass(frozen=True)
class WebSearchHit:
    title: str
    url: str
    snippet: str


def _rate_allow(user_key: str) -> bool:
    now = time.time()
    cutoff = now - _RATE_WINDOW_SEC
    bucket = _rate_buckets.setdefault(user_key, [])
    while bucket and bucket[0] < cutoff:
        bucket.pop(0)
    if len(bucket) >= _RATE_MAX_PER_USER:
        return False
    bucket.append(now)
    return True


def _truncate(s: str, n: int) -> str:
    s = (s or "").strip()
    if len(s) <= n:
        return s
    return s[: n - 1] + "…"


def _domain(value: object) -> str:
    """Normalize a DNS name only, not a URL, port, wildcard or numeric address."""
    if not isinstance(value, str) or not 1 <= len(value) <= 254:
        raise ValueError("invalid domain")
    host = idna.encode(value.removesuffix("."), uts46=True, std3_rules=True).decode("ascii")
    if "." not in host or host.endswith(".") or host.rsplit(".", 1)[1].isdigit():
        raise ValueError("expected fully qualified domain")
    return host.lower()


def _result_host(url: str) -> str:
    try:
        origin = urlsplit(canonical_origin(url))
        if origin.port == 0 or urlsplit(url).netloc.endswith(":"):
            return ""
        return _domain(origin.hostname)
    except (ValueError, UnicodeError):
        return ""


def _result_url(item: object, field: str) -> str:
    """Reject malformed or non-HTTP(S) evidence before projecting a hit."""
    if not isinstance(item, dict) or not isinstance(item.get(field), str):
        return ""
    url = item[field].strip()
    if len(url) > MAX_WEB_SEARCH_EVIDENCE_URL_LENGTH:
        return ""
    try:
        url.encode("utf-8")
        origin = urlsplit(canonical_origin(url))
        if origin.port == 0 or urlsplit(url).netloc.endswith(":"):
            return ""
    except (ValueError, UnicodeError):
        return ""
    return url


def _has_text_fields(item: dict[str, Any], *fields: str) -> bool:
    """Optional provider text must be UTF-8 encodable when present."""
    for field in fields:
        value = item.get(field)
        if value is None:
            continue
        if not isinstance(value, str):
            return False
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return False
    return True


def _check_search_members(hits: list[WebSearchHit], invalid: int) -> None:
    if invalid and not hits:
        raise ValueError("搜索服务返回异常，未取得可核对的结果。")
    if invalid:
        logger.warning("web search discarded %d malformed result members", invalid)


def _decode_search_response(response: httpx.Response) -> Any:
    """Classify decoder recursion as a malformed upstream receipt only."""
    try:
        return response.json()
    except RecursionError:
        raise ValueError("搜索服务返回异常，未取得可核对的结果。") from None


def _search_rows(data: Any, field: str) -> list[Any]:
    """Distinguish an empty search from a malformed provider receipt."""
    invalid = "搜索服务返回异常，未取得可核对的结果。"
    if not isinstance(data, dict):
        raise ValueError(invalid)
    rows = data.get(field)
    if field == "organic_results":
        metadata = data.get("search_metadata", {})
        if not isinstance(metadata, dict) or metadata.get("status", "Success") != "Success":
            raise ValueError(invalid)
        info = data.get("search_information")
        # SerpApi may omit the array and include an error message on a successful
        # empty Google search. Accept only its explicit empty-result state.
        if (
            metadata.get("status") == "Success"
            and isinstance(info, dict)
            and info.get("organic_results_state") == "Fully empty"
        ):
            if field not in data or rows == []:
                return []
            raise ValueError(invalid)
    if "error" in data or not isinstance(rows, list):
        raise ValueError(invalid)
    return rows


async def _tavily_search(
    query: str, api_key: str, max_results: int, *, include_domains: tuple[str, ...] = ()
) -> list[WebSearchHit]:
    import httpx

    payload = {
        "api_key": api_key,
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "include_answer": False,
    }
    if include_domains:
        payload.update(include_domains=list(include_domains), include_domains_mode="restrict")
    async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT_SEC) as client:
        r = await client.post("https://api.tavily.com/search", json=payload)
        r.raise_for_status()
        data = _decode_search_response(r)
    out: list[WebSearchHit] = []
    invalid = 0
    for item in _search_rows(data, "results"):
        url = _result_url(item, "url")
        if not url or not _has_text_fields(item, "title", "content", "raw_content"):
            invalid += 1
            continue
        title = (item.get("title") or "").strip()
        content = (item.get("content") or item.get("raw_content") or "").strip()
        if include_domains:
            host = _result_host(url)
            if not any(host == d or host.endswith("." + d) for d in include_domains):
                continue
        out.append(WebSearchHit(title=title or url, url=url, snippet=_truncate(content, 480)))
        if len(out) >= max_results:
            break
    _check_search_members(out, invalid)
    return out


async def _serpapi_search(query: str, api_key: str, max_results: int) -> list[WebSearchHit]:
    import httpx

    params: dict[str, str | int] = {
        "engine": "google",
        "q": query,
        "api_key": api_key,
        "num": max_results,
    }
    try:
        async with httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT_SEC) as client:
            r = await client.get("https://serpapi.com/search.json", params=params)
            r.raise_for_status()
            data = _decode_search_response(r)
    except httpx.HTTPStatusError as exc:
        raise ValueError(f"SerpAPI 搜索请求失败（HTTP {exc.response.status_code}）。") from None
    except httpx.RequestError:
        raise ValueError("SerpAPI 搜索请求失败，未取得可核对的结果。") from None
    out: list[WebSearchHit] = []
    invalid = 0
    for item in _search_rows(data, "organic_results"):
        link = _result_url(item, "link")
        if not link or not _has_text_fields(item, "title", "snippet"):
            invalid += 1
            continue
        title = (item.get("title") or "").strip()
        snippet = (item.get("snippet") or "").strip()
        out.append(WebSearchHit(title=title or link, url=link, snippet=_truncate(snippet, 480)))
        if len(out) >= max_results:
            break
    _check_search_members(out, invalid)
    return out


_UNSET = object()


async def kitten_web_search(
    query: str,
    *,
    user_key: str = "anonymous",
    max_results: int | None = None,
    include_domains: object = _UNSET,
) -> dict[str, Any]:
    """
    Run web search when KITTEN_WEB_SEARCH / provider keys are configured.

    Returns:
        {"success": bool, "hits": [...], "provider": str|None, "message": str?}
    """
    domains: tuple[str, ...] = ()
    if include_domains is not _UNSET:
        try:
            if not isinstance(include_domains, list) or not 1 <= len(include_domains) <= 5:
                raise ValueError("expected one to five domains")
            domains = tuple(dict.fromkeys(_domain(name) for name in include_domains))
        except (UnicodeError, ValueError):
            return {
                "success": False,
                "hits": [],
                "provider": None,
                "scope": {"status": "invalid", "requested": [], "used": []},
                "message": "请填写 1 至 5 个域名，不含网址、端口或通配符。",
            }
    result = await _search(query, user_key, max_results, domains)
    if domains:
        hits = result["hits"]
        status = "matched" if hits else "no_match"
        if not result["success"]:
            status = result.pop("scope_status", "unavailable")
        result["scope"] = {
            "status": status,
            "requested": list(domains),
            "used": list(dict.fromkeys(_result_host(hit["url"]) for hit in hits)),
        }
    return result


async def _search(
    query: str, user_key: str, max_results: int | None, domains: tuple[str, ...]
) -> dict[str, Any]:
    q = (query or "").strip()
    if len(q) > _MAX_QUERY_LEN:
        q = q[:_MAX_QUERY_LEN]

    provider = (os.environ.get("WEB_SEARCH_PROVIDER") or "").strip().lower()
    try:
        mr = (
            max_results
            if max_results is not None
            else int(os.environ.get("WEB_SEARCH_MAX_RESULTS", str(_DEFAULT_MAX_RESULTS)))
        )
    except ValueError:
        return {
            "success": False,
            "hits": [],
            "provider": provider or None,
            "message": "WEB_SEARCH_MAX_RESULTS 配置无效，未执行联网检索。",
        }
    mr = max(1, min(mr, 10))

    if provider in ("", "none", "off", "0", "false"):
        return {
            "success": False,
            "hits": [],
            "provider": None,
            "message": "联网搜索未配置（WEB_SEARCH_PROVIDER）",
        }

    if not q:
        return {"success": False, "hits": [], "provider": provider, "message": "查询为空"}

    if not _rate_allow(user_key):
        return {
            "success": False,
            "hits": [],
            "provider": provider,
            "message": "搜索过于频繁，请稍后再试",
        }

    tavily_key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    serp_key = (os.environ.get("SERPAPI_API_KEY") or "").strip()

    if domains and not (provider == "tavily" or (provider == "auto" and tavily_key)):
        return {
            "success": False,
            "hits": [],
            "provider": provider,
            "scope_status": "unsupported",
            "message": "当前搜索服务不支持限定来源，未执行联网检索。",
        }
    try:
        if provider == "tavily" or (provider == "auto" and tavily_key):
            provider = "tavily"
            if not tavily_key:
                return {
                    "success": False,
                    "hits": [],
                    "provider": "tavily",
                    "message": "缺少 TAVILY_API_KEY",
                }
            hits = (
                await _tavily_search(q, tavily_key, mr, include_domains=domains)
                if domains
                else await _tavily_search(q, tavily_key, mr)
            )
        elif provider in ("serpapi", "serp"):
            if not serp_key:
                return {
                    "success": False,
                    "hits": [],
                    "provider": "serpapi",
                    "message": "缺少 SERPAPI_API_KEY",
                }
            hits = await _serpapi_search(q, serp_key, mr)
        elif provider == "auto":
            if serp_key:
                provider = "serpapi"
                hits = await _serpapi_search(q, serp_key, mr)
            else:
                return {
                    "success": False,
                    "hits": [],
                    "provider": None,
                    "message": "auto 模式需配置 TAVILY_API_KEY 或 SERPAPI_API_KEY",
                }
        else:
            return {
                "success": False,
                "hits": [],
                "provider": provider,
                "message": f"未知 WEB_SEARCH_PROVIDER={provider}，支持 tavily | serpapi | auto",
            }

        return {
            "success": True,
            "hits": [{"title": h.title, "url": h.url, "snippet": h.snippet} for h in hits],
            "provider": provider,
            "query": q,
        }
    except RECOVERABLE_ERRORS as e:
        logger.warning("web search failed: %s", e)
        return {"success": False, "hits": [], "provider": provider, "message": str(e)}
