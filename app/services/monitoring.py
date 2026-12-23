"""Non-blocking outbound API call recorder and observability summary.

Buffers call shapes in memory during a request and flushes them after the request
connection closes so monitoring never blocks or contends with an open SQLite transaction.
"""

from collections import deque
import json
import math
import sqlite3
import threading
from typing import Any

from app.storage.db import connect
from app.storage.repository import utcnow_iso


class ApiCallRecorder:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._queue: deque[dict[str, Any]] = deque()

    def __call__(self, event: dict[str, Any]) -> None:
        record = {
            "service": event.get("service", "hubspot"),
            "method": event["method"],
            "path": event["path"],
            "status_code": event.get("status_code"),
            "latency_ms": event.get("latency_ms"),
            "attempt": int(event.get("attempt", 1)),
            "error": event.get("error"),
            "created_at": utcnow_iso(),
        }
        with self._lock:
            self._queue.append(record)

    def flush(self) -> int:
        with self._lock:
            if not self._queue:
                return 0
            batch = list(self._queue)
            self._queue.clear()

        conn = connect(self._db_path)
        try:
            conn.executemany(
                """
                INSERT INTO api_calls (service, method, path, status_code, latency_ms, attempt, error, created_at)
                VALUES (:service, :method, :path, :status_code, :latency_ms, :attempt, :error, :created_at)
                """,
                batch,
            )
            conn.commit()
            return len(batch)
        finally:
            conn.close()


def api_call_recorder(db_path: str) -> ApiCallRecorder:
    return ApiCallRecorder(db_path)


def _percentile(values: list[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * pct) - 1))
    return float(ordered[idx])


def get_monitoring_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    api_rows = conn.execute("SELECT * FROM api_calls ORDER BY id DESC").fetchall()
    by_endpoint: dict[str, list[dict[str, Any]]] = {}
    for row in api_rows:
        key = f"{row['method']} {row['path']}"
        by_endpoint.setdefault(key, []).append(dict(row))

    hubspot_endpoints = []
    for key, calls in sorted(by_endpoint.items()):
        latencies = [c["latency_ms"] for c in calls if c["latency_ms"] is not None]
        errors = sum(1 for c in calls if c["error"] or (c["status_code"] is not None and c["status_code"] >= 400))
        retries = sum(1 for c in calls if c["attempt"] > 1)
        hubspot_endpoints.append(
            {
                "endpoint": key,
                "calls": len(calls),
                "errors": errors,
                "retries": retries,
                "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
                "p95_latency_ms": _percentile(latencies, 0.95),
            }
        )

    claude_row = conn.execute(
        """
        SELECT
            COUNT(*) AS calls_analyzed,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            ROUND(COALESCE(SUM(cost_usd), 0.0), 6) AS total_cost_usd,
            ROUND(AVG(latency_ms), 1) AS avg_latency_ms
        FROM call_transcripts
        WHERE status = 'analyzed'
        """
    ).fetchone()

    webhooks_total = conn.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]
    action_counts = {
        r["status"]: r["cnt"]
        for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM crm_actions GROUP BY status").fetchall()
    }
    runs = []
    for r in conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 15").fetchall():
        d = dict(r)
        d["stats"] = json.loads(d["stats"]) if d.get("stats") else {}
        runs.append(d)

    latest_dq_run = conn.execute("SELECT MAX(run_id) FROM data_quality_checks").fetchone()[0]
    dq_checks = []
    if latest_dq_run is not None:
        dq_checks = [
            dict(r)
            for r in conn.execute(
                "SELECT check_name, severity, passed, metric_value, detail, checked_at "
                "FROM data_quality_checks WHERE run_id = ? ORDER BY id",
                (latest_dq_run,),
            ).fetchall()
        ]
        for c in dq_checks:
            c["passed"] = bool(c["passed"])

    dq_passed = sum(1 for c in dq_checks if c["passed"])
    dq_critical_failures = sum(1 for c in dq_checks if not c["passed"] and c["severity"] == "critical")

    return {
        "hubspot": {
            "total_calls": len(api_rows),
            "endpoints": hubspot_endpoints,
        },
        "claude": dict(claude_row) if claude_row else {},
        "webhooks": {"unique_events_processed": webhooks_total},
        "crm_actions": action_counts,
        "data_quality": {
            "latest_run_id": latest_dq_run,
            "total_checks": len(dq_checks),
            "passed": dq_passed,
            "critical_failures": dq_critical_failures,
            "status": "passing" if dq_critical_failures == 0 and len(dq_checks) > 0 else "failing_or_unrun",
            "checks": dq_checks,
        },
        "recent_runs": runs,
    }
