"""Shared pytest fixtures for isolated SQLite, FastAPI, and DEMO_MODE testing."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.config import get_settings
from app.integrations.claude.call_analyzer import DeterministicCallAnalyzer
from app.main import create_app
from app.services.call_service import analyze_pending_calls
from app.services.datasets import ingest_synthetic_dataset
from app.services.health_scoring import recompute_health_scores
from app.storage.db import connect, init_db

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_ADMIN_KEY = "test-admin-api-key-123"
TEST_WEBHOOK_SECRET = "test-webhook-secret-xyz"


@pytest.fixture
def db_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    db_path = str(tmp_path / "test.db")
    conn = connect(db_path)
    init_db(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
    ingest_synthetic_dataset(conn, data_dir=REPO_ROOT / "data" / "synthetic")
    analyze_pending_calls(conn, analyzer=DeterministicCallAnalyzer(), recompute_health=False)
    recompute_health_scores(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def api_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    db_path = str(tmp_path / "api_test.db")
    monkeypatch.setenv("DATABASE_PATH", db_path)
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("ADMIN_API_KEY", TEST_ADMIN_KEY)
    monkeypatch.setenv("WEBHOOK_SECRET", TEST_WEBHOOK_SECRET)
    monkeypatch.setenv("HUBSPOT_ALLOW_WRITES", "false")
    monkeypatch.setenv("CLAUDE_ANALYSIS_ENABLED", "false")
    get_settings.cache_clear()

    conn = connect(db_path)
    init_db(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
    ingest_synthetic_dataset(conn, data_dir=REPO_ROOT / "data" / "synthetic")
    analyze_pending_calls(conn, analyzer=DeterministicCallAnalyzer(), recompute_health=False)
    recompute_health_scores(conn, sql_models_dir=REPO_ROOT / "sql" / "models")
    conn.close()

    app = create_app()
    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()


@pytest.fixture
def demo_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    demo_db = str(tmp_path / "demo_test.db")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DEMO_SNAPSHOT_PATH", str(REPO_ROOT / "data" / "demo" / "demo_snapshot.sql"))
    monkeypatch.setenv("DEMO_DATABASE_PATH", demo_db)
    monkeypatch.setenv("HUBSPOT_ALLOW_WRITES", "true")
    monkeypatch.setenv("CLAUDE_ANALYSIS_ENABLED", "true")
    monkeypatch.setenv("ADMIN_API_KEY", "should-be-cleared")
    monkeypatch.setenv("WEBHOOK_SECRET", "should-be-cleared")
    get_settings.cache_clear()

    app = create_app()
    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()
    assert os.path.exists(demo_db)
