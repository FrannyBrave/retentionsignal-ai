"""Human-in-the-loop HubSpot CRM Action Queue API endpoints."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import get_db, get_hubspot
from app.api.security import require_admin_key
from app.config import get_settings
from app.integrations.hubspot.client import HubSpotClient
from app.services.crm_sync_service import (
    execute_approved_actions,
    list_crm_actions,
    plan_crm_actions,
    review_crm_action,
)

router = APIRouter(prefix="/crm", tags=["crm"])


class PlanActionsIn(BaseModel):
    include_health_sync: bool = True
    include_rebalance: bool = True


class ReviewActionIn(BaseModel):
    reviewed_by: str = Field(min_length=1, max_length=120)
    review_note: str | None = Field(default=None, max_length=500)


@router.get("/actions")
def get_actions(
    status: str | None = Query(
        default=None,
        pattern="^(pending_approval|approved|rejected|succeeded|failed|needs_reconciliation)$",
    ),
    route: str | None = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    actions = list_crm_actions(conn, status=status, route=route)
    return {"count": len(actions), "actions": actions}


@router.post("/plan", dependencies=[Depends(require_admin_key)])
def plan_actions(
    payload: PlanActionsIn | None = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    req = payload or PlanActionsIn()
    return plan_crm_actions(
        conn,
        include_health_sync=req.include_health_sync,
        include_rebalance=req.include_rebalance,
    )


@router.post("/actions/{action_id}/approve", dependencies=[Depends(require_admin_key)])
def approve_action(
    action_id: int,
    payload: ReviewActionIn,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    try:
        updated = review_crm_action(
            conn,
            action_id,
            decision="approved",
            reviewed_by=payload.reviewed_by,
            review_note=payload.review_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail=f"CRM action {action_id} not found.")
    return updated


@router.post("/actions/{action_id}/reject", dependencies=[Depends(require_admin_key)])
def reject_action(
    action_id: int,
    payload: ReviewActionIn,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    try:
        updated = review_crm_action(
            conn,
            action_id,
            decision="rejected",
            reviewed_by=payload.reviewed_by,
            review_note=payload.review_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail=f"CRM action {action_id} not found.")
    return updated


@router.post("/execute", dependencies=[Depends(require_admin_key)])
def execute_actions(
    conn: sqlite3.Connection = Depends(get_db),
    hubspot: HubSpotClient = Depends(get_hubspot),
) -> dict[str, Any]:
    settings = get_settings()
    return execute_approved_actions(conn, hubspot, max_attempts=settings.crm_action_max_attempts)
