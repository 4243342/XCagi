"""Versioned corrections of installed workspace plans in the existing record transaction."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.mod_sdk import industry_business_contract as domain


class ChangePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=1)
    changes: dict = Field(min_length=1, max_length=32)


def _check_descendant_dates(conn, contract, entities, entity_id, code, values):
    schedule = contract["schedule"]
    chain = schedule["chain"]
    due, start = schedule["due_field"], schedule["start_field"]
    lower = values.get(start)
    parent_codes = "SELECT code FROM business_records WHERE section=? AND code=?"
    params = [entity_id, code]
    for child_id in chain[chain.index(entity_id) + 1:]:
        link = entities[child_id]["completion_parent"]
        children = (
            " FROM business_records WHERE section=? "
            f"AND json_extract(data, ?) IN ({parent_codes})"
        )
        params = [child_id, "$." + link, *params]
        earliest, latest = conn.execute(
            "SELECT min(json_extract(data, ?)), max(json_extract(data, ?))" + children,
            ["$." + due, "$." + due, *params],
        ).fetchone()
        if latest is None:
            return
        if latest > values[due] or (lower is not None and earliest < lower):
            raise HTTPException(409, "新的排期与已登记的下级计划冲突")
        parent_codes = "SELECT code" + children


def change_plan(conn, contract, entities, entity, row, body, resolve, actor_id):
    allowed = entity.get("editable_plan_fields", [])
    if not body.changes.keys() <= set(allowed):
        raise HTTPException(422, "包含不可修改的计划字段")
    if row["revision"] != body.revision:
        # A lost acknowledgement may be retried. Return the same receipt only for
        # the immediately preceding edit by this actor with the original command.
        if row["revision"] == body.revision + 1 and "initial_plan" in row.keys():
            previous = conn.execute(
                "SELECT command,receipt FROM plan_changes WHERE section=? AND code=? AND revision=?",
                (entity["id"], row["code"], row["revision"]),
            ).fetchone()
            if previous and json.loads(previous["command"]) == body.changes:
                receipt = json.loads(previous["receipt"])
                if receipt["changed_by"] == actor_id:
                    return receipt
        raise HTTPException(409, "记录版本已变更，请刷新")
    if row["stage"] == len(entity["statuses"]) - 1:
        raise HTTPException(409, "已完成的计划不可修改")
    current = json.loads(row["data"])
    values = domain.validate_record(contract, entity["id"], {**current, **body.changes}, resolve)
    changed = [key for key in body.changes if current[key] != values[key]]
    if not changed:
        raise HTTPException(422, "计划内容未发生变化")
    schedule = contract["schedule"]
    if {schedule["due_field"], schedule["start_field"]}.intersection(changed):
        _check_descendant_dates(conn, contract, entities, entity["id"], row["code"], values)
    receipt = {
        "revision": body.revision + 1,
        "changed_by": actor_id,
        "changed_at": datetime.now(UTC).isoformat(),
        "before": {key: current[key] for key in changed},
        "after": {key: values[key] for key in changed},
    }
    conn.execute(
        """CREATE TABLE IF NOT EXISTS plan_changes (
        section TEXT NOT NULL, code TEXT NOT NULL, revision INTEGER NOT NULL,
        command TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(section, code, revision))"""
    )
    conn.execute(
        "INSERT INTO plan_changes(section,code,revision,command,receipt) VALUES(?,?,?,?,?)",
        (entity["id"], row["code"], receipt["revision"], json.dumps(body.changes, ensure_ascii=False),
         json.dumps(receipt, ensure_ascii=False)),
    )
    if "initial_plan" not in row.keys():
        conn.execute("ALTER TABLE business_records ADD COLUMN initial_plan TEXT")
    conn.execute(
        "UPDATE business_records SET initial_plan=coalesce(initial_plan,data), title=?,data=?,revision=revision+1 "
        "WHERE section=? AND code=?",
        (values.get("title") or values.get("name") or row["code"], json.dumps(values, ensure_ascii=False),
         entity["id"], row["code"]),
    )
    return receipt


def plan_history(conn, entity_id, code, after):
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_changes'").fetchone()
    if not exists:
        return {"changes": [], "next_after": None}
    rows = conn.execute(
        "SELECT receipt FROM plan_changes WHERE section=? AND code=? AND revision>? ORDER BY revision LIMIT 101",
        (entity_id, code, after),
    ).fetchall()
    changes = [json.loads(row[0]) for row in rows[:100]]
    return {"changes": changes, "next_after": changes[-1]["revision"] if len(rows) > 100 else None}
