"""Customer call transcripts & structured Claude / offline analysis endpoints."""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import get_call_analyzer, get_db
from app.api.security import require_admin_key
from app.config import get_settings
from app.services.call_service import analyze_pending_calls, ingest_call_transcript, list_calls

router = APIRouter(prefix="/calls", tags=["calls"])


class CallTranscriptIn(BaseModel):
    id: str = Field(min_length=2, max_length=64)
    account_id: str = Field(min_length=2, max_length=64)
    call_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    call_type: Literal["qbr", "checkin", "onboarding", "escalation", "expansion_discovery"]
    title: str = Field(min_length=2, max_length=200)
    participants: list[str] = Field(default_factory=list)
    transcript_text: str = Field(min_length=10)


class AnalyzeCallsIn(BaseModel):
    mode: Literal["auto", "claude", "deterministic"] = "auto"
    recompute_health: bool = True
    limit: int | None = Field(default=None, ge=1, le=100)


@router.get("")
def get_calls(
    account_id: str | None = None,
    status: str | None = Query(default=None, pattern="^(pending|analyzed|duplicate_content|failed)$"),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    calls = list_calls(conn, account_id=account_id, status=status)
    return {"count": len(calls), "calls": calls}


@router.post("", dependencies=[Depends(require_admin_key)])
def create_call(
    payload: CallTranscriptIn,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    try:
        return ingest_call_transcript(conn, payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None


@router.post("/analyze", dependencies=[Depends(require_admin_key)])
def analyze_calls(
    payload: AnalyzeCallsIn | None = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    req = payload or AnalyzeCallsIn()
    settings = get_settings()
    analyzer = get_call_analyzer(settings, mode=req.mode)
    return analyze_pending_calls(
        conn,
        analyzer=analyzer,
        max_cost_usd=settings.claude_run_budget_usd,
        recompute_health=req.recompute_health,
        sql_models_dir=settings.sql_models_dir,
        limit=req.limit,
    )
