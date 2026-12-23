"""Tests for HubSpotClient safety/retries and human-in-the-loop CRM Sync reconciliation."""

from __future__ import annotations

import json
import sqlite3

import httpx
from pydantic import SecretStr
import pytest

from app.config import Settings
from app.integrations.hubspot.client import HubSpotClient
from app.integrations.hubspot.errors import HubSpotTimeoutError, HubSpotWritesDisabledError
from app.integrations.hubspot.models import CompanyWrite
from app.services.crm_sync_service import (
    execute_approved_actions,
    list_crm_actions,
    plan_crm_actions,
    review_crm_action,
    stage_crm_action,
)


def _hs_settings(*, allow_writes: bool = True, max_attempts: int = 3) -> Settings:
    return Settings(
        hubspot_access_token=SecretStr("pat-test-token"),
        hubspot_allow_writes=allow_writes,
        hubspot_max_attempts=max_attempts,
        demo_mode=False,
    )


def test_hubspot_writes_disabled_guard() -> None:
    client = HubSpotClient(_hs_settings(allow_writes=False), transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    try:
        with pytest.raises(HubSpotWritesDisabledError):
            client.update_company("100001001", CompanyWrite(properties={"cs_health_score": "90"}))
    finally:
        client.close()


def test_hubspot_retries_idempotent_patch_but_never_retries_ambiguous_post() -> None:
    patch_calls = 0

    def patch_handler(request: httpx.Request) -> httpx.Response:
        nonlocal patch_calls
        patch_calls += 1
        if patch_calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "rate limited"})
        return httpx.Response(200, json={"id": "100001001", "properties": {"cs_health_score": "92"}})

    client = HubSpotClient(_hs_settings(allow_writes=True), transport=httpx.MockTransport(patch_handler), sleep=lambda _s: None)
    try:
        updated = client.update_company("100001001", CompanyWrite(properties={"cs_health_score": "92"}))
        assert updated.id == "100001001"
        assert patch_calls == 2
    finally:
        client.close()

    # Non-idempotent POST timeout must NOT retry and MUST flag ambiguous=True
    post_calls = 0

    def post_timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        post_calls += 1
        raise httpx.ReadTimeout("timed out waiting for response")

    client2 = HubSpotClient(_hs_settings(allow_writes=True), transport=httpx.MockTransport(post_timeout_handler), sleep=lambda _s: None)
    try:
        with pytest.raises(HubSpotTimeoutError) as exc_info:
            client2.create_deal(
                "100001001",
                dealname="Expansion",
                amount_usd=100000,
                dealstage="qualifiedtobuy",
                description="Test [RSREF-ABC]",
                owner_id="hs_owner_ae_01",
            )
        assert exc_info.value.ambiguous is True
        assert post_calls == 1
    finally:
        client2.close()


def test_crm_sync_approval_dependency_order_and_rsref_reconciliation(db_conn: sqlite3.Connection) -> None:
    plan = plan_crm_actions(db_conn, include_health_sync=True, include_rebalance=True)
    assert plan["created_count"] > 10
    # Idempotent re-plan creates 0 duplicates
    plan2 = plan_crm_actions(db_conn, include_health_sync=True, include_rebalance=True)
    assert plan2["created_count"] == 0
    assert plan2["skipped_existing"] == plan["created_count"]

    # Find an expansion deal + its dependent expansion task
    actions = list_crm_actions(db_conn, route="expansion_routing")
    deal = next(a for a in actions if a["action_type"] == "create_deal" and a["account_id"] == "ACC-001")
    task = next(a for a in actions if a["action_type"] == "create_task" and a["depends_on"] == deal["id"])

    # Approve ONLY the child task first -> must be skipped because parent deal hasn't succeeded!
    review_crm_action(db_conn, task["id"], decision="approved", reviewed_by="ops@example.com")

    calls_made: list[tuple[str, str]] = []

    def handler_step1(request: httpx.Request) -> httpx.Response:
        calls_made.append((request.method, request.url.path))
        return httpx.Response(200, json={"id": "hs_obj_999"})

    hs1 = HubSpotClient(_hs_settings(allow_writes=True), transport=httpx.MockTransport(handler_step1), sleep=lambda _s: None)
    try:
        res1 = execute_approved_actions(db_conn, hs1)
        assert task["id"] in res1["skipped_dependency_ids"]
        assert calls_made == []
    finally:
        hs1.close()

    # Now approve the parent deal, simulate an ambiguous 500 on POST /deals -> becomes needs_reconciliation
    review_crm_action(db_conn, deal["id"], decision="approved", reviewed_by="ops@example.com")

    def handler_ambiguous(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deals"):
            return httpx.Response(500, json={"message": "Internal HubSpot error"})
        return httpx.Response(200, json={"id": "hs_task_123"})

    hs2 = HubSpotClient(_hs_settings(allow_writes=True), transport=httpx.MockTransport(handler_ambiguous), sleep=lambda _s: None)
    try:
        res2 = execute_approved_actions(db_conn, hs2)
        assert res2["failed_count"] == 1
        assert res2["failed"][0]["status"] == "needs_reconciliation"
        assert task["id"] in res2["skipped_dependency_ids"]
    finally:
        hs2.close()

    # On next execute, HubSpot /deals/search finds the RSREF token -> reconciles WITHOUT duplicate POST,
    # and then immediately executes the dependent child task!
    deal_token = deal["payload"]["rsref"]
    post_deals_count = 0

    def handler_reconcile(request: httpx.Request) -> httpx.Response:
        nonlocal post_deals_count
        if request.url.path.endswith("/deals/search"):
            return httpx.Response(
                200,
                json={"results": [{"id": "hs_deal_recovered_777", "properties": {"description": f"Recovered [{deal_token}]"}}]},
            )
        if request.url.path.endswith("/deals"):
            post_deals_count += 1
            return httpx.Response(200, json={"id": "should_not_be_created"})
        if request.url.path.endswith("/tasks"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["properties"]["hs_task_subject"].startswith("Expansion Ready:")
            return httpx.Response(200, json={"id": "hs_task_888"})
        return httpx.Response(200, json={"id": "hs_other"})

    hs3 = HubSpotClient(_hs_settings(allow_writes=True), transport=httpx.MockTransport(handler_reconcile), sleep=lambda _s: None)
    try:
        res3 = execute_approved_actions(db_conn, hs3)
        assert post_deals_count == 0
        assert deal["id"] in res3["reconciled_ids"]
        assert task["id"] in res3["succeeded_ids"]
    finally:
        hs3.close()

    # Stage & reject test
    extra_id, created = stage_crm_action(
        db_conn,
        dedupe_key="test:reject:1",
        action_type="create_note",
        account_id="ACC-002",
        hubspot_company_id="100001002",
        payload={"body_html": "Note", "rsref": "RSREF-TEST1"},
        route="mcp_agent",
        routing_reason="Test reject",
    )
    db_conn.commit()
    assert created is True
    rejected = review_crm_action(db_conn, extra_id, decision="rejected", reviewed_by="ops@example.com")
    assert rejected is not None
    assert rejected["status"] == "rejected"
