"""Tests for SQL customer health scoring models and automated data quality gates."""

from __future__ import annotations

import sqlite3

from app.services.data_quality import run_data_quality_checks
from app.storage.repository import list_accounts_with_health


def test_sql_health_scores_formula_and_tiers(db_conn: sqlite3.Connection) -> None:
    accounts = list_accounts_with_health(db_conn)
    assert len(accounts) == 12

    tiers = {"healthy": 0, "watch": 0, "at_risk": 0}
    for acc in accounts:
        assert 0.0 <= acc["adoption_score"] <= 100.0
        assert 0.0 <= acc["credit_score"] <= 100.0
        assert 0.0 <= acc["coverage_score"] <= 100.0
        assert 0.0 <= acc["call_signal_score"] <= 100.0
        expected = round(
            acc["adoption_score"] * 0.30
            + acc["credit_score"] * 0.30
            + acc["coverage_score"] * 0.20
            + acc["call_signal_score"] * 0.20,
            2,
        )
        assert abs(acc["health_score"] - expected) <= 0.05
        tiers[acc["health_tier"]] += 1

    assert tiers["healthy"] >= 4
    assert tiers["watch"] >= 3
    assert tiers["at_risk"] >= 3

    by_id = {a["id"]: a for a in accounts}
    # Vertex Cloud Systems: high credit burn + positive WoW + expansion QBR
    assert by_id["ACC-001"]["health_tier"] == "healthy"
    assert by_id["ACC-001"]["expansion_ready"] is True
    assert by_id["ACC-001"]["churn_risk_flag"] is False

    # Northstar Logistics & SignalForge Security: sharp credit drop + P1 tickets + escalation call
    assert by_id["ACC-003"]["health_tier"] == "at_risk"
    assert by_id["ACC-003"]["churn_risk_flag"] is True
    assert by_id["ACC-008"]["health_tier"] == "at_risk"
    assert by_id["ACC-008"]["churn_risk_flag"] is True

    # Cobalt Financial & Meridian Freight lack active exec sponsors
    assert by_id["ACC-004"]["exec_sponsor_active"] is False
    assert by_id["ACC-007"]["exec_sponsor_active"] is False


def test_data_quality_gates_pass_on_clean_pipeline(db_conn: sqlite3.Connection) -> None:
    dq = run_data_quality_checks(db_conn)
    assert dq["status"] == "passing"
    assert dq["critical_failures"] == 0
    assert dq["total_checks"] == 7
    checks_by_name = {c["check_name"]: c for c in dq["checks"]}
    assert checks_by_name["health_score_completeness"]["passed"] is True
    assert checks_by_name["score_bounds_0_to_100"]["passed"] is True
    assert checks_by_name["weighted_formula_reconciliation"]["passed"] is True
    assert checks_by_name["usage_telemetry_presence"]["passed"] is True
    assert checks_by_name["contract_baseline_invariants"]["passed"] is True
    assert checks_by_name["active_owner_referential_integrity"]["passed"] is True
    # Warning check accurately flags Cobalt Financial (enterprise without active exec sponsor)
    assert checks_by_name["enterprise_exec_sponsor_hygiene"]["severity"] == "warning"
    assert checks_by_name["enterprise_exec_sponsor_hygiene"]["passed"] is False


def test_data_quality_catches_formula_drift_and_missing_scores(db_conn: sqlite3.Connection) -> None:
    # Tamper with stored health_score to create formula drift
    db_conn.execute("UPDATE health_scores SET health_score = 12.0 WHERE account_id = 'ACC-001'")
    # Delete one health_score row to violate completeness
    db_conn.execute("DELETE FROM health_scores WHERE account_id = 'ACC-012'")
    db_conn.commit()

    dq = run_data_quality_checks(db_conn)
    assert dq["status"] == "failing"
    assert dq["critical_failures"] >= 2
    by_name = {c["check_name"]: c for c in dq["checks"]}
    assert by_name["weighted_formula_reconciliation"]["passed"] is False
    assert by_name["health_score_completeness"]["passed"] is False


def test_data_quality_catches_missing_telemetry_and_inactive_owner(db_conn: sqlite3.Connection) -> None:
    # Delete usage snapshots for one account & deactivate an assigned CSM
    db_conn.execute("DELETE FROM usage_snapshots WHERE account_id = 'ACC-011'")
    db_conn.execute("UPDATE team_members SET active = 0 WHERE id = 'csm_04'")
    db_conn.commit()

    dq = run_data_quality_checks(db_conn)
    assert dq["status"] == "failing"
    by_name = {c["check_name"]: c for c in dq["checks"]}
    assert by_name["usage_telemetry_presence"]["passed"] is False
    assert by_name["active_owner_referential_integrity"]["passed"] is False
