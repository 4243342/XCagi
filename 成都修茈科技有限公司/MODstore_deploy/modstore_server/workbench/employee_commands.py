"""Employee commands for workbench delivery."""

from __future__ import annotations

import io
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, cast

from fastapi import Depends, HTTPException, UploadFile
from sqlalchemy.orm import Session

from modstore_server.api.deps import _get_current_user
from modstore_server.models import User
from modstore_server.operational_errors import RECOVERABLE_ERRORS
from modstore_server.workbench.catalog import (
    _load_registry_aligned_employee_manifest,
    employee_commerce,
    store_employee_archive,
)
from modstore_server.workbench.schemas import (
    EmployeeBenchAutoFixBody,
    EmployeeBenchRequest,
    EmployeePublishRequest,
    EmployeeSyncTestRequest,
)

_LOG = logging.getLogger("modstore_server.workbench_api")


@dataclass(frozen=True)
class EmployeeCommandPorts:
    database: Callable[[], Callable[[], Session]]
    library: Callable[[], Path]
    materialize: Callable[..., bool]


async def employee_bench_test(
    body: EmployeeBenchRequest,
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    """
    1. LLM 生成 1-5 级（每级 3 条）共 15 项测试任务
    2. 逐条执行并记录 ok / cost_tokens / duration_ms
    3. 量化打分 + 五维审核
    4. 返回完整报告，前端据此决定是否允许上架
    """
    from modstore_server.employee_bench import generate_bench_tasks, run_and_score_bench

    employee_id = (body.employee_id or "").strip()
    if not employee_id:
        raise HTTPException(400, "employee_id 不能为空")
    ports.materialize(employee_id)
    pack_dir = ports.library() / employee_id
    brief = ""
    panel_summary = ""
    mf_path = pack_dir / "manifest.json"
    if mf_path.is_file():
        try:
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            brief = (
                str(mf.get("description") or "")
                or str(mf.get("identity", {}).get("description") or "")
            )[:800]
            rows = mf.get("workflow_employees") or []
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                panel_summary = str(rows[0].get("panel_summary") or "").strip()[:400]
        except RECOVERABLE_ERRORS:
            pass
    sf = ports.database()
    with sf() as db:
        from modstore_server.services.llm import resolve_platform_bench_llm

        prov, mdl = resolve_platform_bench_llm()
        if not prov or not mdl:
            raise HTTPException(
                503,
                "基准测试需要平台 LLM 密钥（服务端环境变量），当前未配置。请联系运维设置 MODSTORE_EMPLOYEE_BENCH_PROVIDER + MODSTORE_EMPLOYEE_BENCH_MODEL 及对应供应商的 API Key 环境变量。",
            )
        try:
            task_list = await generate_bench_tasks(
                brief or employee_id,
                panel_summary,
                db=db,
                user_id=cast(int, user.id),
                provider=prov,
                model=mdl,
                use_platform_dispatch=True,
                strict=True,
            )
        except RuntimeError as exc:
            raise HTTPException(502, f"基准任务生成失败（LLM 调用）：{exc}") from exc
        report = await run_and_score_bench(
            employee_id,
            task_list,
            db=db,
            user=user,
            bench_llm_override=(prov, mdl),
            per_dimension_ids=body.per_dimension_ids,
        )
    _save_bench_record(ports, employee_id, report)
    return {"ok": True, "employee_id": employee_id, **report}


def _bench_record_path(ports, employee_id: str):
    return ports.library() / employee_id / "bench_report.json"


def _save_bench_record(ports, employee_id: str, report: dict) -> None:
    import time

    try:
        path = _bench_record_path(ports, employee_id)
        if not path.parent.is_dir():
            return
        payload = {"employee_id": employee_id, "saved_at": int(time.time()), "bench": report}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except RECOVERABLE_ERRORS:
        pass


def _bump_patch_version(version: str) -> str:
    parts = [p for p in str(version or "").strip().split(".") if p.isdigit()]
    if len(parts) < 2:
        return "1.0.1"
    while len(parts) < 3:
        parts.append("0")
    patch = int(parts[2]) + 1
    minor = int(parts[1])
    if patch >= 10:
        minor += 1
        patch = 0
    return f"{int(parts[0])}.{minor}.{patch}"


def _extract_json_object(raw: str) -> dict | None:
    text = (raw or "").strip()
    if not text:
        return None
    fenced = re.findall(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    for candidate in [*reversed(fenced), text]:
        try:
            obj = json.loads(candidate.strip())
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start : idx + 1])
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


