"""Validate the controlled Responses tool catalog, output items and streamed arguments."""

from __future__ import annotations

from typing import Any, NoReturn, get_args

from fastapi import HTTPException

from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.infrastructure.llm.response_completion import strict_json_loads

# 0.171 registers these local helper functions even when no business permission
# was granted to them. Keep the model's catalog limited to the bound MCP bridge.
# Unknown functions still fail admission; this list is tied to the pinned CLI.
_LOCAL_HELPERS = frozenset(
    {
        "list_mcp_resources",
        "list_mcp_resource_templates",
        "read_mcp_resource",
        "request_user_input",
        "view_image",
        "get_goal",
        "create_goal",
        "update_goal",
    }
)


class ModelGatewayContractError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _ModelOutputItemError(ValueError):
    def __init__(self, reason: str, **fields: str | None) -> None:
        super().__init__("Model output item did not match the controlled response contract")
        self.diagnostic = {"reason": reason, **fields}


def _validate_tools(tools: Any) -> None:
    from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

    if not isinstance(tools, list):
        raise HTTPException(400, "Invalid model tool list")
    for tool in tools:
        if not isinstance(tool, dict):
            raise HTTPException(400, "Invalid model tool")
        name = tool.get("name", "")
        # Xiaox can group MCP functions in a namespace. Only our bridge is valid.
        if tool.get("type") == "namespace" and name == "mcp__xcmax":
            children = tool.get("tools")
            if not isinstance(children, list) or any(
                not isinstance(item, dict) for item in children
            ):
                raise HTTPException(400, "Invalid model tool namespace")
            _validate_tools(
                [{**item, "name": f"mcp__xcmax__{item.get('name', '')}"} for item in children]
            )
        elif tool.get("type") != "function" or name not in {
            f"mcp__xcmax__{item}" for item in XIAOX_TOOL_NAMES
        }:
            raise HTTPException(403, "Only the controlled XCMAX MCP tools are allowed")


def _controlled_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        raise HTTPException(400, "Invalid model tool list")
    controlled = [
        tool
        for tool in tools
        if not (
            isinstance(tool, dict)
            and tool.get("type") == "function"
            and tool.get("name") in _LOCAL_HELPERS
        )
    ]
    _validate_tools(controlled)
    return controlled


def _validate_output_item(item: Any) -> None:
    from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

    if not isinstance(item, dict):
        raise _ModelOutputItemError("item_not_object")
    kind = item.get("type")
    if not isinstance(kind, str):
        raise _ModelOutputItemError("item_type_not_string")
    if kind in {"message", "reasoning", "compaction"}:
        return
    if kind != "function_call":
        from openai.types.responses import ResponseOutputItem

        # Report only the SDK's public discriminator values, never arbitrary provider text.
        item_models = get_args(get_args(ResponseOutputItem)[0])
        known_type = any(
            kind in get_args(model.model_fields["type"].annotation) for model in item_models
        )
        raise _ModelOutputItemError(
            "item_type_not_allowed", item_type=kind if known_type else "unrecognized"
        )
    name, namespace = item.get("name"), item.get("namespace")
    flat_names = {f"mcp__xcmax__{tool}" for tool in XIAOX_TOOL_NAMES}
    if isinstance(name, str) and (
        (namespace == "mcp__xcmax" and name in XIAOX_TOOL_NAMES)
        or (namespace in (None, "") and name in flat_names)
    ):
        return
    raise _ModelOutputItemError(
        "function_identity_not_allowed",
        item_type=kind,
        namespace=namespace if namespace in (None, "", "mcp__xcmax") else "unrecognized",
        name=name
        if isinstance(name, str) and name in flat_names.union(XIAOX_TOOL_NAMES, _LOCAL_HELPERS)
        else "unrecognized",
    )


