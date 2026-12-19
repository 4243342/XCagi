# mypy: disable-error-code="valid-type, attr-defined, no-any-return"
"""Provider-specific chat protocols for the unified LLM proxy."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, AsyncIterator, Dict, List, Optional

from modstore_server.llm_gateway_contract import (
    StreamReceiptBudget,
    gateway_single_attempt,
)
from modstore_server.platform_model_transport import llm_http_response, redact_key


def _facade() -> Any:
    from modstore_server import llm_chat_proxy

    return llm_chat_proxy


def _json_dict(text: str) -> Optional[Dict[str, Any]]:
    """上游 200 但返回 HTML/空包时不要抛异常（否则网关直接 500）。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def chat_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    *,
    provider: str = "openai",
    max_tokens: Optional[int] = None,
    forbid_reasoning_fallback: bool = False,
    response_format: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    from modstore_server.llm_litellm_router import fallback_receipt_from_headers
    from modstore_server.strategic_portfolio_usage import require_call_reservation

    require_call_reservation(provider=provider, model=model, start_transport=True)
    url = f"{base_url.rstrip('/')}/chat/completions"
    body = _facade()._openai_chat_body(
        provider,
        model,
        messages,
        max_tokens=max_tokens,
        response_format=response_format,
    )
    async with llm_http_response(
        url,
        api_key,
        _facade()._openai_request_headers(provider, api_key),
        body,
        timeout=_facade()._LLM_TIMEOUT,
        limits=_facade()._LLM_LIMITS,
    ) as r:
        text = r.text if r.status_code < 300 else ""
        data = redact_key(_json_dict(text), api_key) if text else None
        fallback = fallback_receipt_from_headers(getattr(r, "headers", None))
        gateway = (
            {
                "gateway_attempts_verified": gateway_single_attempt(
                    getattr(r, "headers", {}) or {}
                ),
            }
            if provider == "litellm"
            else {}
        )
    if r.status_code >= 300:
        return {
            "ok": False,
            "status": r.status_code,
            "error": "模型供应商请求失败，请检查密钥、模型、额度或服务状态",
        }
    if data is None:
        return {
            "ok": False,
            "status": 502,
            "error": f"上游返回非 JSON 响应: {text[:500]}",
        }
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("choices"), list)
        or not data["choices"]
    ):
        return {"ok": False, "error": "模型供应商未返回有效的对话响应"}
    choice0 = (data.get("choices") or [{}])[0]
    msg = choice0.get("message") or {}
    content, reasoning_trace = _facade()._openai_assistant_message_parts(msg)
    if forbid_reasoning_fallback:
        if not (content or "").strip():
            msg_err = "模型未输出正文 content（常见于推理模型占满 max_tokens 或仅返回 reasoning）。代码生成路径禁止将推理链当作正文；请增大 max_tokens、换用非推理模型，或降低推理长度。"
            out_fail: Dict[str, Any] = {
                "ok": False,
                "error": msg_err,
                "content": "",
                "finish_reason": choice0.get("finish_reason"),
                "usage": data.get("usage") or {},
                "raw": data,
                "provider": provider,
                "model": data.get("model"),
                **fallback,
                **gateway,
            }
            if reasoning_trace:
                out_fail["reasoning_trace"] = reasoning_trace
            return out_fail
        text_out = content
    else:
        text_out = content if content else reasoning_trace
    out: Dict[str, Any] = {
        "ok": True,
        "content": text_out,
        "finish_reason": choice0.get("finish_reason"),
        "usage": data.get("usage") or {},
        "raw": data,
        "provider": provider,
        "model": data.get("model"),
        **fallback,
        **gateway,
    }
    if reasoning_trace:
        out["reasoning_trace"] = reasoning_trace
    return out


