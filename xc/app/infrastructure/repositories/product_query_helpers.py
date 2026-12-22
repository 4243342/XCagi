"""Product catalog filters shared by entity and dictionary reads."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, or_

from app.db.models import Product as ProductModel
from app.domain.product.entities import TRIVIAL_MEASURE_UNITS as TRIVIAL_MEASURE_UNITS


def apply_product_filters(query: Any, **kwargs: Any) -> Any:
    """对产品查询应用 unit_name / model_number / keyword 过滤，返回过滤后的 query。"""
    unit_name = kwargs.get("unit_name")
    if unit_name:
        query = query.filter(ProductModel.unit == unit_name)

    if (codes := kwargs.get("exact_models")) is not None:
        from app.db.db_base import TrimIndexValue

        query = query.filter(
            ProductModel.tenant_id.isnot(None),
            func.lower(TrimIndexValue(ProductModel.model_number)).in_(codes),
        )
    if model := str(kwargs.get("model_number") or "").strip():
        # Legacy catalog search also includes models embedded in product names.
        pattern = f"%{model}%"
        query = query.filter(or_(ProductModel.model_number.like(pattern), ProductModel.name.like(pattern)))

    keyword = str(kwargs.get("keyword") or "").strip()
    if not keyword:
        return query
    fields = (ProductModel.unit, ProductModel.name, ProductModel.model_number, ProductModel.specification)
    unit, name, model, spec = (func.coalesce(field, "") for field in fields)
    blob = unit.op("||")(name).op("||")(model).op("||")(spec)
    normalized = func.upper(func.replace(func.replace(model, "-", ""), " ", ""))
    segments = re.findall(r"[\u4e00-\u9fff]+|[0-9]+|[A-Za-z]+", keyword)
    for part in segments or [keyword]:
        token = part.upper().replace("-", "").replace(" ", "")
        query = query.filter(or_(
            *(field.like(f"%{part}%") for field in fields),
            normalized.like(f"%{token}%"),
            blob.like(f"%{part}%"),
        ))
    return query
