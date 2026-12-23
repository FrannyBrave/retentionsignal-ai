"""Customer Call Transcript Ingestion & Intelligence Service.

Features:
  * Content-hash deduplication so identical re-uploaded transcripts never re-spend tokens
  * Pluggable Claude SDK or Deterministic Offline analyzer with per-run USD budget guard
  * Persists structured insights into `call_insights` and triggers SQL health score refresh
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.integrations.claude.call_analyzer import (
    AnalysisBudgetExceededError,
    AnalysisError,
    CallAnalyzerProtocol,
    DeterministicCallAnalyzer,
)
from app.services.datasets import normalize_transcript_hash
from app.services.health_scoring import recompute_health_scores
from app.services.runs import finish_run, start_run
from app.storage.repository import utcnow_iso


def ingest_call_transcript(conn: sqlite3.Connection, call: dict[str, Any]) -> dict[str, Any]:
    """Insert a call transcript with normalized content-hash deduplication."""
    account = conn.execute("SELECT id FROM accounts WHERE id = ?", (call["account_id"],)).fetchone()
    if account is None:
        raise ValueError(f"Unknown account_id: {call['account_id']}")

    call_id = call["id"]
    existing_by_id = conn.execute(
        "SELECT id, status, duplicate_of FROM call_transcripts WHERE id = ?",
        (call_id,),
    ).fetchone()
    if existing_by_id is not None:
        return {
            "id": existing_by_id["id"],
            "created": False,
            "status": existing_by_id["status"],
            "duplicate_of": existing_by_id["duplicate_of"],
        }

    content_hash = normalize_transcript_hash(call["transcript_text"])
    duplicate = conn.execute(
        """
        SELECT id FROM call_transcripts
        WHERE content_hash = ? AND status != 'duplicate_content'
        ORDER BY call_date ASC, id ASC
        LIMIT 1
        """,
        (content_hash,),
    ).fetchone()

    status = "duplicate_content" if duplicate is not None else "pending"
    duplicate_of = duplicate["id"] if duplicate is not None else None
    participants_json = json.dumps(call.get("participants", []))

    conn.execute(
        """
        INSERT INTO call_transcripts (
            id, account_id, call_date, call_type, title, participants,
            transcript_text, content_hash, status, duplicate_of, processed_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            call_id,
            call["account_id"],
            call["call_date"],
            call["call_type"],
            call["title"],
            participants_json,
            call["transcript_text"],
            content_hash,
            status,
            duplicate_of,
            utcnow_iso() if status == "duplicate_content" else None,
        ),
    )
    conn.commit()
    return {
        "id": call_id,
        "created": True,
        "status": status,
        "duplicate_of": duplicate_of,
    }


