"""Account portfolio, Account 360 detail, synthetic ingestion, usage updates, and health refresh."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import get_db
from app.api.security import require_admin_key
from app.config import get_settings
from app.services.datasets import ingest_synthetic_dataset
from app.services.health_scoring import recompute_health_scores
from app.storage.repository import get_account_detail, list_accounts_with_health, upsert_usage_snapshot

router = APIRouter(prefix="/accounts", tags=["accounts"])


class UsageSnapshotIn(BaseModel):
    snapshot_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    active_seats: int = Field(ge=0)
    agent_runs: int = Field(default=0, ge=0)
    agent_features_used: int = Field(ge=0)
    agent_features_total: int = Field(gt=0)
    credits_consumed: int = Field(ge=0)
    open_p1_tickets: int = Field(default=0, ge=0)
    nps_score: int | None = Field(default=None, ge=-100, le=100)
    recompute_health: bool = True


@router.get("")
def list_accounts(
    tier: str | None = Query(default=None, pattern="^(healthy|watch|at_risk)$"),
    segment: str | None = Query(default=None, pattern="^(enterprise|mid_market|growth)$"),
    csm_id: str | None = None,
    expansion_ready: bool | None = None,
    churn_risk: bool | None = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    accounts = list_accounts_with_health(
        conn,
        tier=tier,
        segment=segment,
        csm_id=csm_id,
        expansion_ready=expansion_ready,
        churn_risk=churn_risk,
    )
    return {"count": len(accounts), "accounts": accounts}


@router.get("/{account_id}")
def get_account(account_id: str, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    detail = get_account_detail(conn, account_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Account '{account_id}' not found.")
    return detail


@router.post("/ingest-synthetic", dependencies=[Depends(require_admin_key)])
def ingest_synthetic(
    recompute_health: bool = Query(default=True),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    settings = get_settings()
    ingest_res = ingest_synthetic_dataset(conn, data_dir=settings.synthetic_data_dir)
    out: dict[str, Any] = {"ingest": ingest_res}
    if recompute_health:
        out["health_refresh"] = recompute_health_scores(conn, sql_models_dir=settings.sql_models_dir)
    return out


@router.post("/recompute-health", dependencies=[Depends(require_admin_key)])
def recompute_health(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    return recompute_health_scores(conn, sql_models_dir=settings.sql_models_dir)


@router.post("/{account_id}/usage", dependencies=[Depends(require_admin_key)])
def record_usage(
    account_id: str,
    payload: UsageSnapshotIn,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    exists = conn.execute("SELECT id FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if exists is None:
        raise HTTPException(status_code=404, detail=f"Account '{account_id}' not found.")
    upsert_usage_snapshot(
        conn,
        {
            "account_id": account_id,
            **payload.model_dump(exclude={"recompute_health"}),
        },
    )
    conn.commit()
    result: dict[str, Any] = {
        "account_id": account_id,
        "snapshot_date": payload.snapshot_date,
        "status": "recorded",
    }
    if payload.recompute_health:
        settings = get_settings()
        result["health_refresh"] = recompute_health_scores(conn, sql_models_dir=settings.sql_models_dir)
    return result
