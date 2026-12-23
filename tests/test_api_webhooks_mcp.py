"""End-to-end tests for FastAPI routes, HMAC webhooks, MCP server (stdio & HTTP), and DEMO_MODE."""

from __future__ import annotations

import json
import sqlite3
import time

from fastapi.testclient import TestClient

from app.api.security import sign
from app.config import Settings
from mcp_server.server import handle_jsonrpc_request
from tests.conftest import TEST_ADMIN_KEY, TEST_WEBHOOK_SECRET


def test_core_read_and_admin_endpoints(api_client: TestClient) -> None:
    assert api_client.get("/health").json()["accounts"] == 12
    assert api_client.get("/accounts").json()["count"] == 12
    assert api_client.get("/accounts", params={"tier": "at_risk"}).json()["count"] == 3
    assert api_client.get("/accounts", params={"expansion_ready": True}).json()["count"] == 4

    detail = api_client.get("/accounts/ACC-001").json()
    assert detail["name"] == "Vertex Cloud Systems"
    assert len(detail["usage_history"]) == 3
    assert len(detail["calls"]) == 1

    assert api_client.get("/accounts/ACC-MISSING").status_code == 404
    assert api_client.get("/calls").json()["count"] == 9
    assert api_client.get("/workflows/book-balance").json()["proposals"]
    assert api_client.get("/workflows/routes").json()["count"] >= 8
    assert api_client.get("/growth/summary").json()["portfolio"]["total_accounts"] == 12
    assert api_client.get("/monitoring/summary").json()["data_quality"]["critical_failures"] == 0
    assert api_client.get("/monitoring/data-quality").json()["status"] == "passing"

    # Admin key enforced on write routes
    assert api_client.post("/crm/plan").status_code == 401
    planned = api_client.post("/crm/plan", headers={"X-API-Key": TEST_ADMIN_KEY})
    assert planned.status_code == 200
    assert planned.json()["created_count"] > 0

    # Record usage snapshot & recompute health
    usage_resp = api_client.post(
        "/accounts/ACC-010/usage",
        headers={"X-API-Key": TEST_ADMIN_KEY},
        json={
            "snapshot_date": "2026-12-23",
            "active_seats": 27,
            "agent_runs": 4200,
            "agent_features_used": 8,
            "agent_features_total": 10,
            "credits_consumed": 45000,
            "open_p1_tickets": 0,
            "nps_score": 60,
            "recompute_health": True,
        },
    )
    assert usage_resp.status_code == 200
    assert usage_resp.json()["health_refresh"]["accounts_scored"] == 12


def test_webhook_hmac_replay_size_limit_and_idempotency(api_client: TestClient) -> None:
    payload = {
        "event_id": "evt_test_telemetry_001",
        "account_id": "ACC-001",
        "snapshot_date": "2026-12-23",
        "active_seats": 116,
        "agent_runs": 24500,
        "agent_features_used": 10,
        "agent_features_total": 10,
        "credits_consumed": 248000,
        "open_p1_tickets": 0,
        "nps_score": 76,
    }
    raw = json.dumps(payload).encode("utf-8")
    now_ts = str(int(time.time()))
    sig = sign(TEST_WEBHOOK_SECRET, now_ts, raw)

    # 1. Missing headers -> 401
    assert api_client.post("/webhooks/telemetry", content=raw).status_code == 401

    # 2. Invalid signature -> 401
    assert (
        api_client.post(
            "/webhooks/telemetry",
            content=raw,
            headers={"X-RetentionSignal-Timestamp": now_ts, "X-RetentionSignal-Signature": "sha256=bad"},
        ).status_code
        == 401
    )

    # 3. Stale timestamp (replay outside skew window) -> 401
    stale_ts = str(int(time.time()) - 900)
    stale_sig = sign(TEST_WEBHOOK_SECRET, stale_ts, raw)
    assert (
        api_client.post(
            "/webhooks/telemetry",
            content=raw,
            headers={"X-RetentionSignal-Timestamp": stale_ts, "X-RetentionSignal-Signature": stale_sig},
        ).status_code
        == 401
    )

    # 4. Oversized payload (>64 KB) -> 413
    oversized = b"x" * (65 * 1024)
    over_sig = sign(TEST_WEBHOOK_SECRET, now_ts, oversized)
    assert (
        api_client.post(
            "/webhooks/telemetry",
            content=oversized,
            headers={"X-RetentionSignal-Timestamp": now_ts, "X-RetentionSignal-Signature": over_sig},
        ).status_code
        == 413
    )

    # 5. Valid signed webhook succeeds
    ok1 = api_client.post(
        "/webhooks/telemetry",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-RetentionSignal-Timestamp": now_ts,
            "X-RetentionSignal-Signature": sig,
        },
    )
    assert ok1.status_code == 200
    assert ok1.json()["duplicate"] is False
    assert ok1.json()["status"] == "processed"

    # 6. Duplicate redelivery is idempotent and returns duplicate=True
    ok2 = api_client.post(
        "/webhooks/telemetry",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-RetentionSignal-Timestamp": now_ts,
            "X-RetentionSignal-Signature": sig,
        },
    )
    assert ok2.status_code == 200
    assert ok2.json()["duplicate"] is True
    assert ok2.json()["credits_consumed"] == 248000

    # 7. Call webhook delivery + idempotency
    call_body = json.dumps(
        {
            "event_id": "evt_test_call_001",
            "call_id": "CALL-WH-001",
            "account_id": "ACC-007",
            "call_date": "2026-12-23",
            "call_type": "checkin",
            "title": "Meridian Freight Executive Intro",
            "participants": ["Derek Simmons (Sales Ops Lead)"],
            "transcript_text": "Derek Simmons: Thanks for checking in, we want to introduce our VP of Ops next month.",
        }
    ).encode("utf-8")
    call_sig = sign(TEST_WEBHOOK_SECRET, now_ts, call_body)
    c_resp = api_client.post(
        "/webhooks/calls",
        content=call_body,
        headers={
            "Content-Type": "application/json",
            "X-RetentionSignal-Timestamp": now_ts,
            "X-RetentionSignal-Signature": call_sig,
        },
    )
    assert c_resp.status_code == 200
    assert c_resp.json()["call_status"] == "pending"


