"""Shared Excel router, temporary workbook location and form coercion."""

import logging
import os

from fastapi import APIRouter

from app.utils.path_io.path_utils import get_app_data_dir

logger = logging.getLogger("app.fastapi_routes.domains.excel.excel_extract")
router: APIRouter = APIRouter(prefix="/api/excel/data", tags=["excel-data"])
TEMP_EXCEL_DIR = os.path.join(get_app_data_dir(), "temp_excel")
os.makedirs(TEMP_EXCEL_DIR, exist_ok=True)


def _form_truthy(value: str, default: bool = True) -> bool:
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on"}


def _form_include_ledger(value: str, default: str = "auto") -> bool | str:
    text = str(value if value is not None else "").strip().lower()
    if not text:
        text = str(default or "auto").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return "auto"
