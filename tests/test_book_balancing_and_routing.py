"""Tests for CSM book balancing, renewal-proximity freeze, and post-sales routing."""

from __future__ import annotations

from datetime import date
import sqlite3

from app.services.book_balancing import compute_book_balance_plan
from app.services.routing import evaluate_post_sales_routes


def test_book_balancing_assigns_unowned_and_reduces_spread(db_conn: sqlite3.Connection) -> None:
    plan = compute_book_balance_plan(db_conn, today=date(2026, 12, 23))

    assert plan["before_spread_pct"] > plan["after_spread_pct"]
    before_by_csm = {b["csm_id"]: b for b in plan["before_books"]}
    after_by_csm = {b["csm_id"]: b for b in plan["after_books"]}

    # Elena Vance (csm_01) starts overloaded (>90%) and ends <=90%
    assert before_by_csm["csm_01"]["overloaded"] is True
    assert after_by_csm["csm_01"]["overloaded"] is False

    # ACC-009 (unassigned) receives an assign_unowned proposal
    unowned_proposals = [p for p in plan["proposals"] if p["action"] == "assign_unowned"]
    assert any(p["account_id"] == "ACC-009" for p in unowned_proposals)

    # Rebalance transfers move accounts off csm_01 to segment-compatible csm_02 or csm_04
    transfers = [p for p in plan["proposals"] if p["action"] == "rebalance_transfer"]
    assert len(transfers) >= 1
    assert all(p["from_csm_id"] == "csm_01" for p in transfers)


def test_book_balancing_respects_30_day_renewal_freeze(db_conn: sqlite3.Connection) -> None:
    # ACC-003 renews 2027-01-12 (20 days after 2026-12-23) and belongs to overloaded csm_01.
    # It MUST NOT be transferred during rebalancing.
    plan = compute_book_balance_plan(db_conn, today=date(2026, 12, 23))
    moved_ids = {p["account_id"] for p in plan["proposals"]}
    assert "ACC-003" not in moved_ids


def test_post_sales_routing_emits_expansion_churn_and_exec_coverage(db_conn: sqlite3.Connection) -> None:
    routes = evaluate_post_sales_routes(db_conn)
    by_route: dict[str, list[dict]] = {}
    for r in routes:
        by_route.setdefault(r["route"], []).append(r)

    # Expansion routing assigns Expansion AEs with 30% ARR upsell estimate
    assert len(by_route["expansion_routing"]) == 4
    for r in by_route["expansion_routing"]:
        assert r["owner_role"] == "ae"
        assert r["priority"] == "HIGH"
        assert r["estimated_expansion_usd"] >= 15_000

    # Churn escalations include Northstar, SignalForge, Brightline
    churn_accounts = {r["account_id"] for r in by_route["churn_escalation"]}
    assert {"ACC-003", "ACC-008", "ACC-012"}.issubset(churn_accounts)

    # Executive coverage gaps fire for Enterprise & Mid-Market accounts without active exec sponsor
    exec_gap_accounts = {r["account_id"] for r in by_route["exec_coverage"]}
    assert exec_gap_accounts == {"ACC-004", "ACC-007"}
