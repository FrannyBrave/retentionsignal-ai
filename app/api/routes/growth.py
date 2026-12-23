"""CS Leadership Growth & Usage Visibility API endpoint."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import get_db
from app.services.growth_visibility import get_growth_visibility_summary

router = APIRouter(prefix="/growth", tags=["growth"])


@router.get("/summary")
def growth_summary(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return get_growth_visibility_summary(conn)