def _validate_model_output(response: Any) -> None:
    if not isinstance(response, dict) or not isinstance(response.get("output", []), list):
        raise ValueError("Invalid model response")
    call_ids: set[str] = set()
    item_ids: set[str] = set()
    for item in response.get("output", []):
        _validate_output_item(item)
        if item.get("type") == "function_call" and response.get("status") == "completed":
            _function_arguments(item.get("arguments"))
            call_id, item_id = item.get("call_id"), item.get("id")
            if (
                not isinstance(call_id, str)
                or not call_id.strip()
                or len(call_id) > 256
                or call_id in call_ids
                or item_id is not None
                and (not isinstance(item_id, str) or not item_id.strip() or item_id in item_ids)
            ):
                raise ModelGatewayContractError(
                    "model_tool_identity_invalid", "Tool output identity is missing or duplicated"
                )
            call_ids.add(call_id)
            if item_id is not None:
                item_ids.add(item_id)


def _function_arguments(raw: Any) -> str:
    """Validate the encoded argument object before the SDK can execute it."""
    try:
        parsed = strict_json_loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict):
        raise ModelGatewayContractError("model_tool_arguments_invalid", "Expected a JSON object")
    return canonical_digest(parsed)


def _validated_tool_frames(frames: list[bytes], response: dict[str, Any]) -> list[bytes]:
    """Only release original SDK frames whose tool facts match the final snapshot."""
    output = response["output"]
    final_arguments = {
        index: _function_arguments(item.get("arguments"))
        for index, item in enumerate(output)
        if item.get("type") == "function_call"
    }
    retained: list[bytes] = []
    seen: dict[tuple[str, int], str] = {}
    fragments: dict[int, list[str]] = {}
    arguments_done: set[int] = set()

    def conflict() -> NoReturn:
        raise ModelGatewayContractError(
            "model_tool_stream_conflict", "Streamed tool facts conflict with the final response"
        )

    for frame in frames:
        event = strict_json_loads(frame.removeprefix(b"data: ").strip())
        kind, item = event.get("type"), event.get("item")
        item_event = (
            kind in {"response.output_item.added", "response.output_item.done"}
            and isinstance(item, dict)
            and item.get("type") == "function_call"
        )
        argument_event = kind in {
            "response.function_call_arguments.delta",
            "response.function_call_arguments.done",
        }
        if not (item_event or argument_event):
            retained.append(frame)
            continue
        index = event.get("output_index")
        if type(index) is not int or not 0 <= index < len(output):
            conflict()
        final = output[index]
        if final.get("type") != "function_call":
            conflict()
        expected_arguments = final_arguments[index]
        if item_event:
            if any(
                (item.get(key) or "") != (final.get(key) or "")
                for key in ("id", "call_id", "name", "namespace")
            ):
                conflict()
            raw = item.get("arguments")
        else:
            if (
                not final.get("id")
                or event.get("item_id") != final["id"]
                or ("name" in event and event["name"] != final["name"])
            ):
                conflict()
            raw = event.get("delta" if kind.endswith(".delta") else "arguments")
        if not isinstance(raw, str):
            conflict()
        if kind == "response.function_call_arguments.delta":
            if index in arguments_done:
                conflict()
            fragments.setdefault(index, []).append(raw)
        else:
            digest = raw if kind.endswith(".added") else _function_arguments(raw)
            key = (kind, index)
            if key in seen:
                if seen[key] != digest:
                    conflict()
                continue  # Repeated item/done observations cannot dispatch another action.
            seen[key] = digest
            if kind.endswith(".added"):
                if index in fragments:
                    conflict()
                fragments[index] = [raw]
            else:
                if digest != expected_arguments or (
                    index in fragments
                    and _function_arguments("".join(fragments[index])) != expected_arguments
                ):
                    conflict()
                arguments_done.add(index)
        retained.append(frame)
    for index, chunks in fragments.items():
        if _function_arguments("".join(chunks)) != final_arguments[index]:
            conflict()
    return retained
