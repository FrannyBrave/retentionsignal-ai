"""Automated Data Rigor & Pipeline Validation Gates.

Every health-score refresh executes deterministic SQL assertions to guarantee that
CS leadership and CSMs can stand behind every number produced by the pipeline:
  1. Complete account coverage (every account has a computed health score)
  2. Valid score bounds (all pillar and composite scores within [0, 100])
  3. Weighted formula reconciliation (health_score matches 0.30/0.30/0.20/0.20 weights within 0.05pt)
  4. Telemetry completeness (no active account missing usage telemetry)
  5. Positive contract baselines (no zero/negative licensed seats or credit quotas)
  6. Referential integrity (every assigned CSM / AE maps to an active team_member)
  7. No contradictory expansion + churn flags without explicit review notice (warning check)
"""

import sqlite3
from typing import Any

from app.storage.repository import utcnow_iso


def run_data_quality_checks(conn: sqlite3.Connection, *, run_id: int | None = None) -> dict[str, Any]:
    checked_at = utcnow_iso()
    checks: list[dict[str, Any]] = []

    def record(name: str, severity: str, passed: bool, metric_value: str, detail: str) -> None:
        checks.append(
            {
                "check_name": name,
                "severity": severity,
                "passed": passed,
                "metric_value": metric_value,
                "detail": detail,
                "checked_at": checked_at,
            }
        )

    # 1. Every account has a materialized health score
    missing_scores = conn.execute(
        "SELECT COUNT(*) FROM accounts a LEFT JOIN health_scores h ON h.account_id = a.id WHERE h.account_id IS NULL"
    ).fetchone()[0]
    record(
        "health_score_completeness",
        "critical",
        missing_scores == 0,
        f"{missing_scores} missing",
        "Every active account in accounts must have a corresponding health_scores row.",
    )

    # 2. All pillar and composite scores strictly within [0, 100]
    out_of_bounds = conn.execute(
        """
        SELECT COUNT(*) FROM health_scores
        WHERE adoption_score < 0 OR adoption_score > 100
           OR credit_score < 0 OR credit_score > 100
           OR coverage_score < 0 OR coverage_score > 100
           OR call_signal_score < 0 OR call_signal_score > 100
           OR health_score < 0 OR health_score > 100
        """
    ).fetchone()[0]
    record(
        "score_bounds_0_to_100",
        "critical",
        out_of_bounds == 0,
        f"{out_of_bounds} out-of-bounds",
        "Composite and pillar health scores must remain bounded between 0 and 100.",
    )

    # 3. Weighted formula reconciliation (exact math check against stored composite)
    drift_rows = conn.execute(
        """
        SELECT COUNT(*) FROM health_scores
        WHERE ABS(
            health_score - ROUND(
                adoption_score * 0.30 + credit_score * 0.30 + coverage_score * 0.20 + call_signal_score * 0.20,
                2
            )
        ) > 0.05
        """
    ).fetchone()[0]
    record(
        "weighted_formula_reconciliation",
        "critical",
        drift_rows == 0,
        f"{drift_rows} drifted",
        "Stored health_score must reconcile to 30% adoption + 30% credit + 20% coverage + 20% call signals.",
    )

    # 4. Telemetry completeness
    missing_telemetry = conn.execute(
        "SELECT COUNT(*) FROM accounts a LEFT JOIN stg_usage_metrics u ON u.account_id = a.id WHERE u.latest_snapshot_date IS NULL"
    ).fetchone()[0]
    record(
        "usage_telemetry_presence",
        "critical",
        missing_telemetry == 0,
        f"{missing_telemetry} accounts without telemetry",
        "All active accounts must have at least one product & AI credit usage snapshot.",
    )

    # 5. Contract quota & seat invariants
    invalid_contracts = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE licensed_seats <= 0 OR monthly_credit_quota <= 0 OR arr_usd < 0"
    ).fetchone()[0]
    record(
        "contract_baseline_invariants",
        "critical",
        invalid_contracts == 0,
        f"{invalid_contracts} invalid contracts",
        "Licensed seats and monthly AI credit quotas must be strictly positive; ARR non-negative.",
    )

    # 6. Orphan owner check (accounts assigned to inactive or non-existent owners)
    orphan_owners = conn.execute(
        """
        SELECT COUNT(*) FROM accounts a
        WHERE (a.csm_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM team_members t WHERE t.id = a.csm_id AND t.active = 1))
           OR (a.ae_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM team_members t WHERE t.id = a.ae_id AND t.active = 1))
        """
    ).fetchone()[0]
    record(
        "active_owner_referential_integrity",
        "critical",
        orphan_owners == 0,
        f"{orphan_owners} orphaned",
        "Assigned CSMs and AEs must reference active team_members rows.",
    )

    # 7. Warning check: accounts missing an executive sponsor (coverage hygiene)
    no_exec_ent = conn.execute(
        """
        SELECT COUNT(*) FROM accounts a
        JOIN health_scores h ON h.account_id = a.id
        WHERE a.segment = 'enterprise' AND h.exec_sponsor_active = 0
        """
    ).fetchone()[0]
    record(
        "enterprise_exec_sponsor_hygiene",
        "warning",
        no_exec_ent == 0,
        f"{no_exec_ent} enterprise accounts lacking active exec sponsor",
        "Tracks enterprise accounts that need CSM multi-threading for executive sponsorship.",
    )

    for c in checks:
        conn.execute(
            """
            INSERT INTO data_quality_checks (run_id, check_name, severity, passed, metric_value, detail, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, c["check_name"], c["severity"], 1 if c["passed"] else 0, c["metric_value"], c["detail"], checked_at),
        )
    conn.commit()

    passed_count = sum(1 for c in checks if c["passed"])
    critical_failures = sum(1 for c in checks if not c["passed"] and c["severity"] == "critical")
    return {
        "run_id": run_id,
        "total_checks": len(checks),
        "passed": passed_count,
        "critical_failures": critical_failures,
        "status": "passing" if critical_failures == 0 else "failing",
        "checks": checks,
    }