async def stream_openai_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, Any]],
    *,
    provider: str = "openai",
    max_tokens: Optional[int] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Any = None,
    on_reasoning: Callable[[str], None] | None = None,
    emit_reasoning: bool = False,
    response_format: Optional[Dict[str, str]] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """Stream OpenAI-compatible chat completions as normalized events.

    Yields:
      {"type": "delta", "delta": "..."}
      {"type": "toolcall", "choices": [{"index":0,"delta":{"tool_calls":[...]},"finish_reason":"tool_calls"}]}
      {"type": "usage", "usage": {...}} when upstream provides stream_options.include_usage
    """
    from modstore_server.llm_litellm_router import fallback_receipt_from_headers
    from modstore_server.strategic_portfolio_usage import (
        require_call_reservation,
        scope_active,
    )

    budgeted = scope_active()
    require_call_reservation(provider=provider, model=model, start_transport=True)
    url = f"{base_url.rstrip('/')}/chat/completions"
    body = _facade()._openai_chat_body(
        provider,
        model,
        messages,
        max_tokens=max_tokens,
        response_format=response_format,
        stream=True,
        tools=tools,
        tool_choice=tool_choice,
    )
    async with llm_http_response(
        url,
        api_key,
        _facade()._openai_request_headers(provider, api_key),
        body,
        timeout=_facade()._STREAM_TIMEOUT,
        limits=_facade()._STREAM_LIMITS,
        stream=True,
    ) as r:
        if r.status_code >= 300:
            yield {
                "type": "error",
                "status": r.status_code,
                "error": "模型供应商请求失败，请检查密钥、模型、额度或服务状态",
            }
            return
        fallback = fallback_receipt_from_headers(getattr(r, "headers", None))
        reported_model = None
        usage_reported = False
        tool_calls_accum: dict[int, dict[str, Any]] = {}
        receipt_budget = StreamReceiptBudget()
        async for line in r.aiter_lines():
            if not line:
                continue
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            if raw == "[DONE]":
                break
            try:
                data = redact_key(json.loads(raw), api_key)
            except json.JSONDecodeError:
                continue
            receipt_budget.consume(data)
            # Preserve the first conflicting raw identity for this reservation;
            # a later approved alias cannot make earlier consumption known.
            if data.get("model") and reported_model in (None, model):
                reported_model = data["model"]
            if budgeted and usage_reported and reported_model not in (None, model):
                # A usage event is only a snapshot. Invalidate an earlier valid
                # snapshot if a later raw frame changes the execution identity.
                yield {"type": "error", "error": "上游模型身份发生变化，原调用用量尚未核验"}
                return
            if data.get("usage"):
                usage_reported = True
                yield {
                    "type": "usage",
                    "usage": data.get("usage") or {},
                    "provider": provider,
                    "model": reported_model,
                    **fallback,
                    **(
                        {
                            "gateway_attempts_verified": gateway_single_attempt(r.headers),
                        }
                        if provider == "litellm"
                        else {}
                    ),
                }
            choice0 = (data.get("choices") or [{}])[0] or {}
            delta = choice0.get("delta") or {}
            trace = (
                delta.get("reasoning_content")
                or delta.get("reasoning")
                or delta.get("thinking")
            )
            if isinstance(trace, str) and trace:
                if on_reasoning:
                    on_reasoning(trace)
                if emit_reasoning:
                    yield {"type": "reasoning", "delta": trace}
            content = delta.get("content")
            if on_reasoning is not None and content is not None and not isinstance(content, str):
                raise ValueError("咨询模型返回了无法识别的正文格式")
            if content:
                yield {"type": "delta", "delta": str(content)}
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index") or 0)
                cur = tool_calls_accum.get(idx)
                if cur is None:
                    cur = {
                        "id": tc.get("id") or "",
                        "type": tc.get("type") or "function",
                        "function": {"name": "", "arguments": ""},
                    }
                    tool_calls_accum[idx] = cur
                fn = tc.get("function") or {}
                if fn.get("name"):
                    cur["function"]["name"] = str(fn["name"])
                if fn.get("arguments"):
                    cur["function"]["arguments"] += str(fn["arguments"])
                if tc.get("id"):
                    cur["id"] = str(tc["id"])
            if choice0.get("finish_reason"):
                yield {"type": "finish", "finish_reason": str(choice0["finish_reason"])[:32]}
            if choice0.get("finish_reason") == "tool_calls" and tool_calls_accum:
                ordered = [tool_calls_accum[i] for i in sorted(tool_calls_accum)]
                yield {
                    "type": "toolcall",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"tool_calls": ordered},
                            "finish_reason": "tool_calls",
                        }
                    ],
                }


