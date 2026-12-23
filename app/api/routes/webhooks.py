"""HMAC-SHA256 authenticated, replay-protected, idempotent webhook ingestion endpoints.

Endpoints:
  * POST /webhooks/telemetry — product seat, AI agent, and AI credit consumption snapshots
  * POST /webhooks/calls     — customer call transcript delivery (Gong / Chorus / Zoom / Fathom style)

Security & reliability guarantees:
  * Strict 64 KB body limit (HTTP 413 on oversized payloads)
  * HMAC-SHA256 over "<timestamp>.<raw_body>" via X-RetentionSignal-Timestamp & X-RetentionSignal-Signature
  * Replay window bounded by WEBHOOK_MAX_SKEW_SECONDS
  * Atomic SQLite `BEGIN IMMEDIATE` idempotency on `event_id` (concurrent redeliveries return cached result)
"""

from __future__ import annotations

import json
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from app.api.deps import get_db
from app.api.security import verify_webhook
from app.config import get_settings
from app.services.datasets import normalize_transcript_hash
from app.services.health_scoring import recompute_health_scores
from app.storage.repository import get_webhook_event, save_webhook_event, upsert_usage_snapshot, utcnow_iso

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

MAX_WEBHOOK_BODY_BYTES = 64 * 1024


class TelemetryWebhookPayload(BaseModel):
    event_id: str = Field(min_length=3, max_length=128)
    account_id: str = Field(min_length=2, max_length=64)
    snapshot_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    active_seats: int = Field(ge=0)
    agent_runs: int = Field(default=0, ge=0)
    agent_features_used: int = Field(ge=0)
    agent_features_total: int = Field(gt=0)
    credits_consumed: int = Field(ge=0)
    open_p1_tickets: int = Field(default=0, ge=0)
    nps_score: int | None = Field(default=None, ge=-100, le=100)
    recompute_health: bool = False


class CallWebhookPayload(BaseModel):
    event_id: str = Field(min_length=3, max_length=128)
    call_id: str = Field(min_length=2, max_length=64)
    account_id: str = Field(min_length=2, max_length=64)
    call_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    call_type: Literal["qbr", "checkin", "onboarding", "escalation", "expansion_discovery"]
    title: str = Field(min_length=2, max_length=200)
    participants: list[str] = Field(default_factory=list)
    transcript_text: str = Field(min_length=10)


async def _read_and_verify_body(
    request: Request,
    timestamp: str | None,
    signature: str | None,
) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_WEBHOOK_BODY_BYTES:
                raise HTTPException(status_code=413, detail="Webhook body exceeds 64 KB limit.")
        except ValueError:
            pass
    body = await request.body()
    if len(body) > MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Webhook body exceeds 64 KB limit.")
    verify_webhook(body, timestamp, signature)
    return body


def _parse_payload(body: bytes, model_cls: type[BaseModel]) -> Any:
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"Malformed JSON body: {exc}") from None
    try:
        return model_cls.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from None


@router.post("/telemetry")
async def telemetry_webhook(
    request: Request,
    x_retentionsignal_timestamp: Annotated[str | None, Header()] = None,
    x_retentionsignal_signature: Annotated[str | None, Header()] = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    body = await _read_and_verify_body(request, x_retentionsignal_timestamp, x_retentionsignal_signature)
    payload: TelemetryWebhookPayload = _parse_payload(body, TelemetryWebhookPayload)

    # Fast-path idempotency check
    existing = get_webhook_event(conn, payload.event_id)
    if existing is not None:
        return {"duplicate": True, "event_id": payload.event_id, **existing["result"]}

    # Atomic claim & write inside BEGIN IMMEDIATE so concurrent duplicate event_ids never race
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = get_webhook_event(conn, payload.event_id)
        if existing is not None:
            conn.execute("ROLLBACK")
            return {"duplicate": True, "event_id": payload.event_id, **existing["result"]}

        account = conn.execute("SELECT id FROM accounts WHERE id = ?", (payload.account_id,)).fetchone()
        if account is None:
            conn.execute("ROLLBACK")
            raise HTTPException(status_code=404, detail=f"Unknown account_id: {payload.account_id}")

        upsert_usage_snapshot(
            conn,
            {
                "account_id": payload.account_id,
                "snapshot_date": payload.snapshot_date,
                "active_seats": payload.active_seats,
                "agent_runs": payload.agent_runs,
                "agent_features_used": payload.agent_features_used,
                "agent_features_total": payload.agent_features_total,
                "credits_consumed": payload.credits_consumed,
                "open_p1_tickets": payload.open_p1_tickets,
                "nps_score": payload.nps_score,
                "event_id": payload.event_id,
            },
        )
        result: dict[str, Any] = {
            "status": "processed",
            "account_id": payload.account_id,
            "snapshot_date": payload.snapshot_date,
            "credits_consumed": payload.credits_consumed,
        }
        save_webhook_event(conn, payload.event_id, "telemetry", result)
        conn.execute("COMMIT")
    except HTTPException:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = ""

    if payload.recompute_health:
        settings = get_settings()
        recompute_health_scores(conn, sql_models_dir=settings.sql_models_dir)

    return {"duplicate": False, "event_id": payload.event_id, **result}


@router.post("/calls")
async def calls_webhook(
    request: Request,
    x_retentionsignal_timestamp: Annotated[str | None, Header()] = None,
    x_retentionsignal_signature: Annotated[str | None, Header()] = None,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    body = await _read_and_verify_body(request, x_retentionsignal_timestamp, x_retentionsignal_signature)
    payload: CallWebhookPayload = _parse_payload(body, CallWebhookPayload)

    existing = get_webhook_event(conn, payload.event_id)
    if existing is not None:
        return {"duplicate": True, "event_id": payload.event_id, **existing["result"]}

    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = get_webhook_event(conn, payload.event_id)
        if existing is not None:
            conn.execute("ROLLBACK")
            return {"duplicate": True, "event_id": payload.event_id, **existing["result"]}

        account = conn.execute("SELECT id FROM accounts WHERE id = ?", (payload.account_id,)).fetchone()
        if account is None:
            conn.execute("ROLLBACK")
            raise HTTPException(status_code=404, detail=f"Unknown account_id: {payload.account_id}")

        content_hash = normalize_transcript_hash(payload.transcript_text)
        prior = conn.execute(
            """
            SELECT id FROM call_transcripts
            WHERE content_hash = ? AND status != 'duplicate_content'
            LIMIT 1
            """,
            (content_hash,),
        ).fetchone()
        call_status = "duplicate_content" if prior is not None else "pending"
        duplicate_of = prior["id"] if prior is not None else None

        conn.execute(
            """
            INSERT OR IGNORE INTO call_transcripts (
                id, account_id, call_date, call_type, title, participants,
                transcript_text, content_hash, status, duplicate_of, processed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.call_id,
                payload.account_id,
                payload.call_date,
                payload.call_type,
                payload.title,
                json.dumps(payload.participants),
                payload.transcript_text,
                content_hash,
                call_status,
                duplicate_of,
                utcnow_iso() if call_status == "duplicate_content" else None,
            ),
        )
        result = {
            "status": "processed",
            "call_id": payload.call_id,
            "account_id": payload.account_id,
            "call_status": call_status,
            "duplicate_of": duplicate_of,
        }
        save_webhook_event(conn, payload.event_id, "calls", result)
        conn.execute("COMMIT")
    except HTTPException:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = ""

    return {"duplicate": False, "event_id": payload.event_id, **result}
