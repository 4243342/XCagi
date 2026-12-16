"""TTS compatibility endpoints split from the general AI-assistant router."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import math
import os
import re
from typing import Any
from urllib.parse import quote, unquote

import aiohttp
import httpx
from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from app.domain.shared_services.tts_service import (
    TtsUpstreamBlockedError,
    TtsUpstreamResponseError,
    edge_cooldown_remaining_seconds,
)
from app.infrastructure.modstore_transport import httpx_sync_client
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
router = APIRouter()


def _trace(payload: dict[str, Any], *, route: str, action: str, body: dict[str, Any]):
    from app.fastapi_routes.ai_assistant import _trace_ai_assistant_route

    return _trace_ai_assistant_route(payload, route=route, action=action, body=body)


@router.post("/api/tts/translate")
def compat_tts_translate(payload: dict[str, Any] = Body(default_factory=dict)):
    """Translate a short Chinese subtitle to English for speech."""
    text = str(payload.get("text") or "").strip()
    if not text:
        return JSONResponse(
            {"success": False, "message": "text 不能为空", "data": {}}, status_code=400
        )
    target = str(payload.get("target") or "en").strip().lower()
    if target != "en":
        return JSONResponse(
            {"success": False, "message": "仅支持 target=en", "data": {}}, status_code=400
        )
    try:
        from app.application.tts_translate_app_service import translate_zh_to_en

        async def _run() -> str:
            result = await translate_zh_to_en(text, max_chars=500)
            if not result.get("success"):
                raise TtsUpstreamResponseError(str(result.get("message") or "translate failed"))
            return str(result.get("translation") or "").strip().strip('"').strip("'")

        try:
            translation = asyncio.run(_run())
        except RuntimeError as loop_error:
            if "asyncio.run()" not in str(loop_error):
                raise
            loop = asyncio.new_event_loop()
            try:
                translation = loop.run_until_complete(_run())
            finally:
                loop.close()
        if not translation:
            raise TtsUpstreamResponseError("empty translation")
        return JSONResponse(
            _trace(
                {
                    "success": True,
                    "message": "ok",
                    "data": {"translation": translation, "target": "en"},
                },
                route="/api/tts/translate",
                action="tts_translate",
                body=payload,
            )
        )
    except RECOVERABLE_ERRORS + (TtsUpstreamResponseError,) as error:
        logger.warning("TTS translate unavailable: %s", error)
        return JSONResponse(
            {"success": False, "message": "翻译暂不可用", "data": {}}, status_code=503
        )


def _session_market_token(request: Request) -> str:
    try:
        from app.application.market_account import session_id_from_request, session_market_token

        return (session_market_token(session_id_from_request(request)) or "").strip()
    except RECOVERABLE_ERRORS:
        return ""


def _speech_rate_float(rate: str | None) -> float:
    raw = (rate or "").strip()
    if len(raw) > 1 and raw.endswith("%") and raw[0] in "+-":
        try:
            value = 1 + int(raw[:-1]) / 100
        except ValueError:
            value = 1.0
    else:
        value = 1.0
    return max(0.6, min(1.6, value))


def _platform_mimo_audio(
    request: Request, text: str, voice: str | None, rate: str | None
) -> dict[str, Any] | None:
    """向平台要音频原始字节（不做 base64），供二进制/流式端点直接回传。"""
    from app.domain.shared_services.mimo_tts_service import is_configured
    from app.domain.shared_services.tts_service import _EDGE_VOICE_RE
    from app.infrastructure.market_bridge.http_transport import _auth_header
    from app.infrastructure.market_bridge.settings import _market_api_base_url

    platform_only = os.environ.get("XCAGI_TTS_PLATFORM_ONLY", "1").lower() not in {"0", "false"}
    if is_configured() and not platform_only:
        return None
    token = _session_market_token(request)
    if not token:
        logger.info("platform MiMo TTS unavailable: current session has no market token")
        return None
    edge_voice = (voice or "").strip()
    if not _EDGE_VOICE_RE.match(edge_voice):
        edge_voice = "zh-CN-XiaoxiaoNeural"
    try:
        with httpx_sync_client(timeout=20.0) as client:
            resp = client.post(
                f"{_market_api_base_url()}/api/workbench/tts",
                headers={
                    "Authorization": _auth_header(token),
                    "Content-Type": "application/json",
                },
                json={
                    "text": text,
                    "edge_voice": edge_voice,
                    "rate": _speech_rate_float(rate),
                    "require_mimo": platform_only,
                },
            )
        provider = (resp.headers.get("x-tts-provider") or "").strip().lower()
        mime = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        voice_name = unquote((resp.headers.get("x-tts-voice") or "").strip())
        audio = resp.content
    except RECOVERABLE_ERRORS as exc:
        logger.info("platform MiMo TTS unavailable: %s", type(exc).__name__)
        return None
    if resp.status_code != 200 or provider != "mimo" or not mime.startswith("audio/"):
        logger.info(
            "platform TTS rejected: status=%s provider=%s content_type=%s",
            resp.status_code,
            provider or "missing",
            mime or "missing",
        )
        return None
    if not audio or len(audio) > 8_000_000:
        return None
    return {
        "audio": audio,
        "mime": mime,
        "provider": "mimo",
        "voice": voice_name or "冰糖",
    }


def _platform_mimo_payload(
    request: Request, text: str, voice: str | None, rate: str | None
) -> dict[str, str] | None:
    """本机没有 MiMo 密钥时，用当前登录会话向平台要音频。密钥留在平台。"""
    result = _platform_mimo_audio(request, text, voice, rate)
    if result is None:
        return None
    audio = result["audio"]
    return {
        "audioBase64": (f"data:{result['mime']};base64,{base64.b64encode(audio).decode('ascii')}"),
        "voice": result["voice"],
        "provider": result["provider"],
    }


_AUDIO_CHUNK_BYTES = 64 * 1024


def _iter_audio_bytes(data: bytes):
    for offset in range(0, len(data), _AUDIO_CHUNK_BYTES):
        yield data[offset : offset + _AUDIO_CHUNK_BYTES]


@router.get("/api/tts/audio")
def compat_tts_audio(
    request: Request,
    text: str = "",
    voice: str = "",
    rate: str = "",
):
    """直接返回音频二进制，供 ``<audio src>`` 边下边播。

    相比 ``POST /api/tts`` 的 base64 data URI：没有 33% 体积膨胀、没有前端
    JSON 解析与 base64 解码，浏览器拿到首块即可起播。
    """
    from fastapi.responses import StreamingResponse

    clean = text.strip()
    if not clean or len(clean) > 400:
        return JSONResponse(
            {"success": False, "message": "TTS 请求参数无效", "data": {}}, status_code=422
        )
    if len(voice) > 120 or len(rate) > 120:
        return JSONResponse(
            {"success": False, "message": "TTS 请求参数无效", "data": {}}, status_code=422
        )
    if rate and not re.fullmatch(r"[+-][0-9]{1,3}%", rate):
        return JSONResponse(
            {"success": False, "message": "TTS 请求参数无效", "data": {}}, status_code=422
        )

    platform = _platform_mimo_audio(request, clean, voice or None, rate or None)
    if platform is not None:
        audio = platform["audio"]
        return StreamingResponse(
            _iter_audio_bytes(audio),
            media_type=platform["mime"],
            headers={
                "Content-Length": str(len(audio)),
                "Cache-Control": "private, max-age=300",
                "X-TTS-Provider": platform["provider"],
                # HTTP 头只允许 latin-1；MiMo 音色名是中文，需百分号编码。
                "X-TTS-Voice": quote(platform["voice"], safe=""),
            },
        )

    if os.environ.get("XCAGI_TTS_PLATFORM_ONLY", "1").lower() not in {"0", "false"}:
        return JSONResponse(
            {"success": False, "message": "平台 MiMo 语音合成暂不可用", "data": {}}, status_code=503
        )
    try:
        from app.application.facades.tts_facade import (
            synthesize_to_data_uri,
            trigger_common_tts_warmup,
        )

        trigger_common_tts_warmup()
        result = synthesize_to_data_uri(
            text=clean,
            voice=voice or None,
            lang="zh",
            rate=rate or None,
        )
        uri = result.get("audioBase64") if isinstance(result, dict) else None
        if not isinstance(uri, str) or "," not in uri:
            raise TtsUpstreamResponseError("TTS returned invalid audio data URI")
        audio = base64.b64decode(uri.split(",", 1)[1], validate=True)
        mime = uri[5:].split(";", 1)[0] or "audio/mpeg"
        return StreamingResponse(
            _iter_audio_bytes(audio),
            media_type=mime,
            headers={
                "Content-Length": str(len(audio)),
                "Cache-Control": "private, max-age=300",
                "X-TTS-Provider": str(result.get("provider") or "edge"),
            },
        )
    except RECOVERABLE_ERRORS as error:
        logger.warning("TTS audio unavailable: %s", type(error).__name__)
        return JSONResponse(
            {"success": False, "message": "TTS 服务暂不可用", "data": {}}, status_code=503
        )


@router.post("/api/tts")
def compat_tts(request: Request, payload: dict[str, Any] = Body(default_factory=dict)):
    text = payload.get("text")
    fields = ("voice", "speakerId", "lang", "rate", "pitch")
    valid = isinstance(text, str) and 0 < len(text.strip()) <= 4000
    valid = valid and all(
        payload.get(field) is None
        or (isinstance(payload[field], str) and len(payload[field]) <= 120)
        for field in fields
    )
    for field, unit, lower, upper in (("rate", "%", -100, 100), ("pitch", "Hz", -100, 100)):
        value = payload.get(field)
        if value is not None:
            if (
                not isinstance(value, str)
                or not re.fullmatch(r"[+-][0-9]{1,3}" + unit, value)
                or not lower <= int(value[: -len(unit)]) <= upper
            ):
                valid = False
    if not valid or not isinstance(text, str):
        return JSONResponse(
            {"success": False, "message": "TTS 请求参数无效", "data": {}}, status_code=422
        )
    text = text.strip()
    speaker_id = payload.get("speakerId")
    lang = (payload.get("lang") or "zh").strip().lower()
    platform = _platform_mimo_payload(request, text, payload.get("voice"), payload.get("rate"))
    try:
        from app.application.facades.tts_facade import (
            synthesize_to_data_uri,
            trigger_common_tts_warmup,
        )

        if platform is None:
            if os.environ.get("XCAGI_TTS_PLATFORM_ONLY", "1").lower() not in {"0", "false"}:
                return JSONResponse(
                    {"success": False, "message": "平台 MiMo 语音合成暂不可用"}, status_code=503
                )
            trigger_common_tts_warmup()
            result = synthesize_to_data_uri(
                text=text,
                voice=payload.get("voice"),
                speaker_id=speaker_id,
                lang=lang,
                rate=payload.get("rate"),
                pitch=payload.get("pitch"),
            )
        else:
            result = {**platform, "lang": lang}
        audio = result.get("audioBase64") if isinstance(result, dict) else None
        if not isinstance(audio, str) or not re.match(
            r"^data:audio/[a-zA-Z0-9.+-]+;base64,", audio
        ):
            raise TtsUpstreamResponseError("TTS returned invalid audio data URI")
        try:
            decoded = base64.b64decode(audio.split(",", 1)[1], validate=True)
        except (binascii.Error, ValueError) as error:
            raise TtsUpstreamResponseError("TTS returned invalid audio data") from error
        if not decoded:
            raise TtsUpstreamResponseError("TTS returned empty audio")
        traced = _trace(
            {
                "success": True,
                "message": "ok",
                "data": {
                    "audioBase64": result.get("audioBase64"),
                    "voice": result.get("voice"),
                    "speakerId": speaker_id,
                    "lang": result.get("lang") or lang,
                    "provider": result.get("provider") or "edge",
                },
            },
            route="/api/tts",
            action="tts_synthesize",
            body=payload,
        )
        return JSONResponse(traced)
    except TtsUpstreamBlockedError as error:
        logger.warning("TTS 上游拒绝握手: %s", error)
        traced = _trace(
            {
                "success": False,
                "code": "TTS_UPSTREAM_FORBIDDEN",
                "message": "Edge 语音上游拒绝了握手（HTTP 403）；请检查系统时间/网络，或改用离线语音包。",
                "data": {
                    "reason": "edge_403",
                    "fallback": "offline_tts",
                },
            },
            route="/api/tts",
            action="tts_synthesize",
            body=payload,
        )
        return JSONResponse(
            traced,
            status_code=503,
            headers={
                "Retry-After": str(math.ceil(edge_cooldown_remaining_seconds())),
                "Cache-Control": "no-store",
            },
        )
    except (TtsUpstreamResponseError, httpx.HTTPError, aiohttp.ClientError, OSError) as error:
        status = getattr(error, "status", None) or getattr(
            getattr(error, "response", None), "status_code", None
        )
        if isinstance(error, (TimeoutError, httpx.TimeoutException, asyncio.TimeoutError)):
            status = 504
        elif status not in (429, 503, 504):
            status = 502
        logger.warning("TTS 上游不可用: %s (status=%s)", type(error).__name__, status)
        traced = _trace(
            {
                "success": False,
                "message": "TTS 服务暂不可用（已尝试 MiMo 与 Edge 神经音）",
                "data": {"reason": "tts_unavailable"},
            },
            route="/api/tts",
            action="tts_synthesize",
            body=payload,
        )
        return JSONResponse(traced, status_code=status)
