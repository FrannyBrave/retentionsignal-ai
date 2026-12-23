"""Build the read-only DEMO_MODE SQL snapshot (`data/demo/demo_snapshot.sql`).

Runs the complete offline post-sales pipeline with zero external API calls:
  1. Load synthetic team members, accounts, usage snapshots, contacts, and call transcripts
  2. Run DeterministicCallAnalyzer ($0.00 offline structured extraction)
  3. Materialize SQL Customer Health Scores + automated data quality assertions
  4. Plan human-in-the-loop HubSpot CRM actions (health sync, expansion deals, save playbooks, book rebalance)
  5. Record representative synthetic HubSpot telemetry & webhook history for Monitoring view
  6. Export deterministic SQL dump to `data/demo/demo_snapshot.sql`
"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.integrations.claude.call_analyzer import DeterministicCallAnalyzer  # noqa: E402
from app.services.book_balancing import compute_book_balance_plan  # noqa: E402
from app.services.call_service import analyze_pending_calls  # noqa: E402
from app.services.crm_sync_service import plan_crm_actions, review_crm_action  # noqa: E402
from app.services.datasets import ingest_synthetic_dataset  # noqa: E402
from app.services.health_scoring import recompute_health_scores  # noqa: E402
from app.storage.db import connect, init_db  # noqa: E402
from app.storage.repository import save_webhook_event, utcnow_iso  # noqa: E402


def build_snapshot(output_path: Path | None = None) -> Path:
    target = output_path or (REPO_ROOT / "data" / "demo" / "demo_snapshot.sql")
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "demo_build.db")
        conn = connect(db_path)
        try:
            init_db(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
            ingest = ingest_synthetic_dataset(conn, data_dir=REPO_ROOT / "data" / "synthetic")
            calls = analyze_pending_calls(
                conn,
                analyzer=DeterministicCallAnalyzer(),
                recompute_health=False,
            )
            health = recompute_health_scores(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
            plan = plan_crm_actions(conn, include_health_sync=True, include_rebalance=True)
            rebalance = compute_book_balance_plan(conn)

            # Demonstrate realistic human-in-the-loop review states in the snapshot
            actions = conn.execute("SELECT id, route, action_type FROM crm_actions ORDER BY id ASC").fetchall()
            if len(actions) >= 2:
                review_crm_action(
                    conn,
                    int(actions[0]["id"]),
                    decision="approved",
                    reviewed_by="jordan.ellis@retentionsignal.example",
                    review_note="Approved during weekly CS ops review.",
                )
                # Mark first action as succeeded (simulating a previously executed health sync)
                conn.execute(
                    """
                    UPDATE crm_actions
                    SET status = 'succeeded', attempts = 1, hubspot_object_id = '100001001',
                        executed_at = ?
                    WHERE id = ?
                    """,
                    (utcnow_iso(), int(actions[0]["id"])),
                )
                review_crm_action(
                    conn,
                    int(actions[1]["id"]),
                    decision="approved",
                    reviewed_by="jordan.ellis@retentionsignal.example",
                    review_note="Queued for next HubSpot sync batch.",
                )

            # Seed realistic synthetic HubSpot & webhook telemetry for Monitoring view
            now = utcnow_iso()
            sample_api_calls = [
                ("hubspot", "GET", "/crm/objects/2026-09/companies", 200, 118, 1, None, now),
                ("hubspot", "GET", "/crm/objects/2026-09/companies", 200, 142, 1, None, now),
                ("hubspot", "POST", "/crm/objects/2026-09/companies/search", 200, 165, 1, None, now),
                ("hubspot", "PATCH", "/crm/objects/2026-09/companies/{id}", 200, 189, 1, None, now),
                ("hubspot", "PATCH", "/crm/objects/2026-09/companies/{id}", 429, 95, 1, None, now),
                ("hubspot", "PATCH", "/crm/objects/2026-09/companies/{id}", 200, 154, 2, None, now),
            ]
            conn.executemany(
                """
                INSERT INTO api_calls (service, method, path, status_code, latency_ms, attempt, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sample_api_calls,
            )
            save_webhook_event(
                conn,
                "evt_demo_telemetry_001",
                "telemetry",
                {"status": "processed", "account_id": "ACC-001", "snapshot_date": "2026-12-22", "credits_consumed": 244000},
            )
            save_webhook_event(
                conn,
                "evt_demo_call_001",
                "calls",
                {"status": "processed", "call_id": "CALL-001", "account_id": "ACC-001", "call_status": "analyzed"},
            )
            conn.commit()

            # Dump tables & data (views are re-applied cleanly by init_db from sql/models/*.sql)
            dump_lines = [
                line
                for line in conn.iterdump()
                if not line.lstrip().upper().startswith("CREATE VIEW ")
            ]
            target.write_text("\n".join(dump_lines) + "\n", encoding="utf-8")

            print(
                f"Demo snapshot written to {target}\n"
                f"  Accounts: {ingest['accounts']} | Snapshots: {ingest['usage_snapshots']} | "
                f"Contacts: {ingest['contacts']} | Calls analyzed: {calls['analyzed_count']}\n"
                f"  Tiers: {health['tiers']} | Expansion-ready: {health['expansion_ready']} | "
                f"Churn-risk: {health['churn_risk_flagged']}\n"
                f"  Data Quality: {health['data_quality_passed']}/{health['data_quality_total']} passed "
                f"(critical failures={health['data_quality_critical_failures']})\n"
                f"  Book Rebalance Proposals: {len(rebalance['proposals'])} "
                f"(spread {rebalance['before_spread_pct']}% -> {rebalance['after_spread_pct']}%)\n"
                f"  Staged CRM Actions: {plan['created_count']}"
            )
        finally:
            conn.close()
    return target


if __name__ == "__main__":
    build_snapshot()
