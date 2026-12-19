"""供风格校准和前台只读分析共用的异步对话适配器。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class PersonaLlmClient:
    """同步 OpenAI 兼容客户端 → 异步 ``chat_completion`` 适配器。"""

    def __init__(self, temperature: float = 0.0, max_tokens: int = 300, model: str | None = None):
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._model = model

    async def chat_completion(self, messages: list[dict]) -> dict[str, Any]:
        return await asyncio.to_thread(self._call_sync, messages)

    def _call_sync(self, messages: list[dict]) -> dict[str, Any]:
        from openai import APIConnectionError, APITimeoutError

        from app.infrastructure.llm.client import (
            get_openai_compatible_client,
            resolve_chat_model,
        )

        from app.application.workflow.multimodal_user_content import messages_have_image_parts

        client = get_openai_compatible_client()
        # Let the authenticated account resolve its signed vision route before selecting a text model.
        native = getattr(client, "is_modstore_openai_compatible", False) is True
        model = self._model or (None if native and messages_have_image_parts(messages) else resolve_chat_model())
        create = client.chat.completions.create
        from app.infrastructure.chat_stream_lifetime import current_lifetime
        from app.infrastructure.llm.model_admission import admit_model_call, model_call_slot

        lifetime = current_lifetime.get()
        options = {}
        if lifetime is not None and native:
            # The adapter strips the callback and fires it for content, never for keepalives.
            options["_processing_status"] = lifetime.publish_model_activity

        with model_call_slot(None, profile="persona"):
            admit_model_call(None, profile="persona")
            try:
                resp = create(
                    model=model,
                    messages=messages,
                    temperature=self._temperature,
                    max_tokens=self._max_tokens,
                    **options,
                )
            except APITimeoutError as exc:
                raise TimeoutError("Persona LLM API timed out") from exc
            except APIConnectionError as exc:
                raise ConnectionError("Persona LLM API unavailable") from exc
        choice = resp.choices[0]
        result: dict[str, Any] = {"message": {"content": choice.message.content}}
        if reason := getattr(choice, "finish_reason", None):
            result["finish_reason"] = reason
        return {"choices": [result]}