def _oai_to_anthropic(
    messages: List[Dict[str, str]],
) -> tuple[str, List[Dict[str, Any]]]:
    system_parts: List[str] = []
    out: List[Dict[str, Any]] = []
    for m in messages:
        role = (m.get("role") or "user").strip()
        content = (m.get("content") or "").strip()
        if role == "system":
            system_parts.append(content)
            continue
        if role not in ("user", "assistant"):
            role = "user"
        out.append({"role": role, "content": content})
    system = "\n\n".join(system_parts) if system_parts else ""
    return (system, out)


async def chat_anthropic(
    api_key: str, model: str, messages: List[Dict[str, str]], *, max_tokens: int = 1024
) -> Dict[str, Any]:
    return await _facade().chat_anthropic_compatible(
        "https://api.anthropic.com", api_key, model, messages, max_tokens=max_tokens
    )


def _anthropic_body(model: str, messages: List[Dict[str, str]], max_tokens: int) -> Dict[str, Any]:
    system, msgs = _facade()._oai_to_anthropic(messages)
    body: Dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": msgs}
    if system:
        body["system"] = system
    return body


async def chat_anthropic_compatible(
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, str]],
    *,
    max_tokens: int = 1024,
) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}/v1/messages"
    body = _anthropic_body(model, messages, max_tokens)
    async with llm_http_response(
        url,
        api_key,
        {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        body,
        timeout=_facade()._LLM_TIMEOUT,
        limits=_facade()._LLM_LIMITS,
    ) as r:
        text = r.text if r.status_code < 300 else ""
        data = redact_key(_json_dict(text), api_key) if text else None
    if r.status_code >= 300:
        return {
            "ok": False,
            "status": r.status_code,
            "error": "模型供应商请求失败，请检查密钥、模型、额度或服务状态",
        }
    if data is None:
        return {
            "ok": False,
            "status": 502,
            "error": f"上游返回非 JSON 响应: {text[:500]}",
        }
    blocks = data.get("content") or []
    parts: List[str] = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(str(b.get("text") or ""))
    return {
        "ok": True,
        "content": "\n".join(parts),
        "finish_reason": data.get("stop_reason"),
        "usage": data.get("usage") or {},
        "raw": data,
    }


def _oai_to_gemini(messages: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    contents: List[Dict[str, Any]] = []
    for m in messages:
        role = (m.get("role") or "user").strip()
        if role == "system":
            continue
        content = (m.get("content") or "").strip()
        contents.append(
            {"role": "user" if role == "user" else "model", "parts": [{"text": content}]}
        )
    return contents


def _gemini_body(messages: List[Dict[str, str]], max_tokens: Optional[int]) -> Dict[str, Any]:
    contents = _facade()._oai_to_gemini(messages)
    payload: Dict[str, Any] = {"contents": contents}
    instructions = [
        {"text": m["content"]} for m in messages if m.get("role") == "system" and m.get("content")
    ]
    if instructions:
        payload["systemInstruction"] = {"parts": instructions}
    if max_tokens is not None:
        payload["generationConfig"] = {"maxOutputTokens": max_tokens}
    return payload


async def chat_google(
    api_key: str, model: str, messages: List[Dict[str, str]], *, max_tokens: Optional[int] = None
) -> Dict[str, Any]:
    payload = _gemini_body(messages, max_tokens)
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    async with _facade().httpx.AsyncClient(
        timeout=_facade()._LLM_TIMEOUT, limits=_facade()._LLM_LIMITS
    ) as client:
        r = await client.post(url, params={"key": api_key}, json=payload)
        text = r.text
    if r.status_code >= 400:
        return {"ok": False, "status": r.status_code, "error": text[:2000]}
    data = _json_dict(text)
    if data is None:
        return {
            "ok": False,
            "status": 502,
            "error": f"上游返回非 JSON 响应: {text[:500]}",
        }
    cands = data.get("candidates") or []
    if not cands:
        return {"ok": False, "error": "no candidates", "raw": data}
    first = cands[0] if isinstance(cands[0], dict) else {}
    content_block: Dict[str, Any] = first.get("content") or {}
    if not isinstance(content_block, dict):
        content_block = {}
    parts = content_block.get("parts") or []
    # Gemini thought parts are not customer-facing answers, including when
    # native routing bypasses the OpenAI-compatible normalizer.
    texts = [
        str(p.get("text") or "")
        for p in parts
        if isinstance(p, dict) and p.get("thought") is not True
    ]
    usage = data.get("usageMetadata") or data.get("usage") or {}
    if isinstance(usage, dict):
        prompt, total = usage.get("promptTokenCount"), usage.get("totalTokenCount")
        if type(prompt) is int and type(total) is int and 0 <= prompt <= total:
            # Includes thinking/tool-use tokens in total; never infer missing usage as zero.
            usage = {
                **usage,
                "prompt_tokens": prompt,
                "completion_tokens": total - prompt,
                "total_tokens": total,
            }
    return {
        "ok": True,
        "content": "\n".join(texts),
        "finish_reason": first.get("finishReason"),
        "usage": usage,
        "raw": data,
    }


async def stream_native_consultation(
    provider: str,
    base_url: str,
    api_key: str,
    model: str,
    messages: List[Dict[str, str]],
    max_tokens: int | None,
    on_reasoning: Callable[[str], None],
) -> AsyncIterator[Dict[str, Any]]:
    """Stream the public text-only route when no OpenAI-style stream adapter applies."""
    if provider == "google":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
        body = _gemini_body(messages, max_tokens)
        headers = {"x-goog-api-key": api_key}
    else:
        url = f"{base_url.rstrip('/')}/v1/messages"
        body = {**_anthropic_body(model, messages, max_tokens or 1024), "stream": True}
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}

    async with llm_http_response(
        url,
        api_key,
        headers,
        body,
        timeout=_facade()._STREAM_TIMEOUT,
        limits=_facade()._STREAM_LIMITS,
        stream=True,
    ) as response:
        if response.status_code >= 300:
            yield {"type": "error", "status": response.status_code, "error": "模型供应商请求失败"}
            return
        budget = StreamReceiptBudget()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                break
            data = redact_key(json.loads(raw), api_key)
            budget.consume(data)
            if data.get("type") == "error" or data.get("error"):
                yield {"type": "error", "error": "模型供应商未完成答复"}
                return
            if provider == "google":
                candidate = (data.get("candidates") or [{}])[0]
                for part in candidate.get("content", {}).get("parts", []):
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        if part.get("thought") is True:
                            on_reasoning(text)
                        else:
                            yield {"type": "delta", "delta": text}
                finish = candidate.get("finishReason")
            else:
                delta = data.get("delta") or data.get("content_block") or {}
                kind = delta.get("type")
                if kind in {"thinking", "thinking_delta"} and isinstance(
                    delta.get("thinking"), str
                ):
                    on_reasoning(delta["thinking"])
                if (
                    kind in {"text", "text_delta"}
                    and isinstance(delta.get("text"), str)
                    and delta["text"]
                ):
                    yield {"type": "delta", "delta": delta["text"]}
                finish = delta.get("stop_reason")
            if finish:
                yield {"type": "finish", "finish_reason": str(finish).lower()}
