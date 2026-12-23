"""End-to-end Customer Health Scoring service powered by SQL analytical models.

Reads computed pillar scores from `mart_customer_health` (defined in sql/models/01..04.sql),
generates transparent line-by-line explanations for CSMs, and persists auditable snapshots
in `health_scores`.
"""

import json
import sqlite3
from typing import Any

from app.services.data_quality import run_data_quality_checks
from app.services.runs import finish_run, start_run
from app.storage.db import apply_sql_models
from app.storage.repository import utcnow_iso


def _build_explanation(row: dict[str, Any]) -> tuple[str, list[str]]:
    lines: list[str] = []
    drivers: list[tuple[float, str]] = []

    seat_pct = float(row["seat_utilization_pct"])
    agent_pct = float(row["agent_adoption_pct"])
    credit_pct = float(row["credit_utilization_pct"])
    credit_delta = float(row["credit_wow_delta_pct"])
    p1_tickets = int(row["open_p1_tickets"])

    lines.append(
        f"Adoption ({row['adoption_score']}/100): {seat_pct:.1f}% seat utilization, "
        f"{agent_pct:.1f}% AI agent feature breadth"
        + (f", -{p1_tickets * 12}pt P1 ticket penalty ({p1_tickets} open)." if p1_tickets else ".")
    )
    lines.append(
        f"AI Credit Velocity ({row['credit_score']}/100): {credit_pct:.1f}% of monthly credit quota used "
        f"({credit_delta:+.1f}% WoW)."
    )
    lines.append(
        f"Executive & Contact Coverage ({row['coverage_score']}/100): "
        f"{row['active_exec_sponsor_count']} active exec sponsor(s), "
        f"{row['champion_count']} champion(s), {row['key_stakeholder_count']} key stakeholder(s)."
    )
    lines.append(
        f"Call Signals ({row['call_signal_score']}/100): avg sentiment {row['avg_call_sentiment']}/100 across "
        f"{row['analyzed_call_count']} analyzed call(s); "
        f"expansion triggers={row['calls_with_expansion_triggers']}, churn risks={row['calls_with_churn_risks']}."
    )

    if row["expansion_ready"]:
        lines.append(
            "Expansion signal: High health + strong AI credit/seat consumption + expansion momentum -> route to Expansion AE."
        )
    if row["churn_risk_flag"]:
        reasons = []
        if float(row["health_score"]) < 52.0:
            reasons.append("overall score below 52")
        if credit_delta <= -20.0:
            reasons.append(f"AI credit burn dropped {credit_delta:.1f}% WoW")
        if p1_tickets >= 2:
            reasons.append(f"{p1_tickets} open P1 incidents")
        if int(row["calls_with_churn_risks"]) >= 1:
            reasons.append("churn risk flagged on customer call")
        lines.append(f"Churn risk alert: {', '.join(reasons)}.")

    # Determine primary driver (lowest pillar if watch/at_risk, highest positive signal if healthy)
    pillar_map = [
        (float(row["adoption_score"]), "product_agent_adoption"),
        (float(row["credit_score"]), "ai_credit_velocity"),
        (float(row["coverage_score"]), "executive_contact_coverage"),
        (float(row["call_signal_score"]), "customer_call_signals"),
    ]
    if row["health_tier"] == "healthy":
        if row["expansion_ready"]:
            primary_driver = "expansion_credit_momentum"
        else:
            primary_driver = max(pillar_map, key=lambda x: x[0])[1]
    else:
        drivers = sorted(pillar_map, key=lambda x: x[0])
        primary_driver = drivers[0][1]

    return primary_driver, lines


