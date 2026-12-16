"""
Voice / ASR Routes - FastAPI Implementation

为前端主聊天输入栏提供"按住说话"语音转写能力，独立于专业模式 phone_agent 链路：
- POST /api/voice/transcribe      短录音（MediaRecorder blob）→ 文本
- POST /api/voice/command         语音 → ASR → 意图识别 → 可选自动执行（端到端语音指令）

与 mods/custom/sz-qsm-pro/phone_agent/asr_processor.py 的差异：
- 那边针对电话采音流（float32 numpy + 双阈值 VAD 分段），这里直接接受 webm/ogg/wav 文件。
- 为避免互相污染模型实例和环境变量，这里使用独立的 XCAGI_CHAT_ASR_* 命名空间。
"""

from __future__ import annotations

import asyncio
import io
import logging
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from starlette.concurrency import run_in_threadpool

from app.fastapi_routes.voice_model_source import (
    env as _env,
)
from app.fastapi_routes.voice_model_source import (
    resolve_compute_type as _resolve_compute_type,
)
from app.fastapi_routes.voice_model_source import (
    resolve_device as _resolve_device,
)
from app.fastapi_routes.voice_model_source import (
    resolve_model_name as _resolve_model_name,
)
from app.fastapi_routes.voice_model_source import (
    resolve_model_source as _resolve_model_source,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

_TRANSCRIBE_ERRORS: tuple[type[Exception], ...] = (RuntimeError,) + RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/voice", tags=["voice"])

_MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB；等同于 OpenAI Whisper 官方上限，足够覆盖一次按住说话

# 懒加载：第一次调用才把 faster-whisper 模型加载进内存，避免服务冷启动时白耗几百 MB
_model_holder: dict[str, Any] = {"instance": None, "signature": None}
_model_lock = threading.Lock()


def _get_model():
    with _model_lock:
        return _load_model()


def _load_model():
    """返回已就绪的 faster-whisper 模型实例；未安装 faster-whisper 时抛 HTTPException 503"""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        logger.exception("faster-whisper 未安装，无法处理语音转写请求")
        if getattr(sys, "frozen", False):
            detail = "当前桌面安装包缺少语音识别组件，请更新或重新安装 XCAGI。"
        else:
            detail = "语音识别依赖未就绪：请安装 `faster-whisper` 后重启 FastAPI。"
        raise HTTPException(
            status_code=503,
            detail=detail,
        ) from exc

    model_name = _resolve_model_name()
    device = _resolve_device()
    compute_type = _resolve_compute_type(device)
    signature = (model_name, device, compute_type)

    if _model_holder["instance"] is not None and _model_holder["signature"] == signature:
        return _model_holder["instance"]

    logger.info(
        "加载语音识别模型：model=%s device=%s compute_type=%s",
        model_name,
        device,
        compute_type,
    )
    try:
        model_source = _resolve_model_source(model_name)
        try:
            instance = WhisperModel(model_source, device=device, compute_type=compute_type)
        except RuntimeError as exc:
            raise OSError("faster-whisper 模型初始化失败") from exc
    except RECOVERABLE_ERRORS as exc:  # 例如 CUDA 不可用、模型未下载、依赖 DLL 缺失
        logger.exception("加载 faster-whisper 模型失败")
        raise HTTPException(
            status_code=503,
            detail="语音识别模型暂时不可用，请稍后重试",
        ) from exc

    _model_holder["instance"] = instance
    _model_holder["signature"] = signature
    return instance


def _save_upload_to_tempfile(upload: UploadFile, raw: bytes) -> Path:
    """把上传内容落盘到临时文件。faster-whisper 内部用 ffmpeg 解码，通用 webm/ogg/wav/mp4 都能读。"""
    suffix = ""
    if upload.filename:
        suffix = Path(upload.filename).suffix
    if not suffix:
        mime = (upload.content_type or "").lower()
        if "webm" in mime:
            suffix = ".webm"
        elif "ogg" in mime:
            suffix = ".ogg"
        elif "mp4" in mime or "m4a" in mime:
            suffix = ".m4a"
        elif "wav" in mime or "wave" in mime:
            suffix = ".wav"
        else:
            suffix = ".bin"

    tmp = tempfile.NamedTemporaryFile(prefix="xcagi_chat_asr_", suffix=suffix, delete=False)
    try:
        tmp.write(raw)
        tmp.flush()
    finally:
        tmp.close()
    return Path(tmp.name)


def _model_is_loaded() -> bool:
    return _model_holder.get("instance") is not None


def _run_transcribe(path: Path, language: str | None) -> dict[str, Any]:
    cold_start = not _model_is_loaded()
    model = _get_model()

    beam = max(1, int(_env("XCAGI_CHAT_ASR_BEAM", "1")))
    lang = (language or _env("XCAGI_CHAT_ASR_LANGUAGE", "zh")).strip() or None
    transcribe = model.transcribe
    audio_path = str(path)

    try:
        transcription = transcribe(
            audio_path,
            language=lang,
            beam_size=beam,
            vad_filter=False,  # 前端已按住才录音，完全不需要再做 VAD 切分
            condition_on_previous_text=False,
            without_timestamps=True,
        )
    except _TRANSCRIBE_ERRORS as exc:
        logger.exception("faster-whisper 转写失败")
        raise HTTPException(status_code=500, detail="语音识别执行失败，请稍后重试") from exc

    segments_iter, info = transcription
    parts = [(seg.text or "").strip() for seg in segments_iter]
    text = "".join(parts).strip()

    return {
        "text": text,
        "language": getattr(info, "language", lang) or "",
        "audio_seconds": float(getattr(info, "duration", 0.0) or 0.0),
        "cold_start": cold_start,
        "model_loaded": True,
    }


def _asr_wav(path: Path) -> tuple[bytes, float]:
    import av

    pcm = bytearray()
    limit = 16000 * 120 * 2
    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=16000)

    def append_frames(frames):
        for frame in frames:
            pcm.extend(frame.to_ndarray().tobytes())
            if len(pcm) > limit:
                raise HTTPException(422, "录音超过 2 分钟")

    try:
        with av.open(str(path), mode="r", metadata_errors="ignore") as container:
            for frame in container.decode(audio=0):
                append_frames(resampler.resample(frame))
            append_frames(resampler.resample(None))
    except (av.error.FFmpegError, ValueError, IndexError):
        raise HTTPException(422, "无法读取录音，请重新录制") from None
    if not pcm:
        raise HTTPException(422, "录音为空")
    out = io.BytesIO()
    with wave.open(out, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(pcm)
    return out.getvalue(), len(pcm) / 32000


def _wav_pcm16k(wav_bytes: bytes) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as source:
        return source.readframes(source.getnframes())


def _funasr_text(message: dict[str, Any]) -> str:
    direct = str(message.get("text") or "").strip()
    if direct:
        return direct
    sents = message.get("stamp_sents")
    if not isinstance(sents, list):
        return ""
    return "".join(
        str(item.get("text_seg") or "").replace(" ", "") for item in sents if isinstance(item, dict)
    ).strip()


def _funasr_ws_url(token: str) -> str:
    from urllib.parse import quote

    from app.infrastructure.market_bridge.settings import _market_api_base_url

    base = _market_api_base_url().rstrip("/")
    scheme, _, host = base.partition("://")
    return f"{'wss' if scheme == 'https' else 'ws'}://{host}/api/asr/funasr?token={quote(token, safe='')}"


def _connect_funasr(ws_url: str, *, open_timeout: float):
    import websockets

    from app.infrastructure.modstore_transport import market_local_address

    local_address = market_local_address()
    return websockets.connect(
        ws_url,
        open_timeout=open_timeout,
        close_timeout=2,
        proxy=None,
        local_addr=(local_address, 0) if local_address else None,
    )


_FUNASR_STREAM_CONFIG = {
    "mode": "2pass",
    "chunk_size": [5, 10, 5],
    "chunk_interval": 10,
    "encoder_chunk_look_back": 4,
    "decoder_chunk_look_back": 0,
    "wav_name": "mic",
    "wav_format": "pcm",
    "audio_fs": 16000,
    "is_speaking": True,
    "itn": True,
}


async def _platform_funasr_transcribe(token: str, wav: bytes) -> str:
    """平台 FunASR WebSocket：MiMo ASR 尚未上线时的可用识别通道。"""
    try:
        import websockets  # noqa: F401 - 仅探测语音通道组件是否可用
        from websockets.exceptions import WebSocketException
    except ImportError:
        raise HTTPException(503, "本机缺少语音通道组件") from None

    pcm = _wav_pcm16k(wav)
    if not pcm:
        raise HTTPException(422, "录音为空")

    try:
        return await _funasr_stream(_funasr_ws_url(token), pcm)
    except HTTPException:
        raise
    except (OSError, TimeoutError, WebSocketException) as exc:
        logger.warning("platform FunASR websocket failed: %s", type(exc).__name__)
        raise HTTPException(503, "平台语音识别连接失败") from None


async def _funasr_stream(ws_url: str, pcm: bytes) -> str:
    import json as _json

    async with _connect_funasr(ws_url, open_timeout=10) as ws:
        try:
            ready = _json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        except (TimeoutError, ValueError, TypeError):
            raise HTTPException(504, "平台语音识别连接超时") from None
        if isinstance(ready, dict) and ready.get("type") == "error":
            raise HTTPException(503, "平台语音识别服务未启动")
        await ws.send(_json.dumps(_FUNASR_STREAM_CONFIG))
        # 60ms 一包（16k mono s16le），与平台前端一致。
        for offset in range(0, len(pcm), 1920):
            await ws.send(pcm[offset : offset + 1920])
        await ws.send(_json.dumps({"is_speaking": False}))

        deadline = time.monotonic() + 12
        partial = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except TimeoutError:
                break
            try:
                message = _json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(message, dict):
                continue
            if message.get("type") == "error":
                raise HTTPException(502, "平台语音识别失败")
            text = _funasr_text(message)
            if not text:
                continue
            mode = str(message.get("mode") or "")
            if "offline" in mode:
                return text
            partial = text
        return partial


async def _platform_transcribe(
    request: Request, path: Path, language: str | None
) -> dict[str, Any]:
    import httpx

    from app.fastapi_routes.ai_assistant_tts import _session_market_token
    from app.infrastructure.market_bridge.http_transport import _auth_header
    from app.infrastructure.market_bridge.settings import _market_api_base_url
    from app.infrastructure.modstore_transport import httpx_async_client

    token = _session_market_token(request)
    if not token:
        raise HTTPException(401, "当前账户未连接平台")
    wav, duration = await run_in_threadpool(_asr_wav, path)
    failure: HTTPException | None = None
    try:
        async with httpx_async_client(timeout=75.0) as client:
            response = await client.post(
                f"{_market_api_base_url()}/api/workbench/asr",
                headers={"Authorization": _auth_header(token)},
                files={"file": ("speech.wav", wav, "audio/wav")},
                data={"language": language if language in {"zh", "en"} else "auto"},
            )
        if response.status_code != 200:
            raise HTTPException(response.status_code, "平台语音识别不可用，请核对额度及服务状态")
        result = response.json()
        if (
            not isinstance(result, dict)
            or result.get("provider") != "mimo"
            or not isinstance(result.get("text"), str)
        ):
            raise ValueError("invalid platform response")
    except HTTPException as exc:
        failure = exc
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning("platform MiMo ASR failed: %s", type(exc).__name__)
        failure = HTTPException(502, "平台语音识别请求失败，请勿自动重试")
    else:
        return {
            "text": result["text"],
            "language": result.get("language", ""),
            "audio_seconds": duration,
            "cold_start": False,
            "model_loaded": True,
        }

    # 生产尚未上线 MiMo ASR 时退回平台已有的 FunASR 实时识别。
    assert failure is not None
    logger.info("falling back to platform FunASR: %s", failure.detail)
    try:
        text = await _platform_funasr_transcribe(token, wav)
    except HTTPException as exc:
        logger.warning("platform FunASR unavailable: %s", exc.detail)
        text = ""
    if text.strip():
        return {
            "text": text,
            "language": "",
            "audio_seconds": duration,
            "cold_start": False,
            "model_loaded": True,
            "engine": "funasr",
        }

    # 平台两条 ASR 通道都不可用时，用本机 faster-whisper 兜底，保证语音通话可用。
    local = await run_in_threadpool(_run_transcribe, path, language)
    local["engine"] = "local-whisper"
    return local


@router.post("/transcribe")
async def transcribe_audio(
    request: Request,
    file: UploadFile = File(..., description="按住说话录制的音频（webm/ogg/wav/m4a）"),
    language: str | None = Form(default=None, description="ISO 语言代码，如 zh/en；留空走默认"),
):
    """短语音转文字：直接把 MediaRecorder 的 blob 发上来即可。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="录音内容为空")
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"录音文件过大：{len(raw)} 字节，上限 {_MAX_UPLOAD_BYTES} 字节",
        )

    tmp_path = _save_upload_to_tempfile(file, raw)
    t0 = time.monotonic()
    try:
        result = (
            await _platform_transcribe(request, tmp_path, language)
            if _env("XCAGI_CHAT_ASR_PROVIDER", "mimo").lower() == "mimo"
            else _run_transcribe(tmp_path, language)
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except RECOVERABLE_ERRORS as exc:
            logger.debug("删除 ASR 临时文件失败（可忽略）: %s", exc)
    elapsed_ms = int((time.monotonic() - t0) * 1000)

    return {
        "success": True,
        "data": {
            **result,
            "elapsed_ms": elapsed_ms,
            "bytes": len(raw),
        },
    }


@router.post("/turn-detect")
async def detect_turn_complete(
    file: UploadFile = File(..., description="16 kHz 单声道 PCM16 WAV，用于判断这句话是否说完"),
    threshold: float = Form(default=0.5, description="判停阈值（0.05–0.95），越低越容易判定说完"),
):
    """Smart Turn v3.2 本地端点检测：避免把语气词或半句话直接发出去。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="录音内容为空")
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"录音文件过大：{len(raw)} 字节")
    try:
        from app.application.voice.smart_turn import predict_turn_complete

        result = await asyncio.to_thread(predict_turn_complete, raw, threshold)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except RECOVERABLE_ERRORS as exc:
        logger.warning("smart-turn 判断失败，按“已说完”继续：%s", exc)
        return {"success": True, "data": {"complete": True, "probability": None, "degraded": True}}
    return {"success": True, "data": result}


