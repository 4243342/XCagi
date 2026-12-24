"""表格原始网格 sidecar 落盘与清理（供文档生命周期读写、问答计算读取共用）。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def load_excel_grid(parser: Any, path: Path | None) -> dict[str, Any] | None:
    if path is not None and path.suffix.lower() in {".xlsx", ".xls"} and path.is_file():
        return parser.extract_spreadsheet_grid(path)
    return None


def save_grid_sidecar(storage_dir: Path, dataset_key: str, doc_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """原子写入网格 JSON，返回可并入 document.metadata 的字段；失败返回空字典。"""
    try:
        base_dir = storage_dir.parent.resolve()
        rel_grid = f"grids/{dataset_key}/{doc_id}.json"
        grid_path = (base_dir / rel_grid).resolve()
        if not grid_path.is_relative_to(base_dir):
            return {}
        grid_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_grid = grid_path.with_suffix(".json.tmp")
        tmp_grid.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp_grid.replace(grid_path)
        return {"grid_file": rel_grid, "sheet_names": [s["name"] for s in payload.get("sheets", [])]}
    except OSError:
        logger.warning("failed to persist spreadsheet grid sidecar", exc_info=True)
        return {}


def set_doc_grid(parser: Any, src: Path | None, storage_dir: Path, dataset_key: str, doc_id: str, metadata: dict[str, Any]) -> None:
    metadata.pop("grid_file", None)
    payload = load_excel_grid(parser, src)
    if payload and payload.get("sheets"):
        metadata.update(save_grid_sidecar(storage_dir, dataset_key, doc_id, payload))


def delete_grid_sidecar(storage_dir: Path, dataset_key: str, doc_id: str) -> None:
    """删除对应文档的网格 sidecar（忽略不存在或越界路径）。"""
    try:
        base_dir = storage_dir.parent.resolve()
        grid_path = (base_dir / "grids" / dataset_key / f"{doc_id}.json").resolve()
        if grid_path.is_relative_to(base_dir) and grid_path.is_file():
            grid_path.unlink()
    except OSError:
        pass
