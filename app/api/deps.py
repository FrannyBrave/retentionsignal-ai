"""FastAPI dependency providers for SQLite, HubSpot client, and Call Analyzer."""

from __future__ import annotations

from collections.abc import Iterator
import sqlite3

from fastapi import Request

from app.config import Settings, get_settings
from app.integrations.claude.call_analyzer import (
    CallAnalyzerProtocol,
    ClaudeCallAnalyzer,
    DeterministicCallAnalyzer,
)
from app.integrations.hubspot.client import HubSpotClient
from app.services.monitoring import api_call_recorder
from app.storage.db import connection_scope


def get_db() -> Iterator[sqlite3.Connection]:
    settings = get_settings()
    yield from connection_scope(settings.database_path)


def get_hubspot(request: Request) -> Iterator[HubSpotClient]:
    settings = get_settings()
    recorder = api_call_recorder(settings.database_path)
    recorders = getattr(request.state, "api_recorders", None)
    if recorders is not None:
        recorders.append(recorder)
    client = HubSpotClient(settings, on_call=recorder)
    try:
        yield client
    finally:
        client.close()
        if recorders is None:
            recorder.flush()


def get_call_analyzer(settings: Settings | None = None, *, mode: str = "auto") -> CallAnalyzerProtocol:
    cfg = settings or get_settings()
    if mode == "deterministic":
        return DeterministicCallAnalyzer()
    if mode == "claude":
        return ClaudeCallAnalyzer(cfg)
    # auto: use Claude only when explicitly enabled AND API key is present; otherwise deterministic offline
    if cfg.claude_analysis_enabled and cfg.anthropic_api_key and cfg.anthropic_api_key.get_secret_value().strip():
        return ClaudeCallAnalyzer(cfg)
    return DeterministicCallAnalyzer()
