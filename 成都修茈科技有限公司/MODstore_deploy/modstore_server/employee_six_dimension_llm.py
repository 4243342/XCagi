# mypy: disable-error-code="attr-defined, no-any-return, union-attr, valid-type"
"""六维质检：调用 hex-quality-assessor（或平台 LLM 回退）做深度评分。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from modstore_server.employee_six_dimension import (
    SIX_DIMENSION_KEYS,
    build_six_dimension_report_from_llm_dimensions,
)
from modstore_server.employee_six_dimension_report import DIMENSION_LABELS_ZH
from modstore_server.operational_errors import BOUNDARY_ERRORS

logger = logging.getLogger(__name__)

HEX_QUALITY_ASSESSOR_ID = "hex-quality-assessor"

_LLM_SYSTEM = """你是 MODstore 六维质检员工。根据被测员工包材料与实测证据，输出六维 JSON 评分（0–100）。

六维键名（必须全部出现）：
requirement_clarity, pack_compliance, code_robustness, executability, workflow_connectivity, domain_delivery

评分锚点：60 分表示该维度达到基本可用线；40–59 表示存在明显缺陷不可用；80 分以上必须有充分证据支撑。
评分纪律（必须遵守）：
1. 依据 manifest_excerpt 中的 system_prompt（员工工作说明）与 bench_summary 中真实任务输出（output_preview）评价；工作说明变长、排版变花哨本身不加分。
2. executability（可执行性）必须参考实测执行成功率 tasks_ok/tasks_total：成功率低于 50% 时该维不得超过 50 分，全部失败时不得超过 40 分；实测输出敷衍、答非所问或编造结果时给 60 分以下。
3. pack_compliance、code_robustness 依据 validate_errors 与 mod_checks_summary 的真实校验结果评价，存在校验失败时给 60 分以下；代码本身未改动时不得因措辞变化大幅上调 code_robustness。
4. workflow_connectivity 若说明是 pack_only（未设计独立画布流程）按任务执行链路的顺畅度与步骤衔接评价；不要凭空声称存在未绑定的工作流。
5. reasons 每条一句话指出具体证据或具体缺陷，禁止空话套话。

