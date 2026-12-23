"""Concurrent HMAC-SHA256 Webhook Load & Idempotency Benchmark.

Verifies under concurrency that:
  1. Valid signed webhooks succeed with HTTP 200 and zero 5xx errors
  2. Invalid HMAC signatures are rejected with HTTP 401 (100% enforcement)
  3. Concurrent duplicate `event_id` redeliveries are handled atomically (exact unique row count)
  4. P95 latency and throughput stay within production quality gates

Example (used in CI):
    python scripts/load_test_webhooks.py --in-process --total-requests 200 \
        --concurrency 25 --duplicate-ratio 0.25 --invalid-sig-ratio 0.10 --check-gates
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile
import time
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.api.security import sign  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.datasets import ingest_synthetic_dataset  # noqa: E402
from app.storage.db import connect, init_db  # noqa: E402


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * pct) - 1))
    return ordered[idx]


def _build_workload(
    *,
    total_requests: int,
    duplicate_ratio: float,
    invalid_sig_ratio: float,
    secret: str,
    account_ids: list[str],
) -> tuple[list[dict[str, Any]], int, int]:
    rng = random.Random(42)
    invalid_count = int(round(total_requests * invalid_sig_ratio))
    valid_total = total_requests - invalid_count
    duplicate_count = int(round(valid_total * duplicate_ratio))
    unique_valid_count = max(1, valid_total - duplicate_count)

    ts = str(int(time.time()))
    unique_payloads: list[tuple[str, bytes, str]] = []
    for i in range(unique_valid_count):
        acc_id = account_ids[i % len(account_ids)]
        event_id = f"load_evt_{i:05d}"
        body = json.dumps(
            {
                "event_id": event_id,
                "account_id": acc_id,
                "snapshot_date": "2026-12-23",
                "active_seats": 40 + (i % 15),
                "agent_runs": 5000 + i * 10,
                "agent_features_used": 7,
                "agent_features_total": 10,
                "credits_consumed": 90000 + i * 25,
                "open_p1_tickets": 0,
                "nps_score": 55,
                "recompute_health": False,
            }
        ).encode("utf-8")
        sig = sign(secret, ts, body)
        unique_payloads.append((event_id, body, sig))

    requests: list[dict[str, Any]] = []
    # Unique valid events
    for event_id, body, sig in unique_payloads:
        requests.append(
            {
                "kind": "valid_unique",
                "event_id": event_id,
                "body": body,
                "headers": {
                    "Content-Type": "application/json",
                    "X-RetentionSignal-Timestamp": ts,
                    "X-RetentionSignal-Signature": sig,
                },
            }
        )
    # Duplicate redeliveries of already-generated valid events
    for i in range(duplicate_count):
        event_id, body, sig = unique_payloads[i % len(unique_payloads)]
        requests.append(
            {
                "kind": "valid_duplicate",
                "event_id": event_id,
                "body": body,
                "headers": {
                    "Content-Type": "application/json",
                    "X-RetentionSignal-Timestamp": ts,
                    "X-RetentionSignal-Signature": sig,
                },
            }
        )
    # Invalid HMAC signature requests
    for i in range(invalid_count):
        body = json.dumps(
            {
                "event_id": f"bad_sig_evt_{i:05d}",
                "account_id": account_ids[0],
                "snapshot_date": "2026-12-23",
                "active_seats": 10,
                "agent_runs": 100,
                "agent_features_used": 3,
                "agent_features_total": 10,
                "credits_consumed": 1000,
            }
        ).encode("utf-8")
        requests.append(
            {
                "kind": "invalid_sig",
                "event_id": f"bad_sig_evt_{i:05d}",
                "body": body,
                "headers": {
                    "Content-Type": "application/json",
                    "X-RetentionSignal-Timestamp": ts,
                    "X-RetentionSignal-Signature": "sha256=" + ("0" * 64),
                },
            }
        )

    rng.shuffle(requests)
    return requests, unique_valid_count, invalid_count


async def run_load_test(args: argparse.Namespace) -> dict[str, Any]:
    secret = args.secret
    tmpdir_obj = tempfile.TemporaryDirectory() if args.in_process else None
    db_path: str | None = None

    try:
        if args.in_process:
            assert tmpdir_obj is not None
            db_path = str(Path(tmpdir_obj.name) / "load_test.db")
            os.environ["DATABASE_PATH"] = db_path
            os.environ["WEBHOOK_SECRET"] = secret
            os.environ["DEMO_MODE"] = "false"
            os.environ["ADMIN_API_KEY"] = "load-test-admin"
            get_settings.cache_clear()

            conn = connect(db_path)
            try:
                init_db(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
                ingest_synthetic_dataset(conn, data_dir=REPO_ROOT / "data" / "synthetic")
                account_ids = [r["id"] for r in conn.execute("SELECT id FROM accounts ORDER BY id").fetchall()]
            finally:
                conn.close()

            app = create_app()
            transport = httpx.ASGITransport(app=app)
            base_url = "http://testserver"
        else:
            account_ids = [f"ACC-{i:03d}" for i in range(1, 13)]
            transport = None
            base_url = args.url.rstrip("/")

        workload, expected_unique_valid, expected_invalid = _build_workload(
            total_requests=args.total_requests,
            duplicate_ratio=args.duplicate_ratio,
            invalid_sig_ratio=args.invalid_sig_ratio,
            secret=secret,
            account_ids=account_ids,
        )

        sem = asyncio.Semaphore(args.concurrency)
        latencies_ms: list[float] = []
        status_counts: dict[int, int] = {}
        duplicate_responses = 0
        invalid_rejected_401 = 0
        server_errors = 0

        async with httpx.AsyncClient(base_url=base_url, transport=transport, timeout=30.0) as client:
            async def send_one(item: dict[str, Any]) -> None:
                nonlocal duplicate_responses, invalid_rejected_401, server_errors
                async with sem:
                    started = time.perf_counter()
                    resp = await client.post(
                        "/webhooks/telemetry",
                        content=item["body"],
                        headers=item["headers"],
                    )
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    latencies_ms.append(elapsed_ms)
                    status_counts[resp.status_code] = status_counts.get(resp.status_code, 0) + 1
                    if resp.status_code >= 500:
                        server_errors += 1
                    elif item["kind"] == "invalid_sig" and resp.status_code == 401:
                        invalid_rejected_401 += 1
                    elif resp.status_code == 200:
                        data = resp.json()
                        if data.get("duplicate"):
                            duplicate_responses += 1

            wall_start = time.perf_counter()
            await asyncio.gather(*(send_one(item) for item in workload))
            wall_seconds = max(0.001, time.perf_counter() - wall_start)

        stored_unique_events: int | None = None
        if db_path is not None:
            conn = connect(db_path)
            try:
                stored_unique_events = conn.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]
            finally:
                conn.close()

        summary = {
            "mode": "in_process" if args.in_process else "http",
            "total_requests": args.total_requests,
            "concurrency": args.concurrency,
            "expected_unique_valid": expected_unique_valid,
            "expected_invalid_sig": expected_invalid,
            "status_counts": status_counts,
            "duplicate_responses": duplicate_responses,
            "invalid_rejected_401": invalid_rejected_401,
            "server_errors": server_errors,
            "stored_unique_events": stored_unique_events,
            "wall_seconds": round(wall_seconds, 3),
            "throughput_rps": round(args.total_requests / wall_seconds, 1),
            "p50_ms": round(_percentile(latencies_ms, 0.50), 2),
            "p95_ms": round(_percentile(latencies_ms, 0.95), 2),
            "p99_ms": round(_percentile(latencies_ms, 0.99), 2),
        }
        return summary
    finally:
        if tmpdir_obj is not None:
            tmpdir_obj.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description="Concurrent HMAC webhook load & idempotency benchmark.")
    parser.add_argument("--in-process", action="store_true", help="Run against in-process FastAPI ASGI app.")
    parser.add_argument("--url", default="http://localhost:8011", help="Target API base URL if not --in-process.")
    parser.add_argument("--secret", default="load-test-webhook-secret", help="HMAC webhook secret.")
    parser.add_argument("--total-requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=25)
    parser.add_argument("--duplicate-ratio", type=float, default=0.25)
    parser.add_argument("--invalid-sig-ratio", type=float, default=0.10)
    parser.add_argument("--check-gates", action="store_true", help="Fail with exit code 1 if any gate fails.")
    args = parser.parse_args()

    summary = asyncio.run(run_load_test(args))
    print(json.dumps(summary, indent=2))

    if args.check_gates:
        failures: list[str] = []
        if summary["server_errors"] != 0:
            failures.append(f"Expected 0 server errors, got {summary['server_errors']}")
        if summary["invalid_rejected_401"] != summary["expected_invalid_sig"]:
            failures.append(
                f"Expected {summary['expected_invalid_sig']} invalid signatures rejected with 401, "
                f"got {summary['invalid_rejected_401']}"
            )
        expected_200 = summary["total_requests"] - summary["expected_invalid_sig"]
        if summary["status_counts"].get(200, 0) != expected_200:
            failures.append(
                f"Expected {expected_200} HTTP 200 responses, got {summary['status_counts'].get(200, 0)}"
            )
        if summary["stored_unique_events"] is not None:
            if summary["stored_unique_events"] != summary["expected_unique_valid"]:
                failures.append(
                    f"Idempotency mismatch: stored {summary['stored_unique_events']} unique events, "
                    f"expected {summary['expected_unique_valid']}"
                )
        if summary["p95_ms"] > 500.0:
            failures.append(f"p95 latency {summary['p95_ms']}ms exceeded 500ms gate")

        if failures:
            for f in failures:
                print(f"GATE FAILED: {f}", file=sys.stderr)
            return 1
        print("ALL WEBHOOK LOAD & IDEMPOTENCY GATES PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
