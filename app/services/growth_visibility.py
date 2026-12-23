"""CS Leadership Growth & Usage Visibility Analytics.

Combines product ownership, seat & AI credit utilization, executive contact coverage,
and Claude-extracted call analytics (product pitches & executive engagement) into one
executive view for CS and Sales leadership.
"""

from collections import Counter
import json
import sqlite3
from typing import Any

from app.storage.repository import list_accounts_with_health


def get_growth_visibility_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    accounts = list_accounts_with_health(conn)
    total_arr = sum(int(a["arr_usd"]) for a in accounts)
    healthy_arr = sum(int(a["arr_usd"]) for a in accounts if a.get("health_tier") == "healthy")
    watch_arr = sum(int(a["arr_usd"]) for a in accounts if a.get("health_tier") == "watch")
    at_risk_arr = sum(int(a["arr_usd"]) for a in accounts if a.get("health_tier") == "at_risk")
    expansion_arr = sum(int(a["arr_usd"]) for a in accounts if a.get("expansion_ready"))

    product_ownership = Counter()
    for a in accounts:
        for prod in a.get("products_owned", []):
            product_ownership[prod] += 1

    insights = conn.execute(
        """
        SELECT ci.*, a.name AS account_name, a.arr_usd, a.segment, ct.call_date, ct.call_type
        FROM call_insights ci
        JOIN accounts a ON a.id = ci.account_id
        JOIN call_transcripts ct ON ct.id = ci.call_id
        ORDER BY ct.call_date DESC
        """
    ).fetchall()

    product_pitches = Counter()
    exec_engaged_accounts: set[str] = set()
    expansion_opportunities: list[dict[str, Any]] = []
    recent_exec_calls: list[dict[str, Any]] = []

    for row in insights:
        pitches = json.loads(row["products_pitched"]) if row["products_pitched"] else []
        triggers = json.loads(row["expansion_triggers"]) if row["expansion_triggers"] else []
        for p in pitches:
            product_pitches[p] += 1
        if row["exec_engaged"]:
            exec_engaged_accounts.add(row["account_id"])
            recent_exec_calls.append(
                {
                    "account_id": row["account_id"],
                    "account_name": row["account_name"],
                    "arr_usd": row["arr_usd"],
                    "call_date": row["call_date"],
                    "call_type": row["call_type"],
                    "exec_participant": row["exec_participant"],
                    "sentiment_label": row["sentiment_label"],
                    "products_pitched": pitches,
                    "summary": row["summary"],
                }
            )
        if triggers:
            expansion_opportunities.append(
                {
                    "account_id": row["account_id"],
                    "account_name": row["account_name"],
                    "segment": row["segment"],
                    "arr_usd": row["arr_usd"],
                    "call_date": row["call_date"],
                    "products_pitched": pitches,
                    "triggers": triggers,
                }
            )

    scored = [a for a in accounts if a.get("health_score") is not None]
    avg_health = round(sum(float(a["health_score"]) for a in scored) / len(scored), 1) if scored else 0.0
    avg_credit_util = round(sum(float(a["credit_utilization_pct"]) for a in scored) / len(scored), 1) if scored else 0.0
    exec_sponsor_coverage_pct = (
        round(100.0 * sum(1 for a in scored if a.get("exec_sponsor_active")) / len(scored), 1) if scored else 0.0
    )

    return {
        "portfolio": {
            "total_accounts": len(accounts),
            "total_arr_usd": total_arr,
            "healthy_arr_usd": healthy_arr,
            "watch_arr_usd": watch_arr,
            "at_risk_arr_usd": at_risk_arr,
            "expansion_ready_arr_usd": expansion_arr,
            "estimated_expansion_pipeline_usd": int(round(expansion_arr * 0.30, -3)),
            "avg_health_score": avg_health,
            "avg_credit_utilization_pct": avg_credit_util,
            "exec_sponsor_coverage_pct": exec_sponsor_coverage_pct,
            "accounts_with_exec_call_engagement": len(exec_engaged_accounts),
        },
        "product_ownership_counts": dict(product_ownership.most_common()),
        "product_pitches_on_calls": dict(product_pitches.most_common()),
        "expansion_ready_accounts": [
            {
                "account_id": a["id"],
                "name": a["name"],
                "segment": a["segment"],
                "arr_usd": a["arr_usd"],
                "health_score": a["health_score"],
                "credit_utilization_pct": a["credit_utilization_pct"],
                "credit_wow_delta_pct": a["credit_wow_delta_pct"],
                "csm_name": a.get("csm_name"),
                "ae_name": a.get("ae_name"),
            }
            for a in scored
            if a.get("expansion_ready")
        ],
        "call_expansion_opportunities": expansion_opportunities,
        "recent_executive_calls": recent_exec_calls,
    }
