"""Request models and response mapping for XCAGI compatibility chat."""

from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit

from fastapi import HTTPException
from openai import APIConnectionError, APIError, AuthenticationError, RateLimitError
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from app.application.ai_chat.compat.reply_payload import (
    _xcagi_compat_reply_payload as _xcagi_compat_reply_payload,
)
from app.application.workflow.multimodal_user_content import (
    EmptyMultimodalResponseError,
    UnsupportedMultimodalModelError,
)
from app.infrastructure.modstore_transport import MarketModelError

logger = logging.getLogger(__name__)


class _ChatOptions(BaseModel):
    model_config = ConfigDict(extra="ignore")
    context: dict | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "context",
            "runtime_context",
            "session_context",
            "ddd_context",
            "neuro_context",
            "neuro_ddd_context",
        ),
    )
    system_prompt: str | None = Field(
        default=None, validation_alias=AliasChoices("system_prompt", "system", "instructions")
    )
    mode: str | None = Field(default=None, validation_alias=AliasChoices("mode", "llm_mode"))
    db_read_token: str | None = Field(
        default=None, description="兼容旧客户端字段；当前版本不需要数据库查看授权。"
    )
    db_write_token: str | None = Field(
        default=None, description="兼容旧客户端字段；当前版本不需要数据库写入授权。"
    )
    user_id: str | None = None
    source: str | None = None

    @field_validator("context")
    @classmethod
    def require_workbook(cls, context: dict | None) -> dict | None:
        if not context or not context.get("kitten_analyzer"):
            return context
        dataset = context.get("kitten_dataset")
        if not isinstance(dataset, dict):
            return context
        name = str(dataset.get("file_name") or dataset.get("name") or "")
        if not name.lower().endswith((".xlsx", ".xlsm", ".xls")):
            return context
        ids = context.get("attachment_upload_ids")
        if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], str) or not ids[0].strip():
            raise ValueError("智慧分析需要 Excel 原件，请更新客户端并重新上传。")
        # Only canonical admission can resolve an owned upload, never trust a browser preview.
        context["kitten_dataset"] = {k: v for k, v in dataset.items() if k != "preview_text"}
        return context


class XcagiCompatChatBody(_ChatOptions):
    message: str = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices("message", "user_message", "content", "text", "query"),
    )


class XcagiCompatChatBatchBody(_ChatOptions):
    messages: list[str] = Field(default_factory=list)


def _market_connection_label() -> str:
    raw = os.environ.get("XCAGI_MARKET_BASE_URL") or os.environ.get("MODSTORE_PLATFORM_URL") or ""
    try:
        return urlsplit(raw).hostname or "修茈市场"
    except ValueError:
        return "修茈市场"


def _model_upstream_http_exc(status_code: int) -> HTTPException | None:
    """把模型/端点上游状态码映射为可操作的本地错误，而不是一律 502。"""
    if not isinstance(status_code, int) or isinstance(status_code, bool):
        return None
    mapping = {
        400: (
            400,
            "模型服务未接受请求：模型不存在、端点不匹配或参数不受支持；请核对模型配置。",
        ),
        401: (
            401,
            "模型服务鉴权失败：API Key 无效或已过期，请更新模型凭据后重试。",
        ),
        403: (
            403,
            "模型服务拒绝访问：当前账号无权使用该模型或端点，请检查模型授权。",
        ),
        404: (
            404,
            "模型或模型服务端点不存在：请核对模型名称、Base URL 与供应商配置。",
        ),
        408: (504, "模型服务响应超时，请检查连接后重试。"),
        409: (409, "本轮模型配置已变化，请重新发送本次请求。"),
        429: (429, "模型服务请求受限，请稍后重试并检查可用额度。"),
        503: (503, "模型服务暂不可用，请查看模型状态后重试。"),
        504: (504, "模型服务响应超时，请检查连接后重试。"),
    }
    if status_code in mapping:
        code, message = mapping[status_code]
        return HTTPException(status_code=code, detail=message)
    if status_code >= 500:
        return HTTPException(status_code=502, detail="模型服务请求失败，请稍后重试。")
    return None


def _xcagi_chat_http_exc(exc: BaseException) -> HTTPException:
    from app.infrastructure.llm.model_admission import (
        ModelCircuitOpenError,
        ModelConcurrencyLimitError,
        ModelRateLimitError,
    )
    from app.utils.resilience.rate_limiter import RateLimitBackendError

    if isinstance(exc, ModelRateLimitError):
        return HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, ModelConcurrencyLimitError):
        return HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, ModelCircuitOpenError):
        return HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        )
    if isinstance(exc, RateLimitBackendError):
        return HTTPException(
            status_code=503,
            detail="模型限流服务暂不可用，本次模型请求已拒绝，请稍后重试。",
            headers={"Retry-After": "5"},
        )
    if isinstance(exc, MarketModelError):
        if exc.status_code == 402 or "余额不足" in str(exc):
            return HTTPException(
                status_code=402, detail="修茈市场模型余额不足，请在「模型支付」充值后重试。"
            )
        return HTTPException(status_code=exc.status_code, detail=str(exc))
    if isinstance(exc, TimeoutError):
        msg = str(exc).strip() or "大模型响应超时，请稍后重试。"
        return HTTPException(status_code=504, detail=msg)
    try:
        import httpx

        if isinstance(exc, httpx.HTTPStatusError):
            mapped = _model_upstream_http_exc(exc.response.status_code)
            if mapped is not None:
                return mapped
        if isinstance(exc, httpx.TimeoutException):
            return HTTPException(status_code=504, detail="模型服务响应超时，请检查连接后重试。")
        if isinstance(exc, httpx.ConnectError):
            return HTTPException(
                status_code=503,
                detail=f"无法连接修茈平台 LLM（{_market_connection_label()}）",
            )
        if isinstance(exc, httpx.HTTPError):
            return HTTPException(status_code=502, detail="修茈平台 LLM 请求失败")
    except ImportError:
        pass
    upstream_status = getattr(exc, "status_code", None)
    if isinstance(upstream_status, int):
        mapped = _model_upstream_http_exc(upstream_status)
        if mapped is not None:
            return mapped
    if isinstance(exc, AuthenticationError):
        return HTTPException(status_code=401, detail=f"大模型鉴权失败: {exc}")
    if isinstance(exc, RateLimitError):
        return HTTPException(status_code=429, detail=f"大模型限流: {exc}")
    if isinstance(exc, APIConnectionError):
        return HTTPException(status_code=503, detail=f"无法连接大模型服务: {exc}")
    if isinstance(exc, APIError):
        return HTTPException(status_code=502, detail=f"大模型接口错误: {exc}")
    if isinstance(exc, UnsupportedMultimodalModelError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, EmptyMultimodalResponseError):
        return HTTPException(status_code=502, detail=str(exc))
    if isinstance(exc, RuntimeError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, ValueError):
        msg = str(exc).strip()
        if "余额不足" in msg or "402" in msg:
            return HTTPException(
                status_code=402, detail="修茈市场模型余额不足，请在「模型支付」充值后重试。"
            )
        if "平台错误" in msg:
            return HTTPException(status_code=502, detail=msg)
    logger.exception("xcagi ai chat compat unexpected error")
    return HTTPException(status_code=500, detail=f"对话处理失败: {exc}")
