"""Deterministic Post-Sales Workflow Routing Engine.

Evaluates every scored account and emits concrete, explainable CS & expansion actions:
  1. Expansion Routing: expansion_ready=True -> route to segment Expansion AE (HubSpot deal + AE task + company property sync)
  2. Churn Escalation: churn_risk_flag=True -> high-priority CSM save playbook task + CS health note
  3. Executive Coverage Gap: enterprise/mid_market account with exec_sponsor_active=False -> multi-threading task for CSM
  4. Health Property Sync: keep HubSpot custom CS health & AI credit properties current
"""

from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Any

from app.storage.repository import list_accounts_with_health, list_team_members


def _due_iso(days: int) -> str:
    dt = datetime.now(timezone.utc) + timedelta(days=days)
    return dt.replace(hour=17, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")


def _select_expansion_ae(account: dict[str, Any], aes: list[dict[str, Any]]) -> dict[str, Any] | None:
    if account.get("ae_id"):
        for ae in aes:
            if ae["id"] == account["ae_id"]:
                return ae
    for ae in aes:
        if ae["segment"] in (account["segment"], "all"):
            return ae
    return aes[0] if aes else None


def evaluate_post_sales_routes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    accounts = list_accounts_with_health(conn)
    aes = list_team_members(conn, role="ae")
    routed: list[dict[str, Any]] = []

    for acc in accounts:
        if acc.get("health_score") is None:
            continue

        # 1. Expansion-ready routing to Expansion AE
        if acc.get("expansion_ready"):
            ae = _select_expansion_ae(acc, aes)
            est_expansion_usd = max(15_000, round(int(acc["arr_usd"]) * 0.30, -3))
            routed.append(
                {
                    "route": "expansion_routing",
                    "account_id": acc["id"],
                    "account_name": acc["name"],
                    "priority": "HIGH",
                    "due_date": _due_iso(3),
                    "owner_role": "ae",
                    "owner_id": ae["id"] if ae else None,
                    "owner_name": ae["name"] if ae else "Unassigned AE",
                    "hubspot_owner_id": ae["hubspot_owner_id"] if ae else None,
                    "estimated_expansion_usd": int(est_expansion_usd),
                    "reason": (
                        f"Health {acc['health_score']}/100, AI credit burn {acc['credit_utilization_pct']}% "
                        f"({acc['credit_wow_delta_pct']:+.1f}% WoW), seat utilization {acc['seat_utilization_pct']}%. "
                        f"Routed to {ae['name'] if ae else 'Expansion AE'} for upsell/credit-tier expansion."
                    ),
                }
            )

        # 2. Churn risk escalation to CSM
        if acc.get("churn_risk_flag"):
            routed.append(
                {
                    "route": "churn_escalation",
                    "account_id": acc["id"],
                    "account_name": acc["name"],
                    "priority": "HIGH",
                    "due_date": _due_iso(1),
                    "owner_role": "csm",
                    "owner_id": acc.get("csm_id"),
                    "owner_name": acc.get("csm_name") or "Unassigned CSM",
                    "hubspot_owner_id": acc.get("csm_hubspot_owner_id"),
                    "estimated_expansion_usd": None,
                    "reason": (
                        f"At-risk alert ({acc['health_tier']}, score {acc['health_score']}/100, "
                        f"AI credit delta {acc['credit_wow_delta_pct']:+.1f}% WoW, driver={acc['primary_driver']}). "
                        f"Trigger 24h CSM save plan and leadership visibility."
                    ),
                }
            )

        # 3. Executive sponsor gap for Enterprise & Mid-Market accounts
        if acc["segment"] in ("enterprise", "mid_market") and not acc.get("exec_sponsor_active"):
            routed.append(
                {
                    "route": "exec_coverage",
                    "account_id": acc["id"],
                    "account_name": acc["name"],
                    "priority": "MEDIUM",
                    "due_date": _due_iso(5),
                    "owner_role": "csm",
                    "owner_id": acc.get("csm_id"),
                    "owner_name": acc.get("csm_name") or "Unassigned CSM",
                    "hubspot_owner_id": acc.get("csm_hubspot_owner_id"),
                    "estimated_expansion_usd": None,
                    "reason": (
                        f"{acc['segment'].replace('_', ' ').title()} account (${acc['arr_usd']:,} ARR) lacks an "
                        f"actively engaged executive sponsor. Multi-thread prior to {acc['renewal_date']} renewal."
                    ),
                }
            )

    return routed