仅输出一个 JSON 对象：
{"dimensions":{"requirement_clarity":{"score":0,"reasons":["…"]},…},"summary":"…","recommend_release":false}
不要 markdown 围栏。"""


def six_dim_llm_enabled(*, explicit: bool = False) -> bool:
    if explicit:
        return True
    flag = (os.environ.get("MODSTORE_SIX_DIM_LLM") or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    try:
        from modstore_server.services.llm import resolve_platform_bench_llm

        prov, mdl = resolve_platform_bench_llm()
        return bool(prov and mdl)
    except BOUNDARY_ERRORS:  # noqa: BLE001
        return False


def _strip_fence(text: str) -> str:
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    return raw


def parse_llm_six_dimension_json(text: str) -> Optional[Dict[str, Any]]:
    raw = _strip_fence(text)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j <= i:
            return None
        try:
            data = json.loads(raw[i : j + 1])
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    dims = data.get("dimensions")
    if not isinstance(dims, dict):
        return None
    parsed: Dict[str, Dict[str, Any]] = {}
    for key in SIX_DIMENSION_KEYS:
        entry = dims.get(key)
        if not isinstance(entry, dict):
            return None
        try:
            score = int(entry.get("score", 0))
        except (TypeError, ValueError):
            return None
        reasons = entry.get("reasons")
        if not isinstance(reasons, list):
            reasons = []
        parsed[key] = {
            "score": max(0, min(100, score)),
            "reasons": [str(r)[:200] for r in reasons[:4] if str(r).strip()],
        }
    return {
        "dimensions": parsed,
        "summary": str(data.get("summary") or "").strip()[:500],
        "recommend_release": bool(data.get("recommend_release")),
    }


def _manifest_excerpt(pack_dir: Path, limit: int = 3500) -> Dict[str, Any]:
    mf_path = pack_dir / "manifest.json"
    if not mf_path.is_file():
        return {"error": "manifest.json missing"}
    try:
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"error": str(exc)[:200]}
    if not isinstance(mf, dict):
        return {"error": "invalid manifest"}
    ident = mf.get("identity") if isinstance(mf.get("identity"), dict) else {}
    v2 = mf.get("employee_config_v2") if isinstance(mf.get("employee_config_v2"), dict) else {}
    v2_actions = v2.get("actions") if isinstance(v2.get("actions"), dict) else {}
    actions = mf.get("actions") if isinstance(mf.get("actions"), dict) else {}
    handlers = v2_actions.get("handlers") or actions.get("handlers")
    cog = v2.get("cognition") if isinstance(v2.get("cognition"), dict) else {}
    agent = cog.get("agent") if isinstance(cog.get("agent"), dict) else {}
    wf_names = [
        str(w.get("name") or w.get("title") or w.get("workflow_id") or "")[:80]
        for w in (mf.get("workflow_employees") or [])[:5]
        if isinstance(w, dict)
    ]
    backend_py: List[str] = []
    backend_dir = pack_dir / "backend"
    if backend_dir.is_dir():
        for py in sorted(backend_dir.rglob("*.py"))[:12]:
            if "__pycache__" not in py.parts:
                backend_py.append(py.relative_to(pack_dir).as_posix())
    return {
        "id": str(mf.get("id") or ident.get("id") or "").strip(),
        "name": str(mf.get("name") or ident.get("name") or "").strip()[:200],
        "description": str(mf.get("description") or ident.get("description") or "").strip()[:800],
        "artifact": str(mf.get("artifact") or "").strip(),
        "handlers": handlers if isinstance(handlers, list) else [],
        "system_prompt": str(agent.get("system_prompt") or "")[:4500],
        "workflow_names": wf_names,
        "backend_py_files": backend_py,
        "capabilities_count": (
            len(mf.get("capabilities") or []) if isinstance(mf.get("capabilities"), list) else 0
        ),
        "skills_count": len(mf.get("skills") or []) if isinstance(mf.get("skills"), list) else 0,
    }


def _mod_checks_summary(mod_sandbox: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(mod_sandbox, dict):
        return []
    out: List[Dict[str, Any]] = []
    for c in mod_sandbox.get("checks") or []:
        if isinstance(c, dict):
            out.append(
                {
                    "id": str(c.get("id") or "")[:80],
                    "ok": bool(c.get("ok")),
                    "message": str(c.get("message") or c.get("detail") or "")[:160],
                }
            )
    return out[:20]


def build_assessment_payload(
    *,
    target_employee_id: str,
    pack_dir: Path,
    pipeline_label: str,
    baseline_report: Dict[str, Any],
    routing_brief: str = "",
    validate_errors: Optional[List[str]] = None,
    mod_sandbox: Optional[Dict[str, Any]] = None,
    bench_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    baseline_dims = {}
    for k in SIX_DIMENSION_KEYS:
        ent = (baseline_report.get("dimensions") or {}).get(k)
        if isinstance(ent, dict):
            baseline_dims[k] = {
                "score": ent.get("score"),
                "grade": ent.get("grade"),
                "reasons": (ent.get("reasons") or [])[:3],
            }
    return {
        "action": "six_dim_assessment",
        "target_employee_id": target_employee_id,
        "pipeline_label": pipeline_label,
        "routing_brief": (routing_brief or "")[:1200],
        "manifest_excerpt": _manifest_excerpt(pack_dir),
        "validate_errors": [str(x)[:200] for x in (validate_errors or [])[:12]],
        "mod_checks_summary": _mod_checks_summary(mod_sandbox),
        "baseline_report": {
            "overall_score": baseline_report.get("overall_score"),
            "overall_grade": baseline_report.get("overall_grade"),
            "dimensions": baseline_dims,
        },
        "bench_summary": bench_summary or {},
        "dimension_labels_zh": DIMENSION_LABELS_ZH,
    }


async def _call_platform_llm_direct(
    payload: Dict[str, Any], provider: str, model: str
) -> Tuple[Optional[str], Optional[str]]:
    from modstore_server.services.llm import chat_dispatch_via_platform_only

    user_msg = json.dumps(payload, ensure_ascii=False)
    result = await chat_dispatch_via_platform_only(
        provider,
        model,
        [
            {"role": "system", "content": _LLM_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
        max_tokens=6000,
    )
    if not result.get("ok"):
        return None, str(result.get("error") or "platform LLM failed")
    return str(result.get("content") or ""), None


async def _call_hex_quality_assessor_employee(
    payload: Dict[str, Any],
    *,
    user_id: int = 0,
    bench_llm_override: Optional[Tuple[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    from modstore_server.employee_executor import execute_employee_task
    from modstore_server.mod_scaffold_runner import materialize_employee_pack_if_missing

    materialize_employee_pack_if_missing(HEX_QUALITY_ASSESSOR_ID)
    task = json.dumps(payload, ensure_ascii=False)
    try:
        result = await asyncio.to_thread(
            execute_employee_task,
            HEX_QUALITY_ASSESSOR_ID,
            task,
            {"assessment": payload},
            user_id,
            bench_llm_override=bench_llm_override,
        )
    except BOUNDARY_ERRORS as exc:  # noqa: BLE001
        return None, str(exc)[:300]

    if not isinstance(result, dict):
        return None, "assessor returned non-dict"
    if result.get("status") == "blocked_by_risk_gate":
        return None, str(result.get("reason") or "blocked by risk gate")[:200]

    inner = result.get("result") if isinstance(result.get("result"), dict) else result
    text = str(result.get("reasoning_excerpt") or "")
    outputs = inner.get("outputs") if isinstance(inner, dict) else None
    if isinstance(outputs, list):
        for out in outputs:
            if isinstance(out, dict) and out.get("output"):
                text = str(out["output"])
                break
    if not text.strip() and isinstance(inner, dict):
        text = str(inner.get("reasoning") or inner.get("output") or "")
    if not text.strip():
        return None, "assessor empty output"
    return text, None


async def enrich_six_dimension_report_with_llm(
    baseline_report: Dict[str, Any],
    *,
    pack_dir: Path,
    target_employee_id: str,
    pipeline_label: str,
    routing_brief: str = "",
    validate_errors: Optional[List[str]] = None,
    mod_sandbox: Optional[Dict[str, Any]] = None,
    bench_summary: Optional[Dict[str, Any]] = None,
    user_id: int = 0,
    bench_llm_override: Optional[Tuple[str, str]] = None,
    require_llm: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """在规则基线上调用 LLM 六维评估；失败时回退基线。"""
    meta: Dict[str, Any] = {
        "scoring_source": "deterministic",
        "llm_attempted": False,
        "assessor_id": HEX_QUALITY_ASSESSOR_ID,
    }

    if not six_dim_llm_enabled(explicit=require_llm):
        return dict(baseline_report), meta

    from modstore_server.services.llm import resolve_platform_bench_llm

    prov, mdl = bench_llm_override or resolve_platform_bench_llm()
    if not prov or not mdl:
        meta["llm_error"] = "platform LLM not configured"
        if require_llm:
            raise RuntimeError(meta["llm_error"])
        return dict(baseline_report), meta

    meta["llm_attempted"] = True
    meta["provider"] = prov
    meta["model"] = mdl

    payload = build_assessment_payload(
        target_employee_id=target_employee_id,
        pack_dir=pack_dir,
        pipeline_label=pipeline_label,
        baseline_report=baseline_report,
        routing_brief=routing_brief,
        validate_errors=validate_errors,
        mod_sandbox=mod_sandbox,
        bench_summary=bench_summary,
    )

    raw_text, err = await _call_hex_quality_assessor_employee(
        payload,
        user_id=user_id,
        bench_llm_override=(prov, mdl),
    )
    if err or not raw_text:
        raw_text, direct_err = await _call_platform_llm_direct(payload, prov, mdl)
        if direct_err or not raw_text:
            meta["llm_error"] = err or direct_err or "empty LLM response"
            if require_llm:
                raise RuntimeError(meta["llm_error"])
            return dict(baseline_report), meta
        meta["assessor_fallback"] = "platform_direct"

    parsed = parse_llm_six_dimension_json(raw_text)
    if not parsed:
        meta["llm_error"] = "failed to parse six-dimension JSON"
        if require_llm:
            raise RuntimeError(meta["llm_error"])
        return dict(baseline_report), meta

    report = build_six_dimension_report_from_llm_dimensions(
        parsed["dimensions"],
        pipeline_label=pipeline_label,
        baseline_report=baseline_report,
    )
    report = _apply_evidence_ceilings(
        report,
        bench_summary=bench_summary,
        validate_errors=validate_errors,
        mod_sandbox=mod_sandbox,
    )
    report["llm_summary"] = parsed.get("summary") or ""
    report["recommend_release"] = parsed.get("recommend_release")
    report["scoring_source"] = "llm"
    meta["scoring_source"] = "llm"
    meta["recommend_release"] = parsed.get("recommend_release")
    return report, meta


def _apply_evidence_ceilings(
    report: Dict[str, Any],
    *,
    bench_summary: Optional[Dict[str, Any]],
    validate_errors: Optional[List[str]],
    mod_sandbox: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """用确定性证据给关键维封顶，防止评委话术把不达标员工“抬分通过”。"""
    from modstore_server.employee_six_dimension_report import (
        finalize_dimension_report,
    )

    dims_raw = report.get("dimensions")
    dims: Dict[str, Dict[str, Any]] = dims_raw if isinstance(dims_raw, dict) else {}
    caps: List[Tuple[str, int, str]] = []
    if validate_errors:
        caps.append(("pack_compliance", 59, "存在包体 validate 硬错误"))
    py_check = next(
        (
            c
            for c in (mod_sandbox or {}).get("checks", [])
            if isinstance(c, dict) and str(c.get("id")) == "python_compile"
        ),
        None,
    )
    if py_check is not None and not py_check.get("ok"):
        caps.append(("code_robustness", 59, "Python 编译校验未通过"))
    total = int((bench_summary or {}).get("tasks_total") or 0)
    ok_count = int((bench_summary or {}).get("tasks_ok") or 0)
    if total > 0:
        if ok_count == 0:
            caps.append(("executability", 40, "实测任务全部失败"))
        elif ok_count / total < 0.5:
            caps.append(("executability", 50, f"实测任务成功率仅 {ok_count}/{total}"))
    cap_map: Dict[str, int] = {}
    for key, cap, why in caps:
        cap_map[key] = min(cap_map.get(key, 100), cap)
        if key in dims and int(dims[key].get("score", 0)) > cap:
            reasons = list(dims[key].get("reasons") or [])
            reasons.insert(0, f"证据护栏：{why}，该维封顶 {cap} 分")
            dims[key]["reasons"] = reasons[:6]
            dims[key]["score"] = cap
    if not cap_map:
        return report
    finalized = finalize_dimension_report(
        dims,
        str(report.get("pipeline_label") or ""),
        scoring_source="llm",
    )
    finalized["llm_summary"] = report.get("llm_summary") or ""
    return finalized