@router.get("/health")
async def voice_health():
    """轻量健康检查：只检查 faster-whisper 是否可导入，不触发模型加载（避免健康检查拖慢冷启动）。"""
    if _env("XCAGI_CHAT_ASR_PROVIDER", "mimo").lower() == "mimo":
        return {
            "success": True,
            "data": {
                "ready": False,
                "reason": "平台识别状态尚未验证",
                "model": "mimo-v2.5-asr",
                "device_hint": "platform",
                "model_loaded": False,
            },
        }
    try:
        import faster_whisper  # noqa: F401 — 仅检查可导入性，不加载模型

        ready = True
        reason = ""
    except RECOVERABLE_ERRORS:
        ready = False
        reason = "faster-whisper not installed"
    return {
        "success": True,
        "data": {
            "ready": ready,
            "reason": reason,
            "model": _resolve_model_name(),
            "device_hint": _resolve_device(),
            "model_loaded": _model_is_loaded(),
        },
    }


@router.post("/warm")
def voice_warm():
    """Best-effort model warm so the first push-to-talk is not a 6–7s cold load.

    Safe: only loads into memory; does not delete data or change config.
    Disabled when XCAGI_CHAT_ASR_WARM=0.
    """
    if _env("XCAGI_CHAT_ASR_PROVIDER", "mimo").lower() == "mimo":
        return {
            "success": True,
            "data": {"warmed": False, "skipped": True, "model_loaded": False, "provider": "mimo"},
        }
    if (_env("XCAGI_CHAT_ASR_WARM", "1") or "1").strip().lower() in {"0", "false", "off", "no"}:
        return {
            "success": True,
            "data": {
                "warmed": False,
                "skipped": True,
                "model_loaded": _model_is_loaded(),
            },
        }
    already = _model_is_loaded()
    if already:
        return {
            "success": True,
            "data": {"warmed": True, "skipped": True, "model_loaded": True, "cold_start": False},
        }
    t0 = time.monotonic()
    _get_model()
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    logger.info("voice model warm completed in %sms", elapsed_ms)
    return {
        "success": True,
        "data": {
            "warmed": True,
            "skipped": False,
            "model_loaded": True,
            "cold_start": True,
            "elapsed_ms": elapsed_ms,
        },
    }


