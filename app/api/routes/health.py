"""Service health & mode inspection endpoint."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import get_db
from app.config import get_settings

router = APIRouter(tags=["health"])


@router.get("/health")
def health(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    account_count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    scored_count = conn.execute("SELECT COUNT(*) FROM health_scores").fetchone()[0]
    return {
        "status": "ok",
        "app": settings.app_name,
        "demo_mode": settings.demo_mode,
        "hubspot_writes_enabled": settings.hubspot_allow_writes,
        "claude_analysis_enabled": settings.claude_analysis_enabled,
        "accounts": account_count,
        "scored_accounts": scored_count,
    }