def recompute_health_scores(
    conn: sqlite3.Connection,
    *,
    sql_models_dir: str = "sql/models",
) -> dict[str, Any]:
    """Re-apply SQL models, materialize `health_scores`, and run automated data-quality assertions."""
    run_id = start_run(conn, "recompute_health_scores")
    try:
        applied_models = apply_sql_models(conn, sql_models_dir=sql_models_dir)
        mart_rows = [dict(r) for r in conn.execute("SELECT * FROM mart_customer_health").fetchall()]
        now_iso = utcnow_iso()

        tier_counts = {"healthy": 0, "watch": 0, "at_risk": 0}
        expansion_count = 0
        churn_risk_count = 0

        for row in mart_rows:
            primary_driver, explanation = _build_explanation(row)
            score_date = row["latest_snapshot_date"] or now_iso[:10]
            conn.execute(
                """
                INSERT INTO health_scores (
                    account_id, score_date, adoption_score, credit_score, coverage_score, call_signal_score,
                    health_score, health_tier, credit_utilization_pct, credit_wow_delta_pct,
                    seat_utilization_pct, agent_adoption_pct, exec_sponsor_active,
                    expansion_ready, churn_risk_flag, primary_driver, explanation, computed_at
                )
                VALUES (
                    :account_id, :score_date, :adoption_score, :credit_score, :coverage_score, :call_signal_score,
                    :health_score, :health_tier, :credit_utilization_pct, :credit_wow_delta_pct,
                    :seat_utilization_pct, :agent_adoption_pct, :exec_sponsor_active,
                    :expansion_ready, :churn_risk_flag, :primary_driver, :explanation, :computed_at
                )
                ON CONFLICT(account_id) DO UPDATE SET
                    score_date = excluded.score_date,
                    adoption_score = excluded.adoption_score,
                    credit_score = excluded.credit_score,
                    coverage_score = excluded.coverage_score,
                    call_signal_score = excluded.call_signal_score,
                    health_score = excluded.health_score,
                    health_tier = excluded.health_tier,
                    credit_utilization_pct = excluded.credit_utilization_pct,
                    credit_wow_delta_pct = excluded.credit_wow_delta_pct,
                    seat_utilization_pct = excluded.seat_utilization_pct,
                    agent_adoption_pct = excluded.agent_adoption_pct,
                    exec_sponsor_active = excluded.exec_sponsor_active,
                    expansion_ready = excluded.expansion_ready,
                    churn_risk_flag = excluded.churn_risk_flag,
                    primary_driver = excluded.primary_driver,
                    explanation = excluded.explanation,
                    computed_at = excluded.computed_at
                """,
                {
                    "account_id": row["account_id"],
                    "score_date": score_date,
                    "adoption_score": row["adoption_score"],
                    "credit_score": row["credit_score"],
                    "coverage_score": row["coverage_score"],
                    "call_signal_score": row["call_signal_score"],
                    "health_score": row["health_score"],
                    "health_tier": row["health_tier"],
                    "credit_utilization_pct": row["credit_utilization_pct"],
                    "credit_wow_delta_pct": row["credit_wow_delta_pct"],
                    "seat_utilization_pct": row["seat_utilization_pct"],
                    "agent_adoption_pct": row["agent_adoption_pct"],
                    "exec_sponsor_active": int(row["exec_sponsor_active"]),
                    "expansion_ready": int(row["expansion_ready"]),
                    "churn_risk_flag": int(row["churn_risk_flag"]),
                    "primary_driver": primary_driver,
                    "explanation": json.dumps(explanation),
                    "computed_at": now_iso,
                },
            )
            tier_counts[row["health_tier"]] += 1
            expansion_count += int(row["expansion_ready"])
            churn_risk_count += int(row["churn_risk_flag"])

        conn.commit()
        dq_summary = run_data_quality_checks(conn, run_id=run_id)
        stats = {
            "models_applied": applied_models,
            "accounts_scored": len(mart_rows),
            "tiers": tier_counts,
            "expansion_ready": expansion_count,
            "churn_risk_flagged": churn_risk_count,
            "data_quality_passed": dq_summary["passed"],
            "data_quality_total": dq_summary["total_checks"],
            "data_quality_critical_failures": dq_summary["critical_failures"],
        }
        finish_run(conn, run_id, status="succeeded", stats=stats)
        return {"run_id": run_id, **stats, "data_quality": dq_summary}
    except Exception as exc:
        finish_run(conn, run_id, status="failed", error=str(exc))
        raise