async def employee_bench_optimize(
    employee_id: str,
    dimension: str,
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    from modstore_server.services.llm import (
        chat_dispatch_via_platform_only,
        resolve_platform_bench_llm,
    )

    eid = (employee_id or "").strip()
    dim_key = (dimension or "").strip()
    if not eid:
        raise HTTPException(400, "employee_id 不能为空")
    if not dim_key:
        raise HTTPException(400, "dimension 不能为空")
    pack_dir = ports.library() / eid
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        raise HTTPException(404, f"员工包不存在: {eid}")
    record_path = _bench_record_path(ports, eid)
    report: dict = {}
    if record_path.is_file():
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
            report = (record.get("bench") or {}) if isinstance(record, dict) else {}
        except (OSError, json.JSONDecodeError):
            report = {}
    six_raw = report.get("six_dimension")
    six: dict[str, Any] = six_raw if isinstance(six_raw, dict) else {}
    dims_raw = six.get("dimensions")
    dims: dict[str, Any] = dims_raw if isinstance(dims_raw, dict) else {}
    dim_entry = dims.get(dim_key) if isinstance(dims.get(dim_key), dict) else {}
    if not dim_entry:
        raise HTTPException(400, "还没有该维度的基准测试记录，请先运行基准测试")
    label = str(dim_entry.get("label") or dim_key)
    score = dim_entry.get("score")
    description = str(dim_entry.get("description") or "")
    reasons = [str(r) for r in (dim_entry.get("reasons") or []) if str(r).strip()]
    raw_mf = json.loads(mf_path.read_text(encoding="utf-8"))
    if not isinstance(raw_mf, dict):
        raise HTTPException(500, "manifest.json 结构异常")
    v2 = _as_dict(raw_mf.get("employee_config_v2"))
    cog = _as_dict(v2.get("cognition"))
    agent = _as_dict(cog.get("agent"))
    current_prompt = str(agent.get("system_prompt") or "").strip()
    if not current_prompt:
        current_prompt = (
            f"你是「{raw_mf.get('name') or eid}」，{raw_mf.get('description') or ''}".strip()
        )
    prov, mdl = resolve_platform_bench_llm()
    if not prov or not mdl:
        raise HTTPException(503, "基准测试优化需要平台 LLM 配置")
    instruction = (
        f"请提升六维质量评估中「{label}」维度的得分。当前得分 {score} 分。"
        f"{('维度说明：' + description) if description else ''}"
        f"{('当前问题：' + '；'.join(reasons[:4])) if reasons else ''}"
        "请重写员工工作说明（system prompt），针对上述问题补充明确、可执行的规则、步骤、边界与输出要求，保留原有职责与身份设定。"
    )
    messages = [
        {
            "role": "system",
            "content": (
                "你是企业 AI 员工优化助手。根据六维质量评估的问题与建议优化员工的 system prompt。"
                "只输出 JSON 对象，不要 markdown 围栏："
                '{"improved_prompt":"优化后的完整 system prompt","diff_explanation":"一句话说明改了什么"}'
            ),
        },
        {
            "role": "user",
            "content": (
                f"员工：{raw_mf.get('name') or eid}\n"
                f"简介：{str(raw_mf.get('description') or '')[:800]}\n"
                f"当前 system prompt：\n{current_prompt}\n\n{instruction}"
            ),
        },
    ]
    data: dict | None = None
    improved = ""
    for attempt, budget in enumerate((6000, 8000)):
        req_messages = messages
        if attempt:
            req_messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        "上次输出未形成完整 JSON（可能推理过长导致 token 截断）。"
                        "请压缩推理与说明篇幅，直接输出一个完整闭合的 JSON 对象，"
                        "确保 improved_prompt 与 diff_explanation 字段完整。"
                    ),
                },
            ]
        res = await chat_dispatch_via_platform_only(prov, mdl, req_messages, max_tokens=budget)
        if not res.get("ok"):
            raise HTTPException(502, f"AI 优化失败：{res.get('error') or '模型调用失败'}")
        raw = str(res.get("content") or "").strip()
        data = _extract_json_object(raw)
        improved = str(data.get("improved_prompt") or "").strip() if isinstance(data, dict) else ""
        if improved:
            break
        _LOG.warning("bench optimize invalid JSON attempt=%s", attempt)
    if not improved or not isinstance(data, dict):
        raise HTTPException(502, "AI 没有返回合法 JSON（模型输出不完整或被截断，请重试）")
    explanation = str(data.get("diff_explanation") or "").strip()[:200]
    agent["system_prompt"] = improved
    cog["agent"] = agent
    v2["cognition"] = cog
    raw_mf["employee_config_v2"] = v2
    new_version = _bump_patch_version(str(raw_mf.get("version") or ""))
    if raw_mf.get("version"):
        raw_mf["version"] = new_version
    identity = _as_dict(raw_mf.get("identity"))
    if identity.get("version"):
        identity["version"] = new_version
        raw_mf["identity"] = identity
    v2_identity = _as_dict(v2.get("identity"))
    if v2_identity.get("version"):
        v2_identity["version"] = new_version
        v2["identity"] = v2_identity
        raw_mf["employee_config_v2"] = v2
    mf_path.write_text(json.dumps(raw_mf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "employee_id": eid,
        "dimension": dim_key,
        "label": label,
        "improved_prompt": improved,
        "diff_explanation": explanation,
        "version": new_version,
    }


def _normalize_fixed_tasks(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for group in raw[:10]:
        if not isinstance(group, dict):
            continue
        try:
            level = int(group.get("level") or 0)
        except (TypeError, ValueError):
            continue
        if level < 1 or level > 5:
            continue
        tasks: list[dict[str, Any]] = []
        for item in (group.get("tasks") or [])[:6]:
            if not isinstance(item, dict):
                continue
            desc = str(item.get("task_desc") or "").strip()[:2000]
            if desc:
                tasks.append(
                    {"id": str(item.get("id") or f"{level}-{len(tasks)+1}")[:80], "task_desc": desc}
                )
        if tasks:
            out.append({"level": level, "tasks": tasks})
    out.sort(key=lambda g: g["level"])
    return out


async def employee_bench_auto_fix(
    body: EmployeeBenchAutoFixBody,
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    """一键优化中的一轮“模型修复”：只改配置/工作说明，不改分数，分数由后续真实重测产生。"""
    from modstore_server.services.llm import (
        chat_dispatch_via_platform_only,
        resolve_platform_bench_llm,
    )

    eid = (body.employee_id or "").strip()
    if not eid:
        raise HTTPException(400, "employee_id 不能为空")
    pack_dir = ports.library() / eid
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        raise HTTPException(404, f"员工包不存在: {eid}")
    record_path = _bench_record_path(ports, eid)
    if not record_path.is_file():
        raise HTTPException(400, "请先运行一次基准测试，再使用一键优化")
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"基准测试记录读取失败: {exc}") from exc
    report = (record.get("bench") or {}) if isinstance(record, dict) else {}
    six_raw = report.get("six_dimension")
    six: dict[str, Any] = six_raw if isinstance(six_raw, dict) else {}
    dims_raw = six.get("dimensions")
    dims: dict[str, Any] = dims_raw if isinstance(dims_raw, dict) else {}
    if not dims:
        raise HTTPException(400, "最近一次基准测试没有六维报告，请先重跑基准测试")
    prev_scores = {k: (dims[k] or {}).get("score") for k in dims if isinstance(dims.get(k), dict)}
    weak_dims = [
        {
            "key": k,
            "label": (v or {}).get("label") or k,
            "score": (v or {}).get("score"),
            "reasons": ((v or {}).get("reasons") or [])[:4],
        }
        for k, v in dims.items()
        if isinstance(v, dict) and int(v.get("score") or 0) < 60
    ]
    failed_tasks = [
        {
            "level": t.get("level"),
            "task_desc": str(t.get("task_desc") or "")[:120],
            "score": t.get("score"),
            "output_excerpt": str(t.get("output_preview") or "")[:180],
        }
        for t in (report.get("tasks_result") or [])
        if isinstance(t, dict) and (not t.get("ok") or float(t.get("score") or 0) < 60)
    ][:6]

    raw_mf = json.loads(mf_path.read_text(encoding="utf-8"))
    if not isinstance(raw_mf, dict):
        raise HTTPException(500, "manifest.json 结构异常")
    v2 = _as_dict(raw_mf.get("employee_config_v2"))
    cog = _as_dict(v2.get("cognition"))
    agent = _as_dict(cog.get("agent"))
    current_prompt = str(agent.get("system_prompt") or "").strip()
    actions_v2 = _as_dict(v2.get("actions"))
    agent_action = _as_dict(actions_v2.get("agent"))
    ws = _as_dict(agent_action.get("workspace"))
    has_project_root_req = bool(ws.get("requires_project_root"))

    prov, mdl = resolve_platform_bench_llm()
    if not prov or not mdl:
        raise HTTPException(503, "平台 LLM 未配置")
    messages = [
        {
            "role": "system",
            "content": (
                "你是资深 AI 员工教练，负责修复员工在真实评测中暴露的能力短板。"
                "只输出一个 JSON 对象（不要 markdown 围栏）："
                '{"system_prompt":"完整的优化后 system prompt","disable_project_root_requirement":true,'
                '"change_summary":"一句话说明本次改了什么"}'
            ),
        },
        {
            "role": "user",
            "content": (
                f"员工：{raw_mf.get('name') or eid}\n简介：{str(raw_mf.get('description') or '')[:600]}\n"
                f"当前 system prompt：\n{current_prompt}\n\n"
                f"六维通关标准：各维 ≥60 且总分 ≥70。当前未达标维度：{json.dumps(weak_dims, ensure_ascii=False)}\n"
                f"实测失败或低分任务样例（仅供分析问题类型）：{json.dumps(failed_tasks, ensure_ascii=False)}\n"
                f"当前是否强制要求外部 project_root：{has_project_root_req}\n\n"
                "修复要求：\n"
                "1. 针对未达标维度的缺陷补足通用工作方法：输入澄清与复述、分步骤执行计划、可核验的证据引用、交付结构模板、失败重试与降级边界。\n"
                "2. 严禁把测试题原文、测试题答案或评分规则写进 system prompt，严禁要求员工虚构执行结果或自报高分；prompt 要简洁可执行，不要无意义堆砌篇幅。\n"
                "3. 若任务大量因缺少 project_root 失败，或员工并非专门分析某外部代码库，请将 disable_project_root_requirement 设为 true；确需外部项目才能完成的专用员工则设 false。\n"
                "4. 保留员工原有职责身份与合理边界，只输出完整 JSON。"
            ),
        },
    ]
    data: dict | None = None
    for attempt, budget in enumerate((6000, 8000)):
        msgs = messages
        if attempt:
            msgs = [
                *messages,
                {
                    "role": "user",
                    "content": "上次 JSON 未完整闭合，请压缩说明，直接输出完整闭合 JSON。",
                },
            ]
        res = await chat_dispatch_via_platform_only(prov, mdl, msgs, max_tokens=budget)
        if not res.get("ok"):
            raise HTTPException(502, f"AI 优化调用失败：{res.get('error') or '模型调用失败'}")
        data = _extract_json_object(str(res.get("content") or "").strip())
        if isinstance(data, dict) and str(data.get("system_prompt") or "").strip():
            break
        _LOG.warning("bench auto fix invalid JSON attempt=%s", attempt)
        data = None
    if not isinstance(data, dict):
        raise HTTPException(502, "AI 修复未返回合法 JSON，请重试")

    changes: list[str] = []
    new_prompt = str(data.get("system_prompt") or "").strip()
    if new_prompt and new_prompt != current_prompt:
        agent["system_prompt"] = new_prompt
        cog["agent"] = agent
        v2["cognition"] = cog
        changes.append("重写工作说明 system_prompt")
    need_drop_root = bool(data.get("disable_project_root_requirement")) or any(
        "需要项目根目录" in str(t.get("output_excerpt") or "") for t in failed_tasks
    )
    if (
        need_drop_root
        and has_project_root_req
        and isinstance(actions_v2.get("agent"), dict)
        and isinstance(actions_v2["agent"].get("workspace"), dict)
    ):
        actions_v2["agent"]["workspace"]["requires_project_root"] = False
        v2["actions"] = actions_v2
        changes.append("关闭非必要的强制 project_root 要求")
    raw_mf["employee_config_v2"] = v2
    new_version = _bump_patch_version(str(raw_mf.get("version") or "1.0.0"))
    raw_mf["version"] = new_version
    identity = _as_dict(raw_mf.get("identity"))
    if identity.get("version") is not None or identity:
        identity["version"] = new_version
        raw_mf["identity"] = identity
    v2_identity = _as_dict(v2.get("identity"))
    if v2_identity or identity:
        v2_identity["version"] = new_version
        v2["identity"] = v2_identity
        raw_mf["employee_config_v2"] = v2
    mf_path.write_text(json.dumps(raw_mf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "employee_id": eid,
        "version": new_version,
        "change_summary": str(data.get("change_summary") or "").strip()[:200]
        or "；".join(changes)
        or "已更新配置",
        "changes": changes,
        "prev_scores": prev_scores,
    }


async def employee_bench_report(
    employee_id: str = "",
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    eid = (employee_id or "").strip()
    if not eid:
        raise HTTPException(400, "employee_id 不能为空")
    path = _bench_record_path(ports, eid)
    if not path.is_file():
        return {"ok": True, "employee_id": eid, "bench": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"基准测试记录读取失败: {exc}") from exc
    if not isinstance(data, dict):
        return {"ok": True, "employee_id": eid, "bench": None}
    return {"ok": True, "employee_id": eid, **data}


async def employee_publish(
    body: EmployeePublishRequest,
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    """
    将本地库中的员工包重建 zip 并写入商店目录（catalog_store + catalog_items）。
    调用方应先通过 /employee-bench-test 且 passed=true，再调此接口。
    """
    employee_id = (body.employee_id or "").strip()
    if not employee_id:
        raise HTTPException(400, "employee_id 不能为空")
    ports.materialize(employee_id)
    pack_dir = ports.library() / employee_id
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        raise HTTPException(404, f"员工包不存在: {employee_id}")
    try:
        raw_mf = _load_registry_aligned_employee_manifest(pack_dir, employee_id)
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(500, f"manifest.json 读取失败: {exc}") from exc
    return _publish_pack(body, user, ports, raw_mf, pack_dir)


def _publish_pack(
    body: EmployeePublishRequest | EmployeeSyncTestRequest,
    user: User,
    ports: EmployeeCommandPorts,
    raw_mf: dict[str, Any],
    pack_dir: Path,
) -> dict[str, Any]:
    pkg_id = str(raw_mf.get("id") or pack_dir.name).strip() or pack_dir.name
    sf = ports.database()
    with sf() as db:
        commerce = employee_commerce(
            db,
            pkg_id,
            user,
            body.price,
            allow_restricted=not isinstance(body, EmployeePublishRequest),
        )
    (pack_dir / "manifest.json").write_text(
        json.dumps(raw_mf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    try:
        from modstore_server.employee_asset_pipeline import (
            build_employee_pack_zip_for_library,
        )

        zip_bytes = build_employee_pack_zip_for_library(pkg_id, raw_mf, pack_dir=pack_dir)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(500, f"员工包打包失败: {exc}") from exc
    version = str(raw_mf.get("version") or "1.0.0").strip()
    try:
        import hashlib

        from modstore_server.catalog_store import get_package, list_versions, norm_version

        existing = get_package(pkg_id, version)
        if (
            existing is not None
            and str(existing.get("sha256") or "") != hashlib.sha256(zip_bytes).hexdigest()
        ):
            # 同版本已有不同内容的归档时自动提升 patch，避免上架被“版本不可覆盖”阻塞
            used = {norm_version(row.get("version")) for row in list_versions(pkg_id)}
            new_version = version
            while True:
                new_version = _bump_patch_version(new_version)
                if new_version not in used:
                    break
            raw_mf["version"] = new_version
            identity = _as_dict(raw_mf.get("identity"))
            if identity:
                identity["version"] = new_version
                raw_mf["identity"] = identity
            v2 = _as_dict(raw_mf.get("employee_config_v2"))
            v2_identity = _as_dict(v2.get("identity"))
            if v2_identity:
                v2_identity["version"] = new_version
                v2["identity"] = v2_identity
                raw_mf["employee_config_v2"] = v2
            (pack_dir / "manifest.json").write_text(
                json.dumps(raw_mf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            zip_bytes = build_employee_pack_zip_for_library(pkg_id, raw_mf, pack_dir=pack_dir)
            version = new_version
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(500, f"员工包版本对齐失败: {exc}") from exc
    submit = isinstance(body, EmployeePublishRequest)
    rec = {
        "id": pkg_id,
        "name": str(raw_mf.get("name") or pkg_id),
        "version": version,
        "description": str(raw_mf.get("description") or ""),
        "artifact": "employee_pack",
        "industry": body.industry or str(raw_mf.get("industry") or "通用"),
        "release_channel": getattr(body, "release_channel", None)
        or ("stable" if submit else "draft"),
        "commerce": commerce,
        "license": {"type": "personal", "verify_url": None},
    }
    with sf() as db:
        saved = store_employee_archive(db, user, rec, zip_bytes, submit=submit)
    return {
        "ok": True,
        "pkg_id": pkg_id,
        "version": saved.get("version") or version,
        "price": commerce["price"],
        "stored_filename": saved.get("stored_filename") or "",
        "name": saved.get("name") or rec["name"],
    }


async def employee_sync_test(
    body: EmployeeSyncTestRequest,
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    """
    一键同步流程：
    1. 先把当前 manifest/代码刷新为未上架草稿归档（catalog_items / packages.json）
    2. 执行基准测试与六维评估（执行器优先读目录归档，必须先刷新再测，不能测旧包）
    3. 配置了宿主地址时调用宿主 /api/mod-store/install 安装此员工包（草稿不上架）
    """
    from modstore_server.employee_bench import generate_bench_tasks, run_and_score_bench

    employee_id = (body.employee_id or "").strip()
    if not employee_id:
        raise HTTPException(400, "employee_id 不能为空")
    ports.materialize(employee_id)
    pack_dir = ports.library() / employee_id
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        raise HTTPException(404, f"员工包不存在: {employee_id}")
    try:
        raw_mf = _load_registry_aligned_employee_manifest(pack_dir, employee_id)
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(500, f"manifest.json 读取失败: {exc}") from exc
    brief = str(raw_mf.get("description") or "").strip()[:800]
    rows = raw_mf.get("workflow_employees") or []
    panel_summary = ""
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        panel_summary = str(rows[0].get("panel_summary") or "").strip()[:400]
    # 先刷新草稿归档再跑基准，避免执行器读取 catalog 旧版本包导致优化未生效（草稿不上架）
    saved = _publish_pack(body, user, ports, raw_mf, pack_dir)
    from modstore_server.services.llm import resolve_platform_bench_llm

    prov, mdl = resolve_platform_bench_llm()
    if not prov or not mdl:
        raise HTTPException(
            503,
            "同步测试需要平台 LLM 密钥（服务端环境变量），当前未配置。请联系运维设置 MODSTORE_EMPLOYEE_BENCH_PROVIDER + MODSTORE_EMPLOYEE_BENCH_MODEL 及对应供应商的 API Key 环境变量。",
        )
    sf = ports.database()
    with sf() as db:
        fixed_groups = _normalize_fixed_tasks(body.fixed_tasks)
        if fixed_groups:
            task_list = fixed_groups
        else:
            try:
                task_list = await generate_bench_tasks(
                    brief or employee_id,
                    panel_summary,
                    db=db,
                    user_id=cast(int, user.id),
                    provider=prov,
                    model=mdl,
                    use_platform_dispatch=True,
                    strict=True,
                )
            except RuntimeError as exc:
                raise HTTPException(502, f"基准任务生成失败（LLM 调用）：{exc}") from exc
        report = await run_and_score_bench(
            employee_id,
            task_list,
            db=db,
            user=user,
            bench_llm_override=(prov, mdl),
            per_dimension_ids=body.per_dimension_ids,
        )
    _save_bench_record(ports, employee_id, report)
    bench_passed = bool(report.get("passed"))
    pkg_id, version = saved["pkg_id"], saved["version"]
    fhd_base = _resolve_fhd_base_url(body.fhd_base_url)
    fhd_result = await _install_pack_to_host(fhd_base, pkg_id, version)
    score = float(report.get("overall_score") or 0)
    warning = (
        ""
        if bench_passed
        else f"基准测试未通过（得分 {score:.1f}，参考线 ≥ 60），已按自用草稿保存并继续推送宿主（未上架市场）"
    )
    return {
        "ok": True,
        "stage": "synced",
        "pkg_id": pkg_id,
        "version": version,
        "bench_passed": bench_passed,
        "warning": warning,
        "bench": report,
        "catalog": {"ok": True, "stored_filename": saved.get("stored_filename") or ""},
        "fhd_install": fhd_result,
    }


async def employee_push_host(
    body: EmployeeSyncTestRequest,
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    """不上架、不跑基准：把当前员工保存为未上架草稿并推送到桌面宿主安装。"""
    employee_id = (body.employee_id or "").strip()
    if not employee_id:
        raise HTTPException(400, "employee_id 不能为空")
    ports.materialize(employee_id)
    pack_dir = ports.library() / employee_id
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        raise HTTPException(404, f"员工包不存在: {employee_id}")
    try:
        raw_mf = _load_registry_aligned_employee_manifest(pack_dir, employee_id)
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(500, f"manifest.json 读取失败: {exc}") from exc
    saved = _publish_pack(body, user, ports, raw_mf, pack_dir)
    pkg_id, version = saved["pkg_id"], saved["version"]
    fhd_base = _resolve_fhd_base_url(body.fhd_base_url)
    if not fhd_base:
        raise HTTPException(
            400, "请填写桌面宿主地址（如 http://电脑IP:端口），或在服务端配置 FHD_BASE_URL"
        )
    fhd_result = await _install_pack_to_host(fhd_base, pkg_id, version)
    return {
        "ok": True,
        "pkg_id": pkg_id,
        "version": version,
        "listed": False,
        "host_install": fhd_result,
    }


async def _install_pack_to_host(fhd_base: str, pkg_id: str, version: str) -> Dict[str, Any]:
    import httpx

    if not fhd_base:
        return {"skipped": True, "reason": "未提供 fhd_base_url 且未配置 FHD_BASE_URL"}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{fhd_base}/api/mod-store/install",
                json={"pkg_id": pkg_id, "version": version, "activate": True},
            )
        if r.status_code < 400:
            try:
                data = r.json()
            except ValueError:
                data = r.text[:200]
            return {"ok": True, "status": r.status_code, "data": data}
        return {"ok": False, "status": r.status_code, "error": r.text[:400]}
    except RECOVERABLE_ERRORS as exc:
        return {"ok": False, "error": str(exc)[:400]}


def _resolve_fhd_base_url(explicit: str | None) -> str:
    """优先用请求里的宿主地址，缺省回退到环境变量 FHD_BASE_URL。"""
    return (explicit or "").strip().rstrip("/") or os.environ.get(
        "FHD_BASE_URL", ""
    ).strip().rstrip("/")


def _as_dict(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _parse_knowledge_memories(raw: object) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return entries
    for item in raw:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        title = str(item.get("title") or "基础记忆").strip()[:120] or "基础记忆"
        category = str(item.get("category") or "事实").strip()[:32] or "事实"
        entries.append({"title": title, "category": category, "content": content})
    return entries


async def employee_bind_knowledge(
    employee_id: str,
    memories_raw: str,
    files: list[UploadFile],
    user: User = Depends(_get_current_user),
    *,
    ports: EmployeeCommandPorts,
):
    """把基础记忆与资料写入员工专属知识库，并把该知识库绑定进 manifest.cognition.knowledge。"""
    from modstore_server.knowledge_v2_documents import upload_document
    from modstore_server.models import KnowledgeCollection, get_session_factory

    eid = (employee_id or "").strip()
    if not eid:
        raise HTTPException(400, "employee_id 不能为空")
    manifest_path = ports.library() / eid / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(404, f"员工包不存在: {eid}")
    try:
        parsed = json.loads(memories_raw or "[]")
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "memories 必须是 JSON 数组") from exc
    memories = _parse_knowledge_memories(parsed)
    uploads = [f for f in (files or []) if getattr(f, "filename", "")]
    if not memories and not uploads:
        raise HTTPException(400, "没有可写入的基础记忆或资料文件")

    sf = get_session_factory()
    coll_name = f"员工知识库·{eid}"[:128]
    with sf() as db:
        coll = (
            db.query(KnowledgeCollection)
            .filter(
                KnowledgeCollection.owner_kind == "user",
                KnowledgeCollection.owner_id == str(int(user.id)),
                KnowledgeCollection.name == coll_name,
            )
            .first()
        )
        if coll is None:
            coll = KnowledgeCollection(
                owner_kind="user",
                owner_id=str(int(user.id)),
                name=coll_name,
                description=f"员工 {eid} 的基础记忆与资料知识库",
                visibility="private",
            )
            db.add(coll)
            db.commit()
            db.refresh(coll)
        coll_id = int(coll.id)

    def _ensure_collection(session: Any, cid: int) -> Any:
        row = session.query(KnowledgeCollection).filter(KnowledgeCollection.id == int(cid)).first()
        if row is None:
            raise HTTPException(404, "集合不存在")
        return row

    def _can_admin(coll: Any, principal: User) -> bool:
        return bool(getattr(principal, "is_admin", False)) or (
            str(getattr(coll, "owner_kind", "")) == "user"
            and str(getattr(coll, "owner_id", "")) == str(int(principal.id))
        )

    def _service_unavailable(err: Exception) -> HTTPException:
        return HTTPException(503, f"知识库向量服务不可用：{err}")

    written = {"memories": len(memories), "files": 0}
    failed: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    for idx, mem in enumerate(memories, start=1):
        body = f"# {mem['title']}\n分类：{mem['category']}\n\n{mem['content']}\n".encode("utf-8")
        stem = (
            re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "-", mem["title"]).strip("-")[:32]
            or f"memory-{idx}"
        )
        upload = UploadFile(io.BytesIO(body), filename=f"memory-{idx}-{stem}.txt", size=len(body))
        try:
            await upload_document(
                coll_id=coll_id,
                file=upload,
                embedding_provider=None,
                chunk_strategy=None,
                user=user,
                ensure_collection=_ensure_collection,
                can_admin=_can_admin,
                service_unavailable=_service_unavailable,
            )
        except HTTPException as exc:
            warnings.append({"name": mem["title"], "error": str(exc.detail)[:200]})
        except RECOVERABLE_ERRORS as exc:
            warnings.append({"name": mem["title"], "error": str(exc)[:200]})
    for up in uploads:
        name = up.filename or "upload"
        try:
            await upload_document(
                coll_id=coll_id,
                file=up,
                embedding_provider=None,
                chunk_strategy=None,
                user=user,
                ensure_collection=_ensure_collection,
                can_admin=_can_admin,
                service_unavailable=_service_unavailable,
            )
            written["files"] += 1
        except HTTPException as exc:
            failed.append({"name": name, "error": str(exc.detail)[:200]})
        except RECOVERABLE_ERRORS as exc:
            failed.append({"name": name, "error": str(exc)[:200]})

    raw_mf = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw_mf, dict):
        raise HTTPException(500, "manifest.json 结构异常")
    v2 = _as_dict(raw_mf.get("employee_config_v2"))
    cog = _as_dict(v2.get("cognition"))
    kb = _as_dict(cog.get("knowledge"))
    cids: list[int] = []
    for item in kb.get("collection_ids") or []:
        try:
            cid = int(item)
        except (TypeError, ValueError):
            continue
        if cid > 0 and cid not in cids:
            cids.append(cid)
    if coll_id not in cids:
        cids.append(coll_id)
    kb.update({"enabled": True, "top_k": int(kb.get("top_k") or 6), "collection_ids": cids})
    cog["knowledge"] = kb
    v2["cognition"] = cog
    meta = _as_dict(v2.get("metadata"))
    meta["base_memory_count"] = len(memories)
    meta["knowledge_collection_id"] = coll_id
    v2["metadata"] = meta
    memory_cfg = _as_dict(v2.get("memory"))
    memory_cfg["base_memories"] = memories
    v2["memory"] = memory_cfg
    raw_mf["employee_config_v2"] = v2
    manifest_path.write_text(
        json.dumps(raw_mf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "ok": not failed,
        "employee_id": eid,
        "collection_id": coll_id,
        "collection_name": coll_name,
        "written": written,
        "failed": failed,
        "warnings": warnings,
        "manifest_bound": True,
    }
