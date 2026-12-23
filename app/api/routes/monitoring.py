"""Observability, HubSpot/Claude telemetry, and automated data quality endpoints."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import get_db
from app.services.data_quality import run_data_quality_checks
from app.services.monitoring import get_monitoring_summary

router = APIRouter(prefix="/monitoring", tags=["monitoring"])


@router.get("/summary")
def monitoring_summary(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    return get_monitoring_summary(conn)


@router.get("/data-quality")
def data_quality(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    summary = get_monitoring_summary(conn)["data_quality"]
    if summary["total_checks"] == 0:
        return run_data_quality_checks(conn)
    return summary