def test_mcp_stdio_handler_and_http_endpoints(db_conn: sqlite3.Connection, api_client: TestClient) -> None:
    # 1. Direct JSON-RPC handler (used by stdio server)
    init_resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, db_conn)
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "retentionsignal-mcp"

    tools_resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, db_conn)
    assert tools_resp is not None
    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
    assert tool_names == [
        "get_account_health_brief",
        "list_at_risk_accounts",
        "list_expansion_ready_accounts",
        "preview_book_rebalance",
        "get_growth_visibility_summary",
        "propose_hubspot_action",
    ]

    # Call read tools via stdio handler
    brief = handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_account_health_brief", "arguments": {"account_id": "ACC-001"}},
        },
        db_conn,
    )
    assert brief["result"]["structuredContent"]["name"] == "Vertex Cloud Systems"

    at_risk = handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_at_risk_accounts", "arguments": {"min_arr": 100000, "max_health_score": 60}},
        },
        db_conn,
    )
    assert at_risk["result"]["structuredContent"]["count"] >= 2

    # Propose HubSpot action stages pending_approval (never writes directly to HubSpot)
    propose = handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "propose_hubspot_action",
                "arguments": {
                    "account_id": "ACC-003",
                    "action_type": "create_task",
                    "subject": "Executive War Room with Northstar VP Sales",
                    "body": "Resolve two P1 tickets ahead of Jan 12 renewal.",
                    "priority": "HIGH",
                    "route": "mcp_agent",
                },
            },
        },
        db_conn,
    )
    staged = propose["result"]["structuredContent"]
    assert staged["staged"] is True
    assert staged["status"] == "pending_approval"
    row = db_conn.execute("SELECT status, route FROM crm_actions WHERE id = ?", (staged["action_id"],)).fetchone()
    assert row["status"] == "pending_approval"
    assert row["route"] == "mcp_agent"

    # Read-only refusal on propose_hubspot_action
    refused = handle_jsonrpc_request(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "propose_hubspot_action",
                "arguments": {
                    "account_id": "ACC-003",
                    "action_type": "create_note",
                    "subject": "Blocked",
                    "body": "Should fail in read-only mode.",
                },
            },
        },
        db_conn,
        read_only=True,
    )
    assert "error" in refused
    assert refused["error"]["code"] == -32001

    # 2. HTTP /mcp/tools and POST /mcp
    catalog = api_client.get("/mcp/tools")
    assert catalog.status_code == 200
    assert catalog.json()["count"] == 6

    http_exp = api_client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "list_expansion_ready_accounts", "arguments": {}},
        },
    )
    assert http_exp.status_code == 200
    assert http_exp.json()["result"]["structuredContent"]["count"] == 4


def test_demo_mode_read_only_and_credential_stripping(demo_client: TestClient) -> None:
    # Settings validator strips every secret and write flag unconditionally in demo_mode
    s = Settings(
        demo_mode=True,
        hubspot_access_token="pat-secret",
        hubspot_allow_writes=True,
        anthropic_api_key="sk-secret",
        claude_analysis_enabled=True,
        webhook_secret="wh-secret",
        admin_api_key="adm-secret",
    )
    assert s.hubspot_access_token is None
    assert s.hubspot_allow_writes is False
    assert s.anthropic_api_key is None
    assert s.claude_analysis_enabled is False
    assert s.webhook_secret is None
    assert s.admin_api_key is None

    # GET endpoints serve the full snapshot
    health = demo_client.get("/health").json()
    assert health["demo_mode"] is True
    assert health["accounts"] == 12
    assert health["scored_accounts"] == 12
    assert demo_client.get("/accounts").json()["count"] == 12
    assert demo_client.get("/crm/actions").json()["count"] > 0
    assert demo_client.get("/mcp/tools").json()["read_only"] is True

    # Non-GET requests are unconditionally blocked with 403
    assert demo_client.post("/accounts/recompute-health").status_code == 403
    assert demo_client.post("/crm/plan").status_code == 403
    assert demo_client.post("/webhooks/telemetry", json={}).status_code == 403
    assert demo_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 403
