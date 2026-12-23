"""Tests for DeterministicCallAnalyzer, ClaudeCallAnalyzer (mocked SDK), and Call Service."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from pydantic import SecretStr
import pytest

from app.config import Settings
from app.integrations.claude.call_analyzer import (
    AnalysisBudgetExceededError,
    AnalysisDisabledError,
    AnalysisParseError,
    ClaudeCallAnalyzer,
    DeterministicCallAnalyzer,
    estimate_cost_usd,
)
from app.services.call_service import analyze_pending_calls, ingest_call_transcript


def _fake_claude_client(response_json: dict | str, *, input_tokens: int = 1200, output_tokens: int = 350):
    text = response_json if isinstance(response_json, str) else json.dumps(response_json)

    class _Messages:
        def create(self, **_kwargs):
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text=text)],
                usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
            )

    return SimpleNamespace(messages=_Messages())


def test_deterministic_call_analyzer_extracts_expansion_and_churn() -> None:
    analyzer = DeterministicCallAnalyzer()

    exp = analyzer.analyze(
        account_name="Vertex Cloud",
        call_type="qbr",
        title="Q4 EBR",
        participants=["Rachel Alvarez (SVP of Revenue)", "Elena Vance (CSM)"],
        transcript_text=(
            "Rachel Alvarez: Huge win with the AI dialer — we are burning through our credits at 97% quota.\n"
            "Rachel Alvarez: Budget is approved for Q1 expansion to roll out to EMEA with 40 additional seats "
            "and pilot the pipeline agent.\n"
            "Elena Vance: Next step, I'll send pricing for an upgrade by Friday."
        ),
    )
    assert exp.model == "deterministic-offline"
    assert exp.cost_usd == 0.0
    assert exp.result.exec_engaged is True
    assert exp.result.exec_participant == "Rachel Alvarez (SVP of Revenue)"
    assert exp.result.sentiment_label == "positive"
    assert "ai_dialer" in exp.result.products_pitched
    assert "pipeline_agent" in exp.result.products_pitched
    assert len(exp.result.expansion_triggers) >= 2
    assert exp.result.churn_risks == []

    risk = analyzer.analyze(
        account_name="Northstar",
        call_type="escalation",
        title="P1 Incident",
        participants=["Greg Halvorsen (VP of Sales)"],
        transcript_text=(
            "Greg Halvorsen: Frustrated by two open P1 incident tickets blocked for 5 days.\n"
            "Greg Halvorsen: Usage is down 30% and if this outage continues we are evaluating competitors and may not renew."
        ),
    )
    assert risk.result.sentiment_label == "negative"
    assert risk.result.sentiment_score < 45
    assert len(risk.result.churn_risks) >= 2
    assert any(r.severity == "high" for r in risk.result.churn_risks)


def test_claude_call_analyzer_mocked_sdk_pricing_and_guards() -> None:
    # Disabled guard
    disabled_settings = Settings(claude_analysis_enabled=False, demo_mode=False)
    with pytest.raises(AnalysisDisabledError):
        ClaudeCallAnalyzer(disabled_settings).analyze(
            account_name="Acme",
            call_type="qbr",
            title="QBR",
            participants=[],
            transcript_text="Hello world transcript text.",
        )

    valid_payload = {
        "sentiment_score": 88,
        "sentiment_label": "positive",
        "exec_engaged": True,
        "exec_participant": "Rachel Alvarez (SVP of Revenue)",
        "products_pitched": ["pipeline_agent", "ai_dialer"],
        "expansion_triggers": [{"signal": "Credit tier upgrade", "evidence": "We hit 97% of our credit quota."}],
        "churn_risks": [],
        "next_steps": ["Send upgrade proposal by Friday."],
        "summary": "Positive QBR with clear Q1 expansion demand.",
        "evidence_quote": "We hit 97% of our credit quota.",
    }
    enabled_settings = Settings(
        claude_analysis_enabled=True,
        anthropic_api_key=SecretStr("sk-ant-test"),
        claude_model="claude-sonnet-5-5",
        claude_run_budget_usd=0.50,
        demo_mode=False,
    )
    analyzer = ClaudeCallAnalyzer(
        enabled_settings,
        client=_fake_claude_client(f"```json\n{json.dumps(valid_payload)}\n```", input_tokens=2000, output_tokens=400),
    )
    resp = analyzer.analyze(
        account_name="Vertex Cloud",
        call_type="qbr",
        title="QBR",
        participants=["Rachel Alvarez (SVP of Revenue)"],
        transcript_text="We hit 97% of our credit quota.",
    )
    assert resp.model == "claude-sonnet-5-5"
    assert resp.input_tokens == 2000
    assert resp.output_tokens == 400
    assert resp.cost_usd == estimate_cost_usd("claude-sonnet-5-5", 2000, 400)
    assert resp.result.sentiment_score == 88

    # Budget guard
    with pytest.raises(AnalysisBudgetExceededError):
        analyzer.analyze(
            account_name="Vertex Cloud",
            call_type="qbr",
            title="QBR",
            participants=[],
            transcript_text="We hit 97% of our credit quota.",
            remaining_budget_usd=0.0001,
        )

    # Parse error guard
    bad_analyzer = ClaudeCallAnalyzer(enabled_settings, client=_fake_claude_client("not json at all"))
    with pytest.raises(AnalysisParseError):
        bad_analyzer.analyze(
            account_name="Vertex Cloud",
            call_type="qbr",
            title="QBR",
            participants=[],
            transcript_text="Hello transcript.",
        )


def test_call_service_content_hash_deduplication(db_conn: sqlite3.Connection) -> None:
    # Fetch existing transcript text from CALL-001 and ingest under a new call ID with whitespace variations
    row = db_conn.execute("SELECT transcript_text FROM call_transcripts WHERE id = 'CALL-001'").fetchone()
    reformatted = "   " + row["transcript_text"].replace(" ", "   ") + "\n"

    res = ingest_call_transcript(
        db_conn,
        {
            "id": "CALL-DUP-999",
            "account_id": "ACC-001",
            "call_date": "2026-12-23",
            "call_type": "qbr",
            "title": "Duplicate Upload",
            "participants": ["Rachel Alvarez"],
            "transcript_text": reformatted,
        },
    )
    assert res["created"] is True
    assert res["status"] == "duplicate_content"
    assert res["duplicate_of"] == "CALL-001"

    # Running analyze_pending_calls processes 0 pending calls
    run_res = analyze_pending_calls(db_conn, analyzer=DeterministicCallAnalyzer(), recompute_health=False)
    assert run_res["analyzed_count"] == 0