# ---------------------------------------------------------------------------
# 语音指令统一进入聊天应用服务与 LangGraph
# ---------------------------------------------------------------------------


def _transcribe_audio(file_path: Path, language: str | None = None) -> str:
    """把 ASR 结果压成纯文本，供 /command 与 /transcribe 共用。"""
    result = _run_transcribe(file_path, language)
    return (result.get("text") or "").strip()


@router.post("/command")
async def voice_command(
    request: Request,
    file: UploadFile = File(..., description="按住说话录制的音频（webm/ogg/wav/m4a）"),
    auto_execute: bool = Form(default=False, description="是否把识别文本交给智能对话处理"),
    session_id: str = Form(default="", description="会话 ID，用于记忆与执行链路追踪"),
    language: str | None = Form(default=None, description="ISO 语言代码，留空走默认"),
):
    """ASR 后复用智能对话：不做第二次意图判决，也不直接调用业务工具。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="录音内容为空")
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"录音文件过大：{len(raw)} 字节，上限 {_MAX_UPLOAD_BYTES} 字节",
        )

    tmp_path = _save_upload_to_tempfile(file, raw)
    started = time.monotonic()
    try:
        text = (
            (await _platform_transcribe(request, tmp_path, language))["text"]
            if _env("XCAGI_CHAT_ASR_PROVIDER", "mimo").lower() == "mimo"
            else _transcribe_audio(tmp_path, language)
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except RECOVERABLE_ERRORS as exc:
            logger.debug("删除 ASR 临时文件失败（可忽略）: %s", exc)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if not text:
        return {
            "success": True,
            "data": {
                "text": "",
                "executed": False,
                "result": None,
                "reason": "asr_empty",
                "session_id": session_id,
                "elapsed_ms_asr": elapsed_ms,
            },
        }

    executed = False
    result: dict[str, Any] | None = None
    reason = "auto_execute_disabled"
    if auto_execute:
        try:
            from app.application.ai_chat.compat.helpers import (
                _runtime_context_with_authenticated_actor,
            )
            from app.application.ai_chat_app_service import get_ai_chat_app_service
            from app.fastapi_routes.ai_intent import _public_unified_chat_payload

            runtime_context = _runtime_context_with_authenticated_actor(request, {})
            if session_id:
                runtime_context["session_id"] = session_id
                runtime_context["conversation_id"] = session_id
            from app.application.ai_chat.chat_evidence import prepare_chat_evidence

            runtime_context = prepare_chat_evidence(request, runtime_context, text)
            runtime_context.pop("_chat_evidence_prepared_marker", None)
            payload = get_ai_chat_app_service().process_chat(
                user_id=str(
                    runtime_context.get("actor_id") or runtime_context.get("user_id") or "default"
                ),
                message=text,
                context=runtime_context,
                source="voice",
                file_context={},
            )
            result = (
                _public_unified_chat_payload(payload)
                if isinstance(payload, dict)
                else {"response": str(payload)}
            )
            if not isinstance(result, dict):
                raise ValueError("Invalid public chat response shape")
            details = result.get("data") or {}
            if not isinstance(details, dict):
                details = {}
            inner = details.get("data")
            if not isinstance(inner, dict):
                inner = {}
            node_results = inner.get("node_results")
            execution = result.get("execution") or inner.get("execution")
            executed = (isinstance(execution, dict) and execution.get("committed") is True) or any(
                isinstance(node, dict) and node.get("success") is True
                for node in (node_results if isinstance(node_results, list) else [])
            )
            reason = (
                "requires_reconciliation"
                if result.get("requires_reconciliation") is True
                else "executed"
                if executed
                else "workflow_pending_or_not_executed"
            )
        except RECOVERABLE_ERRORS:
            logger.exception("语音命令转智能对话主链失败")
            reason = "execution_failed"
            result = {"success": False, "message": "智能对话处理暂时不可用"}

    return {
        "success": True,
        "data": {
            "text": text,
            "executed": executed,
            "result": result,
            "reason": reason,
            "session_id": session_id,
            "elapsed_ms_asr": elapsed_ms,
        },
    }


def _ws_session_id(ws: WebSocket) -> str:
    try:
        from app.config import Config

        cookie_name = getattr(Config, "SESSION_COOKIE_NAME", "session_id")
        return str(ws.cookies.get(cookie_name) or ws.query_params.get("session_id") or "").strip()
    except RECOVERABLE_ERRORS:
        return ""


def _ws_market_token(ws: WebSocket) -> str:
    session_id = _ws_session_id(ws)
    if not session_id:
        return ""
    try:
        from app.application.market_account import session_market_token

        return str(session_market_token(session_id) or "").strip()
    except RECOVERABLE_ERRORS:
        return ""


@router.websocket("/stream")
async def voice_stream(ws: WebSocket):
    """浏览器 PCM 分片 → 平台 FunASR 2pass 流式识别。

    流式通道不可用（未登录平台/平台 ASR 未启动）时立即回 unavailable，
    前端据此回退到「录完整段再上传」，不会让通话失败。
    """
    import json as _json

    await ws.accept()
    token = _ws_market_token(ws)
    if not token:
        await ws.send_json({"type": "unavailable", "reason": "no_session"})
        await ws.close()
        return
    try:
        from websockets.exceptions import WebSocketException
    except ImportError:
        await ws.send_json({"type": "unavailable", "reason": "no_component"})
        await ws.close()
        return
    try:
        upstream = await _connect_funasr(_funasr_ws_url(token), open_timeout=6)
    except (OSError, TimeoutError, WebSocketException):
        await ws.send_json({"type": "unavailable", "reason": "platform"})
        await ws.close()
        return

    state = {"done": False, "text": ""}

    async def send_json(payload: dict[str, Any]) -> None:
        try:
            await ws.send_json(payload)
        except RECOVERABLE_ERRORS:
            return

    async def pump_upstream() -> None:
        try:
            ready = _json.loads(await asyncio.wait_for(upstream.recv(), timeout=6))
            if isinstance(ready, dict) and ready.get("type") == "error":
                await send_json({"type": "unavailable", "reason": "platform"})
                return
            await upstream.send(_json.dumps(_FUNASR_STREAM_CONFIG))
            await send_json({"type": "ready"})
            while True:
                message = _json.loads(await upstream.recv())
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "error":
                    await send_json({"type": "error"})
                    return
                text = _funasr_text(message)
                if not text:
                    continue
                state["text"] = text
                if "offline" in str(message.get("mode") or ""):
                    state["done"] = True
                    await send_json({"type": "final", "text": text})
                    return
                await send_json({"type": "partial", "text": text})
        except asyncio.CancelledError:
            raise
        except (TimeoutError, ValueError, TypeError, OSError, WebSocketException):
            return

    async def pump_client() -> None:
        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                chunk = message.get("bytes")
                if chunk:
                    await upstream.send(chunk)
                    continue
                raw = message.get("text") or ""
                try:
                    control = _json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(control, dict) or control.get("type") != "end":
                    continue
                await upstream.send(_json.dumps({"is_speaking": False}))
                deadline = time.monotonic() + 8
                while not state["done"] and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                state["done"] = True
                await send_json({"type": "final", "text": state["text"]})
                return
        except WebSocketDisconnect:
            return
        except RECOVERABLE_ERRORS:
            return

    tasks = [asyncio.create_task(pump_upstream()), asyncio.create_task(pump_client())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await upstream.close()
        except RECOVERABLE_ERRORS:
            pass
        try:
            await ws.close()
        except RECOVERABLE_ERRORS:
            pass
