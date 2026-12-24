"""Employee drafts for workbench delivery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Dict, cast

from fastapi import Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from modstore_server.api.deps import _get_current_user
from modstore_server.models import User
from modstore_server.workbench.schemas import (
    EmployeeAiDraftBody,
    EmployeeAiRefinePromptBody,
)

_LOG = logging.getLogger("modstore_server.workbench_api")


def _sse_heartbeat_interval_seconds() -> float:
    raw = os.environ.get("MODSTORE_EMPLOYEE_SSE_HEARTBEAT_SECONDS", "15")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 15.0
    return max(0.05, min(60.0, value))


@dataclass(frozen=True)
class DraftPorts:
    database: Callable[[], Callable[[], Session]]
    resolve_model: Callable[..., Awaitable[tuple[str | None, str | None, str | None]]]
    generate_workflow: Callable[..., Awaitable[dict[str, Any]]]


_MEM_JOBS: Dict[str, Dict[str, Any]] = {}
_MEM_HISTORY: Dict[str, Dict[str, Any]] = {}
_JOB_TASKS: Dict[str, asyncio.Task[Any]] = {}
_JOB_TTL_SECONDS = 7 * 86400
_JOB_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS employee_draft_jobs (
    job_id VARCHAR(96) PRIMARY KEY,
    user_id INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL,
    events TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
)
"""
_HISTORY_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS employee_draft_history (
    history_id VARCHAR(96) PRIMARY KEY,
    user_id INTEGER NOT NULL,
    brief TEXT NOT NULL,
    suggested_id VARCHAR(128) NOT NULL,
    name VARCHAR(255) NOT NULL,
    role VARCHAR(255) NOT NULL,
    manifest TEXT NOT NULL,
    events TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
)
"""


def _has_sql(db: Any) -> bool:
    return callable(getattr(db, "execute", None))


def _ensure_jobs_table(db: Any) -> None:
    db.execute(text(_JOB_TABLE_SQL))
    db.commit()


def _ensure_history_table(db: Any) -> None:
    db.execute(text(_HISTORY_TABLE_SQL))
    db.commit()


def _history_compact_events(events: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    out: list[Dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = ev.get("event")
        if kind == "stage_done":
            out.append(
                {
                    "event": "stage_done",
                    "stage": ev.get("stage"),
                    "data": ev.get("data"),
                    "warnings": ev.get("warnings") if isinstance(ev.get("warnings"), list) else [],
                }
            )
        elif kind == "pipeline_done":
            out.append(
                {
                    "event": "pipeline_done",
                    "stage": ev.get("stage") or "pipeline",
                    "manifest": ev.get("manifest") or {},
                }
            )
    return out


def _history_meta(
    manifest: Dict[str, Any], events: list[Dict[str, Any]], brief: str
) -> tuple[str, str]:
    identity_raw = manifest.get("identity")
    identity: dict[str, Any] = identity_raw if isinstance(identity_raw, dict) else {}
    name = str(manifest.get("name") or identity.get("name") or "").strip()
    role = str(identity.get("role") or manifest.get("role") or "").strip()
    if not name or not role:
        for ev in events:
            if (
                isinstance(ev, dict)
                and ev.get("event") == "stage_done"
                and ev.get("stage") == "parse_intent"
                and isinstance(ev.get("data"), dict)
            ):
                data = ev["data"]
                name = name or str(data.get("name") or "").strip()
                role = role or str(data.get("role") or "").strip()
                break
    if not name:
        name = role or (brief[:24].strip() if brief else "AI 员工")
    return (name[:255], role[:255])


def _history_upsert(sf: Callable[[], Session], rec: Dict[str, Any]) -> None:
    with sf() as db:
        if not _has_sql(db):
            _MEM_HISTORY[rec["history_id"]] = {
                **rec,
                "manifest": dict(rec["manifest"]),
                "events": list(rec["events"]),
            }
            return
        _ensure_history_table(db)
        db.execute(
            text("DELETE FROM employee_draft_history WHERE history_id = :hid"),
            {"hid": rec["history_id"]},
        )
        db.execute(
            text(
                "INSERT INTO employee_draft_history "
                "(history_id, user_id, brief, suggested_id, name, role, manifest, events, created_at) "
                "VALUES (:hid, :uid, :brief, :sid, :name, :role, :manifest, :events, :created_at)"
            ),
            {
                "hid": rec["history_id"],
                "uid": rec["user_id"],
                "brief": rec["brief"],
                "sid": rec["suggested_id"],
                "name": rec["name"],
                "role": rec["role"],
                "manifest": json.dumps(rec["manifest"], ensure_ascii=False),
                "events": json.dumps(rec["events"], ensure_ascii=False),
                "created_at": rec["created_at"],
            },
        )
        db.commit()


def _history_exists(sf: Callable[[], Session], history_id: str) -> bool:
    if history_id in _MEM_HISTORY:
        return True
    with sf() as db:
        if not _has_sql(db):
            return False
        _ensure_history_table(db)
        row = db.execute(
            text("SELECT 1 FROM employee_draft_history WHERE history_id = :hid"),
            {"hid": history_id},
        ).first()
        return row is not None


def _history_record_job(
    sf: Callable[[], Session],
    job_id: str,
    user_id: int,
    *,
    brief: str,
    suggested_id: str = "",
    fallback_event: Dict[str, Any] | None = None,
) -> None:
    job = _job_load(sf, job_id)
    events = list(job["events"]) if job else []
    if not events and fallback_event:
        events = [fallback_event]
    done_ev = next(
        (e for e in events if isinstance(e, dict) and e.get("event") == "pipeline_done"),
        None,
    )
    manifest = done_ev.get("manifest") if done_ev else (fallback_event or {}).get("manifest")
    if not isinstance(manifest, dict):
        manifest = {}
    clean_brief = str(brief or "").strip()
    if not clean_brief:
        clean_brief = str(
            manifest.get("description")
            or (manifest.get("identity") or {}).get("description")
            or (manifest.get("identity") or {}).get("scenario")
            or ""
        ).strip()
    name, role = _history_meta(manifest, events, clean_brief)
    rec = {
        "history_id": job_id,
        "user_id": int(user_id),
        "brief": clean_brief[:4000],
        "suggested_id": str(suggested_id or manifest.get("id") or "").strip()[:128],
        "name": name,
        "role": role,
        "manifest": manifest,
        "events": _history_compact_events(events),
        "created_at": float(job["created_at"]) if job else time.time(),
    }
    _history_upsert(sf, rec)


def _history_backfill(sf: Callable[[], Session], user_id: int) -> None:
    """把升级前 7 天内已完成的生成任务补录进历史记录。"""
    with sf() as db:
        if not _has_sql(db):
            return
        _ensure_jobs_table(db)
        _ensure_history_table(db)
        rows = (
            db.execute(
                text(
                    "SELECT job_id, events, created_at FROM employee_draft_jobs "
                    "WHERE user_id = :uid AND status = 'done' ORDER BY created_at DESC LIMIT 50"
                ),
                {"uid": user_id},
            )
            .mappings()
            .all()
        )
    for row in rows:
        job_id = str(row["job_id"])
        if _history_exists(sf, job_id):
            continue
        try:
            events = json.loads(row["events"] or "[]")
        except Exception:
            continue
        done_ev = next(
            (e for e in events if isinstance(e, dict) and e.get("event") == "pipeline_done"),
            None,
        )
        if not done_ev:
            continue
        manifest_raw = done_ev.get("manifest")
        manifest: dict[str, Any] = manifest_raw if isinstance(manifest_raw, dict) else {}
        identity = manifest.get("identity")
        scenario = identity.get("scenario") if isinstance(identity, dict) else ""
        brief = str(manifest.get("description") or scenario or "").strip()
        _history_record_job(
            sf,
            job_id,
            user_id,
            brief=brief,
            suggested_id=str(manifest.get("id") or ""),
            fallback_event=done_ev,
        )


def _history_public(rec: Dict[str, Any], *, detail: bool = False) -> Dict[str, Any]:
    manifest = rec.get("manifest") or {}
    out: Dict[str, Any] = {
        "id": rec["history_id"],
        "brief": rec.get("brief") or "",
        "suggested_id": rec.get("suggested_id") or "",
        "name": rec.get("name") or "",
        "role": rec.get("role") or "",
        "version": str(manifest.get("version") or "") if isinstance(manifest, dict) else "",
        "created_at": rec.get("created_at") or 0,
    }
    if detail:
        out["manifest"] = rec.get("manifest") or {}
        out["events"] = rec.get("events") or []
    return out


def _history_list(sf: Callable[[], Session], user_id: int, limit: int) -> list[Dict[str, Any]]:
    with sf() as db:
        if not _has_sql(db):
            rows = [rec for rec in _MEM_HISTORY.values() if int(rec.get("user_id") or 0) == user_id]
            rows.sort(key=lambda r: float(r.get("created_at") or 0), reverse=True)
            return [_history_public(r) for r in rows[:limit]]
        _ensure_history_table(db)
        db_rows = (
            db.execute(
                text(
                    "SELECT history_id, user_id, brief, suggested_id, name, role, manifest, events, created_at "
                    "FROM employee_draft_history WHERE user_id = :uid ORDER BY created_at DESC LIMIT :limit"
                ),
                {"uid": user_id, "limit": limit},
            )
            .mappings()
            .all()
        )
        out: list[Dict[str, Any]] = []
        for row in db_rows:
            try:
                manifest = json.loads(row["manifest"] or "{}")
            except Exception:
                manifest = {}
            try:
                events = json.loads(row["events"] or "[]")
            except Exception:
                events = []
            out.append(
                _history_public(
                    {
                        "history_id": row["history_id"],
                        "user_id": row["user_id"],
                        "brief": row["brief"],
                        "suggested_id": row["suggested_id"],
                        "name": row["name"],
                        "role": row["role"],
                        "manifest": manifest,
                        "events": events,
                        "created_at": row["created_at"],
                    }
                )
            )
        return out


def _history_load(
    sf: Callable[[], Session], history_id: str, user_id: int
) -> Dict[str, Any] | None:
    if not history_id:
        return None
    with sf() as db:
        if not _has_sql(db):
            rec = _MEM_HISTORY.get(history_id)
            if not rec or int(rec.get("user_id") or 0) != user_id:
                return None
            return _history_public(rec, detail=True)
        _ensure_history_table(db)
        row = (
            db.execute(
                text(
                    "SELECT history_id, user_id, brief, suggested_id, name, role, manifest, events, created_at "
                    "FROM employee_draft_history WHERE history_id = :hid AND user_id = :uid"
                ),
                {"hid": history_id, "uid": user_id},
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        try:
            manifest = json.loads(row["manifest"] or "{}")
        except Exception:
            manifest = {}
        try:
            events = json.loads(row["events"] or "[]")
        except Exception:
            events = []
        return _history_public(
            {
                "history_id": row["history_id"],
                "user_id": row["user_id"],
                "brief": row["brief"],
                "suggested_id": row["suggested_id"],
                "name": row["name"],
                "role": row["role"],
                "manifest": manifest,
                "events": events,
                "created_at": row["created_at"],
            },
            detail=True,
        )


def _history_refresh_events(
    events: list[Dict[str, Any]], manifest: Dict[str, Any], name: str, role: str
) -> list[Dict[str, Any]]:
    v2 = (
        manifest.get("employee_config_v2")
        if isinstance(manifest.get("employee_config_v2"), dict)
        else {}
    )
    out: list[Dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        item = dict(ev)
        if item.get("event") == "stage_done":
            stage = item.get("stage")
            data = item.get("data")
            if isinstance(data, dict):
                data = dict(data)
                if stage == "design_v2" and v2:
                    for key in (
                        "identity",
                        "perception",
                        "memory",
                        "cognition",
                        "actions",
                        "metadata",
                    ):
                        if key in v2:
                            if isinstance(v2[key], dict) and isinstance(data.get(key), dict):
                                merged = dict(data[key])
                                merged.update(v2[key])
                                data[key] = merged
                            else:
                                data[key] = v2[key]
                if stage == "parse_intent":
                    if name:
                        data["name"] = name
                    if role:
                        data["role"] = role
                item["data"] = data
        elif item.get("event") == "pipeline_done":
            item["manifest"] = manifest
        out.append(item)
    return out


def _history_latest_for_pack(
    sf: Callable[[], Session], user_id: int, pack_id: str
) -> Dict[str, Any] | None:
    pid = str(pack_id or "").strip()
    if not pid:
        return None
    with sf() as db:
        if not _has_sql(db):
            candidates = [
                rec
                for rec in _MEM_HISTORY.values()
                if int(rec.get("user_id") or 0) == user_id
                and str(rec.get("suggested_id") or "") == pid
            ]
            if not candidates:
                return None
            rec = max(candidates, key=lambda r: float(r.get("created_at") or 0))
            return {
                **rec,
                "manifest": dict(rec.get("manifest") or {}),
                "events": list(rec.get("events") or []),
            }
        _ensure_history_table(db)
        row = (
            db.execute(
                text(
                    "SELECT history_id, user_id, brief, suggested_id, name, role, manifest, events, created_at "
                    "FROM employee_draft_history WHERE user_id = :uid AND suggested_id = :pid "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"uid": user_id, "pid": pid},
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        try:
            manifest = json.loads(row["manifest"] or "{}")
        except Exception:
            manifest = {}
        try:
            events = json.loads(row["events"] or "[]")
        except Exception:
            events = []
        return {
            "history_id": row["history_id"],
            "user_id": row["user_id"],
            "brief": row["brief"],
            "suggested_id": row["suggested_id"],
            "name": row["name"],
            "role": row["role"],
            "manifest": manifest,
            "events": events,
            "created_at": row["created_at"],
        }


def sync_history_after_employee_save(
    sf: Callable[[], Session],
    user_id: int,
    pack_id: str,
    manifest: Dict[str, Any],
) -> None:
    """保存草稿（含调试中 AI 修改）后同步更新最新一条生成历史，避免旧历史覆盖新修改。"""
    try:
        rec = _history_latest_for_pack(sf, int(user_id), pack_id)
        if not rec:
            return
        manifest = dict(manifest or {})
        brief = str(rec.get("brief") or "")
        old_events = list(rec.get("events") or [])
        name, role = _history_meta(manifest, old_events, brief)
        events = _history_refresh_events(old_events, manifest, name, role)
        _history_upsert(
            sf,
            {
                **rec,
                "name": name or rec.get("name") or "",
                "role": role or rec.get("role") or "",
                "manifest": manifest,
                "events": events,
            },
        )
    except Exception:
        _LOG.warning("employee history sync after save failed", exc_info=True)


def _normalize_job_id(raw: str | None) -> str:
    value = (raw or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{8,80}", value):
        return value
    return f"ed-{uuid.uuid4().hex}"


def _mem_job_copy(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": rec["job_id"],
        "user_id": rec["user_id"],
        "status": rec["status"],
        "events": list(rec["events"]),
        "created_at": rec["created_at"],
        "updated_at": rec["updated_at"],
    }


def _job_create(
    sf: Callable[[], Session], job_id: str, user_id: int
) -> tuple[Dict[str, Any], bool]:
    with sf() as db:
        if not _has_sql(db):
            existing = _MEM_JOBS.get(job_id)
            if existing:
                return _mem_job_copy(existing), False
            now = time.time()
            rec = {
                "job_id": job_id,
                "user_id": user_id,
                "status": "running",
                "events": [],
                "created_at": now,
                "updated_at": now,
            }
            _MEM_JOBS[job_id] = rec
            return _mem_job_copy(rec), True
        _ensure_jobs_table(db)
        row = (
            db.execute(
                text(
                    "SELECT job_id, user_id, status, events, created_at, updated_at "
                    "FROM employee_draft_jobs WHERE job_id = :jid"
                ),
                {"jid": job_id},
            )
            .mappings()
            .first()
        )
        if row:
            return {
                "job_id": row["job_id"],
                "user_id": row["user_id"],
                "status": row["status"],
                "events": json.loads(row["events"] or "[]"),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }, False
        now = time.time()
        db.execute(
            text(
                "INSERT INTO employee_draft_jobs "
                "(job_id, user_id, status, events, created_at, updated_at) "
                "VALUES (:jid, :uid, 'running', '[]', :now, :now)"
            ),
            {"jid": job_id, "uid": user_id, "now": now},
        )
        db.execute(
            text("DELETE FROM employee_draft_jobs WHERE updated_at < :cutoff"),
            {"cutoff": now - _JOB_TTL_SECONDS},
        )
        db.commit()
        return {
            "job_id": job_id,
            "user_id": user_id,
            "status": "running",
            "events": [],
            "created_at": now,
            "updated_at": now,
        }, True


def _job_load(sf: Callable[[], Session], job_id: str) -> Dict[str, Any] | None:
    with sf() as db:
        if not _has_sql(db):
            rec = _MEM_JOBS.get(job_id)
            return _mem_job_copy(rec) if rec else None
        _ensure_jobs_table(db)
        row = (
            db.execute(
                text(
                    "SELECT job_id, user_id, status, events, created_at, updated_at "
                    "FROM employee_draft_jobs WHERE job_id = :jid"
                ),
                {"jid": job_id},
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        return {
            "job_id": row["job_id"],
            "user_id": row["user_id"],
            "status": row["status"],
            "events": json.loads(row["events"] or "[]"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


def _job_append(
    sf: Callable[[], Session], job_id: str, ev: Dict[str, Any], *, status: str | None = None
) -> None:
    with sf() as db:
        if not _has_sql(db):
            rec = _MEM_JOBS.get(job_id)
            if not rec:
                return
            rec["events"].append(ev)
            if status:
                rec["status"] = status
            rec["updated_at"] = time.time()
            return
        _ensure_jobs_table(db)
        row = db.execute(
            text("SELECT events FROM employee_draft_jobs WHERE job_id = :jid"),
            {"jid": job_id},
        ).first()
        if not row:
            return
        try:
            events = json.loads(row[0] or "[]")
        except Exception:
            events = []
        events.append(ev)
        now = time.time()
        if status:
            db.execute(
                text(
                    "UPDATE employee_draft_jobs SET events = :events, status = :status, updated_at = :now "
                    "WHERE job_id = :jid"
                ),
                {
                    "events": json.dumps(events, ensure_ascii=False),
                    "status": status,
                    "now": now,
                    "jid": job_id,
                },
            )
        else:
            db.execute(
                text(
                    "UPDATE employee_draft_jobs SET events = :events, updated_at = :now "
                    "WHERE job_id = :jid"
                ),
                {"events": json.dumps(events, ensure_ascii=False), "now": now, "jid": job_id},
            )
        db.commit()


async def _run_employee_draft_job(
    job_id: str,
    user_id: int,
    body: EmployeeAiDraftBody,
    user_fallback: User,
    ports: DraftPorts,
) -> None:
    from modstore_server.employee_ai_pipeline import run_pipeline
    from modstore_server.llm_key_resolver import (
        OAI_COMPAT_OPENAI_STYLE_PROVIDERS,
        resolve_api_key,
        resolve_base_url,
    )
    from modstore_server.models import Workflow as WorkflowModel
    from modstore_server.script_agent.llm_client import RealLlmClient

    sf = ports.database()
    state: Dict[str, Any] = {"stage": "init", "terminal": False}

    async def _emit(ev: Dict[str, Any]) -> None:
        event_name = ev.get("event")
        if event_name in {"pipeline_done", "pipeline_error"}:
            state["terminal"] = True
        status = (
            "done"
            if event_name == "pipeline_done"
            else ("error" if event_name == "pipeline_error" else None)
        )
        _job_append(sf, job_id, ev, status=status)
        if event_name == "pipeline_done":
            try:
                _history_record_job(
                    sf,
                    job_id,
                    int(user_id),
                    brief=body.brief,
                    suggested_id=body.suggested_id or "",
                    fallback_event=ev,
                )
            except Exception:
                _LOG.warning("employee_ai_draft history save failed", exc_info=True)

    try:
        with sf() as db:
            user = user_fallback
            getter = getattr(db, "get", None)
            if callable(getter):
                try:
                    fetched = getter(User, user_id)
                    if fetched is not None:
                        user = fetched
                except Exception:
                    pass
            prov, mdl, err = await ports.resolve_model(db, user, body.provider, body.model)
            if err or not prov or not mdl:
                await _emit(
                    {"event": "pipeline_error", "stage": "init", "error": err or "未解析出可用模型"}
                )
                return
            api_key, _ = resolve_api_key(db, cast(int, user_id), prov)
            if not api_key:
                await _emit(
                    {
                        "event": "pipeline_error",
                        "stage": "init",
                        "error": "该供应商未配置可用 API Key",
                    }
                )
                return
            base_url = (
                resolve_base_url(db, cast(int, user_id), prov)
                if prov in OAI_COMPAT_OPENAI_STYLE_PROVIDERS
                else None
            )
            llm = RealLlmClient(
                prov,
                api_key=api_key,
                model=mdl,
                base_url=base_url,
                forbid_reasoning_fallback=True,
            )
            wf_rows = (
                db.query(WorkflowModel)
                .filter(
                    WorkflowModel.user_id == cast(int, user_id),
                    WorkflowModel.is_active.is_(True),
                )
                .order_by(WorkflowModel.updated_at.desc())
                .limit(20)
                .all()
            )
            eligible_wfs = [
                {
                    "id": w.id,
                    "name": w.name or "",
                    "description": w.description or "",
                    "sandbox_passed": bool(getattr(w, "sandbox_passed_for_current_graph", False)),
                }
                for w in wf_rows
            ]

            async def _gen_wf_fallback() -> Dict[str, Any]:
                _pack_id = (body.suggested_id or "").strip() or None
                _pack_label = (body.brief[:40] if body.brief else "").strip() or _pack_id
                with sf() as db2:
                    return await ports.generate_workflow(
                        db2,
                        user,
                        role=body.brief[:40],
                        scenario=body.brief[:120],
                        workflow_name=f"AI 员工工作流 - {(body.suggested_id or body.brief[:16]).strip()}",
                        provider=prov,
                        model=mdl,
                        target_employee_pack_id=_pack_id,
                        target_employee_label=_pack_label,
                    )

            async def _on_ev(ev: Dict[str, Any]) -> None:
                if ev.get("stage"):
                    state["stage"] = str(ev["stage"])
                await _emit(ev)

            result = await run_pipeline(
                body.brief,
                llm=llm,
                on_event=_on_ev,
                eligible_workflows=eligible_wfs,
                generate_workflow_fallback=_gen_wf_fallback,
            )
            if result is None and not state["terminal"]:
                await _emit(
                    {
                        "event": "pipeline_error",
                        "stage": state["stage"],
                        "error": "员工生成未完成，请重试或检查模型服务配置",
                    }
                )
    except asyncio.CancelledError:
        try:
            _job_append(
                sf,
                job_id,
                {
                    "event": "pipeline_error",
                    "stage": state["stage"],
                    "error": "生成任务被服务中断，请重试",
                },
                status="error",
            )
        except Exception:
            pass
        raise
    except Exception as exc:  # pragma: no cover - defensive SSE error boundary
        _LOG.exception("employee_ai_draft failed at stage=%s user_id=%s", state["stage"], user_id)
        if not state["terminal"]:
            try:
                _job_append(
                    sf,
                    job_id,
                    {
                        "event": "pipeline_error",
                        "stage": state["stage"],
                        "error": str(exc) or type(exc).__name__,
                    },
                    status="error",
                )
            except Exception:
                pass


async def employee_ai_draft(
    body: EmployeeAiDraftBody,
    user: User = Depends(_get_current_user),
    *,
    ports: DraftPorts,
):
    """SSE 事件序列：stage_start / stage_progress / stage_done / stage_error / pipeline_done。

    生成任务在后台独立执行并写入 ``employee_draft_jobs``；SSE 断开不会中止任务，
    前端可用请求体中的 ``job_id`` 通过 GET /api/workbench/employee-ai/draft/jobs/{job_id}
    断言/续接进度。``pipeline_done`` 携带完整 manifest。
    """
    sf = ports.database()
    uid = cast(int, user.id)
    job_id = _normalize_job_id(body.job_id)
    job, created = _job_create(sf, job_id, uid)
    if int(job["user_id"]) != uid:
        raise HTTPException(409, "生成任务 ID 已被占用")
    if created:
        task = asyncio.create_task(_run_employee_draft_job(job_id, uid, body, user, ports))
        _JOB_TASKS[job_id] = task

        def _on_done(_t: asyncio.Task[Any], jid: str = job_id) -> None:
            _JOB_TASKS.pop(jid, None)

        task.add_done_callback(_on_done)

    async def _stream() -> AsyncIterator[bytes]:
        sent = 0
        last_stage = "init"
        last_hb = time.monotonic()
        started = time.monotonic()
        hb_interval = _sse_heartbeat_interval_seconds()
        poll_interval = min(0.25, max(0.01, hb_interval / 2.0))
        while True:
            current = _job_load(sf, job_id)
            if current is None:
                break
            events = current["events"]
            while sent < len(events):
                ev = events[sent]
                sent += 1
                if ev.get("stage"):
                    last_stage = str(ev["stage"])
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()
                if ev.get("event") in {"pipeline_done", "pipeline_error"}:
                    return
            if current["status"] in {"done", "error"}:
                return
            now = time.monotonic()
            if now - last_hb >= hb_interval:
                hb = {
                    "event": "heartbeat",
                    "stage": last_stage,
                    "elapsed_s": int(now - started),
                }
                yield f"data: {json.dumps(hb, ensure_ascii=False)}\n\n".encode()
                last_hb = now
            await asyncio.sleep(poll_interval)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Employee-Draft-Job-Id": job_id,
        },
    )


async def employee_ai_draft_job(
    job_id: str,
    user: User = Depends(_get_current_user),
    *,
    ports: DraftPorts,
):
    """查询 AI 员工生成任务进度（断线/切后台后恢复用）。"""
    sf = ports.database()
    job = _job_load(sf, _normalize_job_id(job_id))
    if not job or int(job["user_id"]) != int(user.id):
        raise HTTPException(404, "生成任务不存在或已过期")
    return {"job_id": job["job_id"], "status": job["status"], "events": job["events"]}


async def employee_ai_draft_history(
    user: User = Depends(_get_current_user),
    *,
    limit: int = 30,
    ports: DraftPorts,
):
    """列出当前用户的 AI 员工生成历史。"""
    sf = ports.database()
    uid = cast(int, user.id)
    try:
        _history_backfill(sf, uid)
    except Exception:
        _LOG.warning("employee_ai_draft_history backfill failed", exc_info=True)
    items = _history_list(sf, uid, max(1, min(int(limit or 30), 100)))
    return {"ok": True, "items": items}


async def employee_ai_draft_history_item(
    history_id: str,
    user: User = Depends(_get_current_user),
    *,
    ports: DraftPorts,
):
    """读取指定历史生成记录（含 manifest 与可回放事件）。"""
    sf = ports.database()
    rec = _history_load(sf, str(history_id or "").strip(), int(user.id))
    if not rec:
        raise HTTPException(404, "历史记录不存在或无权访问")
    return {"ok": True, **rec}


async def employee_ai_refine_prompt(
    body: EmployeeAiRefinePromptBody,
    user: User = Depends(_get_current_user),
    *,
    ports: DraftPorts,
):
    """用 LLM 重写 employee system prompt，返回优化后文本与一句话 diff 说明。"""
    from modstore_server.employee_ai_pipeline import refine_system_prompt
    from modstore_server.llm_key_resolver import (
        OAI_COMPAT_OPENAI_STYLE_PROVIDERS,
        resolve_api_key,
        resolve_base_url,
    )
    from modstore_server.script_agent.llm_client import RealLlmClient

    sf = ports.database()
    with sf() as db:
        prov, mdl, err = await ports.resolve_model(db, user, body.provider, body.model)
        if err or not prov or not mdl:
            raise HTTPException(400, err or "未解析出可用模型")
        api_key, _ = resolve_api_key(db, cast(int, user.id), prov)
        if not api_key:
            raise HTTPException(400, "该供应商未配置可用 API Key")
        base_url = (
            resolve_base_url(db, cast(int, user.id), prov)
            if prov in OAI_COMPAT_OPENAI_STYLE_PROVIDERS
            else None
        )
    llm = RealLlmClient(
        prov,
        api_key=api_key,
        model=mdl,
        base_url=base_url,
        forbid_reasoning_fallback=True,
    )
    result, err = await refine_system_prompt(
        current_prompt=body.current_prompt,
        instruction=body.instruction,
        role_context=body.role_context,
        llm=llm,
    )
    if err or result is None:
        raise HTTPException(502, f"Prompt 优化失败: {err or '未知错误'}")
    return result
