"""Tests for app.fastapi_routes.voice_routes — extended coverage (ext2).

Focus: _env, _resolve_device, _resolve_compute_type, _resolve_model_name,
_get_model (cache hit/miss, ImportError, RECOVERABLE_ERRORS), _save_upload_to_tempfile
(suffix detection), _run_transcribe, transcribe_audio route (empty file, too large,
success), voice_health route.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from huggingface_hub.errors import LocalEntryNotFoundError

from app.fastapi_routes.voice_routes import (
    _MAX_UPLOAD_BYTES,
    _env,
    _get_model,
    _resolve_compute_type,
    _resolve_device,
    _resolve_model_name,
    _resolve_model_source,
    _run_transcribe,
    _save_upload_to_tempfile,
    router,
)


def test_admin_stream_uses_admin_session_and_final_evidence(client, monkeypatch):
    monkeypatch.setenv("XCAGI_CHAT_ASR_PROVIDER", "mimo")
    client.cookies.update({"admin_session_id": "admin-test", "session_id": "enterprise-test"})
    upstream = AsyncMock()
    upstream.recv.side_effect = [
        '{"type":"connected"}', '{"mode":"2pass-online","text":"查询"}',
        '{"mode":"2pass-offline","text":"查询库存"}',
    ]
    with (
        patch("app.application.market_account.session_market_token", side_effect=lambda sid: sid) as lookup,
        patch("app.fastapi_routes.voice_routes._connect_funasr", AsyncMock(return_value=upstream)),
    ):
        with client.websocket_connect("/api/voice/stream?client_shell=admin", headers={"origin": "http://testserver"}) as ws:
            assert ws.receive_json()["type"] == "ready"
            assert ws.receive_json()["type"] == "partial"
            assert ws.receive_json() == {"type": "final", "text": "查询库存"}
        lookup.assert_called_once_with("admin-test")
        health = client.get("/api/voice/health", headers={"X-XCMAX-Client-Shell": "admin"}).json()["data"]
        assert health["ready"] and health["engine"] == "funasr"
        assert not client.get("/api/voice/health").json()["data"]["ready"]


async def test_funasr_requires_second_pass_even_on_timeout():
    from app.fastapi_routes.voice_routes import _funasr_final

    preview = AsyncMock()
    ws = AsyncMock()
    ws.recv.side_effect = ['{"mode":"2pass-online","text":"查询"}', TimeoutError()]
    with pytest.raises(TimeoutError):
        await _funasr_final(ws, preview)
    preview.assert_awaited_once_with({"type": "partial", "text": "查询"})
    ws.recv.side_effect = ['{"mode":"2pass-offline","text":"查询库存"}']
    assert await _funasr_final(ws) == "查询库存"


@pytest.fixture(autouse=True)
def legacy_local_voice(monkeypatch):
    monkeypatch.setenv("XCAGI_CHAT_ASR_PROVIDER", "local")


@pytest.mark.parametrize(
    "disabled,loaded,unavailable",
    [(True, False, False), (False, True, False), (False, False, False), (False, False, True)],
)
def test_voice_warm_contract(client, monkeypatch, disabled, loaded, unavailable):
    monkeypatch.setenv("XCAGI_CHAT_ASR_WARM", "0" if disabled else "1")
    failure = HTTPException(status_code=503, detail="model unavailable") if unavailable else None
    with (
        patch("app.fastapi_routes.voice_routes._model_is_loaded", return_value=loaded),
        patch("app.fastapi_routes.voice_routes._get_model", side_effect=failure) as load,
    ):
        response = client.post("/api/voice/warm")
    if disabled or loaded:
        load.assert_not_called()
    else:
        load.assert_called_once()
    assert response.status_code == (503 if unavailable else 200)
    if not unavailable:
        data = response.json()["data"]
        assert data["warmed"] is (not disabled)
        assert data["model_loaded"] is (loaded or not disabled)
        assert data["skipped"] is (disabled or loaded)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# _env
# ---------------------------------------------------------------------------


class TestEnv:
    def test_returns_value(self, monkeypatch):
        monkeypatch.setenv("TEST_VAR", "hello")
        assert _env("TEST_VAR") == "hello"

    def test_returns_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("TEST_VAR", raising=False)
        assert _env("TEST_VAR", default="fallback") == "fallback"

    def test_strips_whitespace(self, monkeypatch):
        monkeypatch.setenv("TEST_VAR", "  spaced  ")
        assert _env("TEST_VAR") == "spaced"

    def test_returns_default_for_none(self, monkeypatch):
        monkeypatch.delenv("TEST_VAR", raising=False)
        assert _env("TEST_VAR") == ""


# ---------------------------------------------------------------------------
# _resolve_device
# ---------------------------------------------------------------------------


class TestResolveDevice:
    def test_explicit_cpu(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "cpu")
        assert _resolve_device() == "cpu"

    def test_explicit_cuda(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "cuda")
        assert _resolve_device() == "cuda"

    def test_explicit_uppercase(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "CPU")
        assert _resolve_device() == "cpu"

    def test_invalid_falls_back_to_torch(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "invalid")
        # Falls back to torch.cuda.is_available()
        try:
            import torch

            expected = "cuda" if torch.cuda.is_available() else "cpu"
            assert _resolve_device() == expected
        except ImportError:
            assert _resolve_device() == "cpu"

    def test_empty_falls_back_to_torch(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_ASR_DEVICE", raising=False)
        try:
            import torch

            expected = "cuda" if torch.cuda.is_available() else "cpu"
            assert _resolve_device() == expected
        except ImportError:
            assert _resolve_device() == "cpu"

    def test_torch_import_error_returns_cpu(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "invalid")
        # Force ImportError on torch
        import builtins

        original_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "torch":
                raise ImportError("no torch")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            assert _resolve_device() == "cpu"


# ---------------------------------------------------------------------------
# _resolve_compute_type
# ---------------------------------------------------------------------------


class TestResolveComputeType:
    def test_explicit_value(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", "float32")
        assert _resolve_compute_type("cpu") == "float32"

    def test_default_for_cpu(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", raising=False)
        assert _resolve_compute_type("cpu") == "int8"

    def test_default_for_cuda(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", raising=False)
        assert _resolve_compute_type("cuda") == "float16"

    def test_explicit_overrides_device_default(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", "custom")
        assert _resolve_compute_type("cpu") == "custom"


# ---------------------------------------------------------------------------
# _resolve_model_name
# ---------------------------------------------------------------------------


class TestResolveModelName:
    def test_default_model(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_ASR_MODEL", raising=False)
        assert _resolve_model_name() == "small"

    def test_custom_model(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_MODEL", "medium")
        assert _resolve_model_name() == "medium"

    def test_strips_whitespace(self, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_MODEL", "  tiny  ")
        assert _resolve_model_name() == "tiny"


# ---------------------------------------------------------------------------
# _get_model — caching and errors
# ---------------------------------------------------------------------------


class TestGetModel:
    def test_import_error_raises_503(self, monkeypatch):
        # Reset cache
        import app.fastapi_routes.voice_routes as mod

        mod._model_holder["instance"] = None
        mod._model_holder["signature"] = None

        monkeypatch.delenv("XCAGI_CHAT_ASR_DEVICE", raising=False)
        monkeypatch.delenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", raising=False)

        original_import = (
            __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__
        )

        def fake_import(name, *args, **kwargs):
            if name == "faster_whisper":
                raise ImportError("not installed")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            with pytest.raises(HTTPException) as exc_info:
                _get_model()
            assert exc_info.value.status_code == 503

    def test_recoverable_error_raises_503(self, monkeypatch):
        import app.fastapi_routes.voice_routes as mod

        mod._model_holder["instance"] = None
        mod._model_holder["signature"] = None

        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "cpu")
        monkeypatch.delenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", raising=False)

        mock_whisper_cls = MagicMock(side_effect=RuntimeError("model load failed"))

        with (
            patch.dict(
                "sys.modules",
                {"faster_whisper": MagicMock(WhisperModel=mock_whisper_cls)},
            ),
            patch(
                "app.fastapi_routes.voice_routes._resolve_model_source",
                return_value="small",
            ) as model_source,
        ):
            with pytest.raises(HTTPException) as exc_info:
                _get_model()
            assert exc_info.value.status_code == 503
            assert mod._model_holder["instance"] is None
            assert mod._model_holder["signature"] is None
            model_source.side_effect = RuntimeError("resolver failed")
            with pytest.raises(RuntimeError, match="^resolver failed$"):
                _get_model()
            mock_whisper_cls.assert_called_once()

    def test_cache_hit_returns_cached_instance(self, monkeypatch):
        import app.fastapi_routes.voice_routes as mod

        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "cpu")
        monkeypatch.delenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", raising=False)
        monkeypatch.setenv("XCAGI_CHAT_ASR_MODEL", "small")

        cached = MagicMock()
        mod._model_holder["instance"] = cached
        mod._model_holder["signature"] = ("small", "cpu", "int8")

        mock_whisper_cls = MagicMock()
        with patch.dict(
            "sys.modules",
            {"faster_whisper": MagicMock(WhisperModel=mock_whisper_cls)},
        ):
            result = _get_model()
            assert result is cached
            # WhisperModel should not be called since cache hit
            mock_whisper_cls.assert_not_called()

    def test_cache_miss_loads_new_instance(self, monkeypatch):
        import app.fastapi_routes.voice_routes as mod

        monkeypatch.setenv("XCAGI_CHAT_ASR_DEVICE", "cpu")
        monkeypatch.delenv("XCAGI_CHAT_ASR_COMPUTE_TYPE", raising=False)
        monkeypatch.setenv("XCAGI_CHAT_ASR_MODEL", "small")

        mod._model_holder["instance"] = None
        mod._model_holder["signature"] = None

        mock_instance = MagicMock()
        mock_whisper_cls = MagicMock(return_value=mock_instance)

        with (
            patch.dict(
                "sys.modules",
                {"faster_whisper": MagicMock(WhisperModel=mock_whisper_cls)},
            ),
            patch(
                "app.fastapi_routes.voice_routes._resolve_model_source",
                return_value="small",
            ),
        ):
            result = _get_model()
            assert result is mock_instance
            assert mod._model_holder["instance"] is mock_instance
            assert mod._model_holder["signature"] == ("small", "cpu", "int8")


class TestResolveModelSource:
    def test_cached_model_wins_without_network(self):
        with (
            patch(
                "faster_whisper.utils.download_model",
                return_value="/tmp/cached-whisper",
            ),
            patch("huggingface_hub.snapshot_download") as snapshot_download,
        ):
            assert _resolve_model_source("tiny") == "/tmp/cached-whisper"
            snapshot_download.assert_not_called()

    def test_falls_back_to_reachable_mirror(self, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_ASR_MODEL_ENDPOINTS", raising=False)
        with (
            patch(
                "faster_whisper.utils.download_model",
                side_effect=LocalEntryNotFoundError("not cached"),
            ),
            patch(
                "huggingface_hub.snapshot_download",
                side_effect=[
                    LocalEntryNotFoundError("official unavailable"),
                    "/tmp/mirror-whisper",
                ],
            ) as snapshot_download,
        ):
            assert _resolve_model_source("tiny") == "/tmp/mirror-whisper"
            assert [call.kwargs["endpoint"] for call in snapshot_download.call_args_list] == [
                "https://huggingface.co",
                "https://hf-mirror.com",
            ]

    def test_custom_endpoint_order_is_respected(self, monkeypatch):
        monkeypatch.setenv(
            "XCAGI_CHAT_ASR_MODEL_ENDPOINTS",
            "https://mirror-one.example, https://mirror-two.example",
        )
        with (
            patch(
                "faster_whisper.utils.download_model",
                side_effect=LocalEntryNotFoundError("not cached"),
            ),
            patch(
                "huggingface_hub.snapshot_download",
                return_value="/tmp/custom-whisper",
            ) as snapshot_download,
        ):
            assert _resolve_model_source("tiny") == "/tmp/custom-whisper"
            assert snapshot_download.call_args.kwargs["endpoint"] == "https://mirror-one.example"


# ---------------------------------------------------------------------------
# _save_upload_to_tempfile
# ---------------------------------------------------------------------------


class TestSaveUploadToTempfile:
    def test_with_filename_extension(self, tmp_path):
        upload = MagicMock()
        upload.filename = "audio.webm"
        upload.content_type = ""

        with patch("tempfile.NamedTemporaryFile") as mock_tmp:
            mock_file = MagicMock()
            mock_file.name = str(tmp_path / "audio.webm")
            mock_tmp.return_value = mock_file

            result = _save_upload_to_tempfile(upload, b"data")
            mock_file.write.assert_called_once_with(b"data")
            mock_file.flush.assert_called_once()
            mock_file.close.assert_called_once()

    @pytest.mark.parametrize("mime,suffix", [
        ("audio/webm", ".webm"), ("audio/ogg", ".ogg"), ("audio/mp4", ".m4a"),
        ("audio/m4a", ".m4a"), ("audio/wav", ".wav"), ("audio/wave", ".wav"),
        ("audio/unknown", ".bin"), ("", ".bin"),
    ])
    def test_upload_without_filename(self, mime, suffix):
        with patch("tempfile.NamedTemporaryFile") as tmp:
            tmp.return_value.name = "/tmp/test" + suffix
            _save_upload_to_tempfile(MagicMock(filename=None if mime else "", content_type=mime), b"data")
            assert tmp.call_args.kwargs["suffix"] == suffix


# ---------------------------------------------------------------------------
# _run_transcribe
# ---------------------------------------------------------------------------


class TestRunTranscribe:
    def test_successful_transcription(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_BEAM", "1")
        monkeypatch.delenv("XCAGI_CHAT_ASR_LANGUAGE", raising=False)

        mock_model = MagicMock()
        mock_segment = MagicMock()
        mock_segment.text = "  hello world  "
        mock_info = MagicMock()
        mock_info.language = "en"
        mock_info.duration = 5.0
        mock_model.transcribe.return_value = ([mock_segment], mock_info)

        with patch("app.fastapi_routes.voice_routes._get_model", return_value=mock_model):
            result = _run_transcribe(tmp_path / "audio.webm", None)
            assert result["text"] == "hello world"
            assert result["language"] == "en"
            assert result["audio_seconds"] == 5.0

    def test_with_explicit_language(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_BEAM", "1")
        monkeypatch.delenv("XCAGI_CHAT_ASR_LANGUAGE", raising=False)

        mock_model = MagicMock()
        mock_segment = MagicMock()
        mock_segment.text = "你好"
        mock_info = MagicMock()
        mock_info.language = "zh"
        mock_info.duration = 3.0
        mock_model.transcribe.return_value = ([mock_segment], mock_info)

        with patch("app.fastapi_routes.voice_routes._get_model", return_value=mock_model):
            result = _run_transcribe(tmp_path / "audio.webm", "zh")
            assert result["text"] == "你好"
            assert result["language"] == "zh"

    def test_recoverable_error_raises_500(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_BEAM", "1")

        mock_model = MagicMock()
        mock_model.transcribe.side_effect = RuntimeError("decode failed")

        with patch("app.fastapi_routes.voice_routes._get_model", return_value=mock_model):
            with pytest.raises(HTTPException) as exc_info:
                _run_transcribe(tmp_path / "audio.webm", None)
            assert exc_info.value.status_code == 500

    def test_multiple_segments_concatenated(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_BEAM", "1")

        mock_model = MagicMock()
        seg1 = MagicMock()
        seg1.text = "hello"
        seg2 = MagicMock()
        seg2.text = "world"
        mock_info = MagicMock()
        mock_info.language = "en"
        mock_info.duration = 2.0
        mock_model.transcribe.return_value = ([seg1, seg2], mock_info)

        with patch("app.fastapi_routes.voice_routes._get_model", return_value=mock_model):
            result = _run_transcribe(tmp_path / "audio.webm", None)
            assert result["text"] == "helloworld"


# ---------------------------------------------------------------------------
# transcribe_audio route
# ---------------------------------------------------------------------------


class TestTranscribeAudioRoute:
    def test_default_voice_provider_is_mimo(self, client, monkeypatch):
        monkeypatch.delenv("XCAGI_CHAT_ASR_PROVIDER", raising=False)
        response = client.get("/api/voice/health")
        assert response.json()["data"]["model"] == "mimo-v2.5-asr"

    def test_mimo_conversion_rejects_audio_over_two_minutes(self, tmp_path):
        import wave

        from app.fastapi_routes.voice_routes import _asr_wav

        path = tmp_path / "too-long.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\0\0" * (16000 * 120 + 1))
        with pytest.raises(HTTPException) as exc:
            _asr_wav(path)
        assert exc.value.status_code == 422

    def test_browser_webm_opus_converts_to_mimo_wav(self, tmp_path):
        import av
        import numpy as np

        from app.fastapi_routes.voice_routes import _asr_wav

        try:
            av.codec.Codec("libopus", "w")
        except av.codec.codec.UnknownCodecError:
            pytest.skip("Opus encoder is not available in this test environment")
        path = tmp_path / "recording.webm"
        with av.open(str(path), "w", format="webm") as output:
            stream = output.add_stream("libopus", rate=48000)
            stream.layout = "mono"
            frame = av.AudioFrame.from_ndarray(
                np.zeros((1, 48000), dtype=np.float32), format="flt", layout="mono"
            )
            frame.sample_rate = 48000
            for packet in stream.encode(frame):
                output.mux(packet)
            for packet in stream.encode(None):
                output.mux(packet)
        wav, duration = _asr_wav(path)
        assert wav.startswith(b"RIFF")
        assert duration == pytest.approx(1.0, abs=0.02)

    def test_mimo_warm_skips_local_model_and_health_is_unknown(self, client, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_PROVIDER", "mimo")
        with patch("app.fastapi_routes.voice_routes._get_model") as load:
            warm = client.post("/api/voice/warm")
            health = client.get("/api/voice/health")
        load.assert_not_called()
        assert warm.json()["data"]["skipped"] is True
        assert health.json()["data"]["ready"] is False
        assert health.json()["data"]["model"] == "mimo-v2.5-asr"

    def test_mimo_route_converts_and_uses_current_session(self, client, monkeypatch):
        import io
        import wave

        import httpx

        monkeypatch.setenv("XCAGI_CHAT_ASR_PROVIDER", "mimo")
        monkeypatch.setenv("XCAGI_MARKET_LOCAL_ADDRESS", "192.0.2.10")
        monkeypatch.delenv("XCAGI_MARKET_PROXY", raising=False)
        monkeypatch.setattr(
            "app.fastapi_routes.ai_assistant_tts._session_market_token", lambda request: "token"
        )
        seen = []

        def respond(request):
            seen.append(request)
            return httpx.Response(200, json={"text": "你好", "language": "zh", "provider": "mimo"})

        def transport(**kwargs):
            assert kwargs["local_address"] == "192.0.2.10"
            assert kwargs["trust_env"] is False
            return httpx.MockTransport(respond)

        monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
        stream = io.BytesIO()
        with wave.open(stream, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(b"\0\0" * 1600)
        response = client.post(
            "/api/voice/transcribe",
            files={"file": ("audio.wav", stream.getvalue(), "audio/wav")},
            data={"language": "zh"},
        )
        assert response.status_code == 200
        assert response.json()["data"]["text"] == "你好"
        assert response.json()["data"]["engine"] == "mimo"
        assert client.get("/api/voice/health").json()["data"]["ready"] is True
        with patch("app.fastapi_routes.ai_assistant_tts._session_market_token", return_value="other"):
            assert client.get("/api/voice/health").json()["data"]["ready"] is False
        [upstream] = seen
        assert upstream.url.path == "/api/workbench/asr"
        assert upstream.headers["Authorization"] == "Bearer token"
        assert upstream.headers["Content-Type"].startswith("multipart/form-data; boundary=")
        assert b'filename="speech.wav"' in upstream.content and b"RIFF" in upstream.content

    @pytest.mark.parametrize("stream", [False, True])
    async def test_funasr_connector_uses_xcagi_direct_address(self, monkeypatch, stream):
        import websockets

        from app.fastapi_routes import voice_routes

        monkeypatch.setenv("XCAGI_MARKET_BASE_URL", "https://xiu-ci.com")
        monkeypatch.setenv("XCAGI_MARKET_LOCAL_ADDRESS", "192.0.2.10")
        monkeypatch.setenv("HTTPS_PROXY", "http://environment-proxy.invalid")
        connect = MagicMock()
        monkeypatch.setattr(websockets, "connect", connect)
        if stream:
            socket = MagicMock(accept=AsyncMock(), send_json=AsyncMock(), close=AsyncMock())
            monkeypatch.setattr(voice_routes, "_ws_market_token", lambda ws: "test-token")
            connect.side_effect = AsyncMock(side_effect=OSError("offline"))
            await voice_routes.voice_stream(socket)
            socket.send_json.assert_awaited_once_with({"type": "unavailable", "reason": "platform"})
        else:
            monkeypatch.setattr(voice_routes, "_wav_pcm16k", lambda wav: b"pcm")
            connect.return_value.__aenter__.side_effect = OSError("offline")
            with pytest.raises(HTTPException) as exc:
                await voice_routes._platform_funasr_transcribe("test-token", b"wav")
            assert exc.value.status_code == 503
        connect.assert_called_once_with(
            "wss://xiu-ci.com/api/asr/funasr?token=test-token",
            open_timeout=6 if stream else 10,
            close_timeout=2,
            proxy=None,
            local_addr=("192.0.2.10", 0),
        )

    def test_empty_file_returns_400(self, client: TestClient):
        response = client.post(
            "/api/voice/transcribe",
            files={"file": ("audio.webm", b"", "audio/webm")},
        )
        assert response.status_code == 400
        assert "为空" in response.json()["detail"]

    def test_file_too_large_returns_413(self, client: TestClient):
        # Create a file larger than _MAX_UPLOAD_BYTES
        large_content = b"x" * (_MAX_UPLOAD_BYTES + 1)
        response = client.post(
            "/api/voice/transcribe",
            files={"file": ("audio.webm", large_content, "audio/webm")},
        )
        assert response.status_code == 413
        assert "过大" in response.json()["detail"]

    def test_successful_transcription(self, client: TestClient, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_BEAM", "1")

        mock_result = {
            "text": "hello world",
            "language": "en",
            "audio_seconds": 5.0,
        }

        with patch(
            "app.fastapi_routes.voice_routes._run_transcribe",
            return_value=mock_result,
        ):
            response = client.post(
                "/api/voice/transcribe",
                files={"file": ("audio.webm", b"audio data", "audio/webm")},
            )
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["data"]["text"] == "hello world"
            assert data["data"]["language"] == "en"
            assert data["data"]["bytes"] == len(b"audio data")
            assert "elapsed_ms" in data["data"]


# ---------------------------------------------------------------------------
# voice_health route
# ---------------------------------------------------------------------------


class TestVoiceHealthRoute:
    def test_healthy(self, client: TestClient, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_MODEL", "small")
        monkeypatch.delenv("XCAGI_CHAT_ASR_DEVICE", raising=False)

        # Make faster_whisper importable
        with patch.dict("sys.modules", {"faster_whisper": MagicMock()}):
            response = client.get("/api/voice/health")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["data"]["ready"] is True
            assert data["data"]["reason"] == ""
            assert data["data"]["model"] == "small"

    def test_not_ready(self, client: TestClient, monkeypatch):
        monkeypatch.setenv("XCAGI_CHAT_ASR_MODEL", "small")
        monkeypatch.delenv("XCAGI_CHAT_ASR_DEVICE", raising=False)

        original_import = (
            __builtins__.__import__ if hasattr(__builtins__, "__import__") else __import__
        )

        def fake_import(name, *args, **kwargs):
            if name == "faster_whisper":
                raise ImportError("not installed")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=fake_import):
            response = client.get("/api/voice/health")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["data"]["ready"] is False
            assert "not installed" in data["data"]["reason"]
