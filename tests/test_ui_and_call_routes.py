"""Additional tests covering call routes, remaining MCP tools, concurrent webhooks, and UI backend."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import time

from fastapi.testclient import TestClient
import pytest

from app.api.security import sign
from mcp_server.server import handle_jsonrpc_request
from tests.conftest import TEST_ADMIN_KEY, TEST_WEBHOOK_SECRET
from ui.backend import RetentionSignalClient


def test_call_ingest_and_analyze_api_routes(api_client: TestClient) -> None:
    headers = {"X-API-Key": TEST_ADMIN_KEY}
    create_resp = api_client.post(
        "/calls",
        headers=headers,
        json={
            "id": "CALL-API-101",
            "account_id": "ACC-011",
            "call_date": "2026-12-23",
            "call_type": "expansion_discovery",
            "title": "Kestrel Commerce AI Dialer Discovery",
            "participants": ["Priyanka Shah (VP of Operations)", "Devon Brooks (CSM)"],
            "transcript_text": (
                "Priyanka Shah: We love the core workspace and are interested in piloting the ai dialer in Q1.\n"
                "Priyanka Shah: Please send pricing for an upgrade and 10 additional seats.\n"
                "Devon Brooks: Next step, I'll loop in Zoe Kim and share pricing by Friday."
            ),
        },
    )
    assert create_resp.status_code == 200
    assert create_resp.json()["status"] == "pending"

    analyze_resp = api_client.post(
        "/calls/analyze",
        headers=headers,
        json={"mode": "deterministic", "recompute_health": True},
    )
    assert analyze_resp.status_code == 200
    body = analyze_resp.json()
    assert body["analyzed_count"] == 1
    assert body["analyzed_ids"] == ["CALL-API-101"]
    assert body["total_cost_usd"] == 0.0
    assert body["health_recomputed"] is True

    calls_resp = api_client.get("/calls", params={"account_id": "ACC-011"})
    assert calls_resp.status_code == 200
    assert calls_resp.json()["count"] == 1
    assert calls_resp.json()["calls"][0]["exec_engaged"] is True


def test_mcp_book_rebalance_and_growth_visibility_tools(db_conn: sqlite3.Connection) -> None:
    rebal = handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {"name": "preview_book_rebalance", "arguments": {}},
        },
        db_conn,
    )
    assert rebal is not None
    rebal_data = rebal["result"]["structuredContent"]
    assert len(rebal_data["proposals"]) >= 2
    assert rebal_data["after_spread_pct"] < rebal_data["before_spread_pct"]

    growth = handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {"name": "get_growth_visibility_summary", "arguments": {}},
        },
        db_conn,
    )
    assert growth is not None
    portfolio = growth["result"]["structuredContent"]["portfolio"]
    assert portfolio["total_accounts"] == 12
    assert portfolio["estimated_expansion_pipeline_usd"] > 0


def test_concurrent_duplicate_webhooks_are_atomic(api_client: TestClient) -> None:
    payload = {
        "event_id": "evt_race_condition_001",
        "account_id": "ACC-002",
        "snapshot_date": "2026-12-23",
        "active_seats": 90,
        "agent_runs": 17000,
        "agent_features_used": 9,
        "agent_features_total": 10,
        "credits_consumed": 175000,
        "open_p1_tickets": 0,
        "nps_score": 70,
    }
    raw = json.dumps(payload).encode("utf-8")
    ts = str(int(time.time()))
    sig = sign(TEST_WEBHOOK_SECRET, ts, raw)
    headers = {
        "Content-Type": "application/json",
        "X-RetentionSignal-Timestamp": ts,
        "X-RetentionSignal-Signature": sig,
    }

    def fire(_idx: int):
        return api_client.post("/webhooks/telemetry", content=raw, headers=headers)

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(fire, range(10)))

    assert all(r.status_code == 200 for r in responses)
    originals = [r.json() for r in responses if not r.json()["duplicate"]]
    duplicates = [r.json() for r in responses if r.json()["duplicate"]]
    assert len(originals) == 1
    assert len(duplicates) == 9


def test_ui_backend_in_process_demo_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RETENTIONSIGNAL_API_URL", raising=False)
    client = RetentionSignalClient()
    try:
        assert "Demo" in client.mode_label
        health = client.get("/health")
        assert health["demo_mode"] is True
        assert health["accounts"] == 12
        growth = client.get("/growth/summary")
        assert growth["portfolio"]["total_accounts"] == 12
        mcp = client.get("/mcp/tools")
        assert mcp["count"] == 6
    finally:
        client.close()