def list_calls(
    conn: sqlite3.Connection,
    *,
    account_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if account_id:
        clauses.append("ct.account_id = ?")
        params.append(account_id)
    if status:
        clauses.append("ct.status = ?")
        params.append(status)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    rows = conn.execute(
        f"""
        SELECT
            ct.id, ct.account_id, a.name AS account_name, a.segment, a.arr_usd,
            ct.call_date, ct.call_type, ct.title, ct.participants, ct.status, ct.duplicate_of,
            ct.model, ct.input_tokens, ct.output_tokens, ct.cost_usd, ct.latency_ms, ct.processed_at,
            ci.sentiment_score, ci.sentiment_label, ci.exec_engaged, ci.exec_participant,
            ci.products_pitched, ci.expansion_triggers, ci.churn_risks, ci.next_steps,
            ci.summary, ci.evidence_quote, ci.analyzed_at
        FROM call_transcripts ct
        JOIN accounts a ON a.id = ct.account_id
        LEFT JOIN call_insights ci ON ci.call_id = ct.id
        {where_sql}
        ORDER BY ct.call_date DESC, ct.id DESC
        """,
        params,
    ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        for col in ("participants", "products_pitched", "expansion_triggers", "churn_risks", "next_steps"):
            d[col] = json.loads(d[col]) if d.get(col) else []
        d["exec_engaged"] = bool(d["exec_engaged"]) if d.get("exec_engaged") is not None else False
        out.append(d)
    return out


def analyze_pending_calls(
    conn: sqlite3.Connection,
    analyzer: CallAnalyzerProtocol | None = None,
    *,
    max_cost_usd: float = 0.50,
    recompute_health: bool = True,
    sql_models_dir: str = "sql/models",
    limit: int | None = None,
) -> dict[str, Any]:
    """Analyze pending transcripts with dedupe + budget enforcement and store call_insights."""
    active_analyzer: CallAnalyzerProtocol = analyzer or DeterministicCallAnalyzer()
    run_id = start_run(conn, "analyze_calls")
    try:
        query = """
            SELECT ct.*, a.name AS account_name
            FROM call_transcripts ct
            JOIN accounts a ON a.id = ct.account_id
            WHERE ct.status = 'pending'
            ORDER BY ct.call_date ASC, ct.id ASC
        """
        params: list[Any] = []
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        pending = conn.execute(query, params).fetchall()

        analyzed_ids: list[str] = []
        duplicate_ids: list[str] = []
        failed: list[dict[str, Any]] = []
        total_cost_usd = 0.0
        total_input_tokens = 0
        total_output_tokens = 0
        budget_stopped = False

        for row in pending:
            call_id = row["id"]
            # Check content-hash dedupe against already-analyzed calls
            prior = conn.execute(
                """
                SELECT id FROM call_transcripts
                WHERE content_hash = ? AND status = 'analyzed' AND id != ?
                LIMIT 1
                """,
                (row["content_hash"], call_id),
            ).fetchone()
            if prior is not None:
                conn.execute(
                    """
                    UPDATE call_transcripts
                    SET status = 'duplicate_content', duplicate_of = ?, processed_at = ?
                    WHERE id = ?
                    """,
                    (prior["id"], utcnow_iso(), call_id),
                )
                duplicate_ids.append(call_id)
                continue

            remaining = max(0.0, round(max_cost_usd - total_cost_usd, 6))
            participants = json.loads(row["participants"]) if row["participants"] else []

            try:
                resp = active_analyzer.analyze(
                    account_name=row["account_name"],
                    call_type=row["call_type"],
                    title=row["title"],
                    participants=participants,
                    transcript_text=row["transcript_text"],
                    remaining_budget_usd=remaining,
                )
            except AnalysisBudgetExceededError as exc:
                budget_stopped = True
                failed.append({"call_id": call_id, "error": exc.message, "budget_exceeded": True})
                break
            except AnalysisError as exc:
                conn.execute(
                    "UPDATE call_transcripts SET status = 'failed', processed_at = ? WHERE id = ?",
                    (utcnow_iso(), call_id),
                )
                failed.append({"call_id": call_id, "error": exc.message})
                continue

            now_iso = utcnow_iso()
            res = resp.result
            conn.execute(
                """
                INSERT INTO call_insights (
                    call_id, account_id, sentiment_score, sentiment_label, exec_engaged,
                    exec_participant, products_pitched, expansion_triggers, churn_risks,
                    next_steps, summary, evidence_quote, analyzed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(call_id) DO UPDATE SET
                    sentiment_score = excluded.sentiment_score,
                    sentiment_label = excluded.sentiment_label,
                    exec_engaged = excluded.exec_engaged,
                    exec_participant = excluded.exec_participant,
                    products_pitched = excluded.products_pitched,
                    expansion_triggers = excluded.expansion_triggers,
                    churn_risks = excluded.churn_risks,
                    next_steps = excluded.next_steps,
                    summary = excluded.summary,
                    evidence_quote = excluded.evidence_quote,
                    analyzed_at = excluded.analyzed_at
                """,
                (
                    call_id,
                    row["account_id"],
                    res.sentiment_score,
                    res.sentiment_label,
                    1 if res.exec_engaged else 0,
                    res.exec_participant,
                    json.dumps(res.products_pitched),
                    json.dumps([t.model_dump() for t in res.expansion_triggers]),
                    json.dumps([r.model_dump() for r in res.churn_risks]),
                    json.dumps(res.next_steps),
                    res.summary,
                    res.evidence_quote,
                    now_iso,
                ),
            )
            conn.execute(
                """
                UPDATE call_transcripts
                SET status = 'analyzed', model = ?, input_tokens = ?, output_tokens = ?,
                    cost_usd = ?, latency_ms = ?, processed_at = ?
                WHERE id = ?
                """,
                (
                    resp.model,
                    resp.input_tokens,
                    resp.output_tokens,
                    resp.cost_usd,
                    resp.latency_ms,
                    now_iso,
                    call_id,
                ),
            )
            analyzed_ids.append(call_id)
            total_cost_usd = round(total_cost_usd + resp.cost_usd, 6)
            total_input_tokens += resp.input_tokens
            total_output_tokens += resp.output_tokens

        conn.commit()

        health_refresh = None
        if recompute_health and analyzed_ids:
            health_refresh = recompute_health_scores(conn, sql_models_dir=sql_models_dir)

        stats = {
            "analyzed_count": len(analyzed_ids),
            "analyzed_ids": analyzed_ids,
            "duplicate_count": len(duplicate_ids),
            "duplicate_ids": duplicate_ids,
            "failed_count": len(failed),
            "failed": failed,
            "budget_stopped": budget_stopped,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_cost_usd": total_cost_usd,
            "health_recomputed": health_refresh is not None,
        }
        finish_run(conn, run_id, status="succeeded", stats=stats)
        return {"run_id": run_id, **stats}
    except Exception as exc:
        finish_run(conn, run_id, status="failed", error=str(exc))
        raise
