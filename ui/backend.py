"""API client adapter for the Streamlit CS Operations Console.

* When `RETENTIONSIGNAL_API_URL` is set, talks to the live FastAPI server over HTTP.
* When unset, boots FastAPI in-process in read-only `DEMO_MODE=true` using `data/demo/demo_snapshot.sql`
  (zero credentials, zero cost, zero external network calls).
"""

from __future__ import annotations

import os
from typing import Any

import httpx


class RetentionSignalClient:
    """Thin HTTP/in-process API client used by the Streamlit UI."""

    def __init__(self, base_url: str | None = None, admin_api_key: str | None = None) -> None:
        self._base_url = (base_url or os.getenv("RETENTIONSIGNAL_API_URL") or "").strip().rstrip("/")
        self._admin_api_key = (admin_api_key or os.getenv("RETENTIONSIGNAL_ADMIN_API_KEY") or "").strip() or None
        self._test_client: Any = None
        self._in_process = not bool(self._base_url)

        if self._in_process:
            os.environ["DEMO_MODE"] = "true"
            from fastapi.testclient import TestClient

            from app.config import get_settings
            from app.main import create_app

            get_settings.cache_clear()
            app = create_app()
            self._test_client = TestClient(app)
            self._test_client.__enter__()

    @property
    def mode_label(self) -> str:
        return "In-Process Read-Only Demo" if self._in_process else f"Live API ({self._base_url})"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._admin_api_key:
            headers["X-API-Key"] = self._admin_api_key
        return headers

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._in_process:
            resp = self._test_client.get(path, params=params, headers=self._headers())
        else:
            resp = httpx.get(f"{self._base_url}{path}", params=params, headers=self._headers(), timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    def post(self, path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._in_process:
            resp = self._test_client.post(path, json=json_body, headers=self._headers())
        else:
            resp = httpx.post(f"{self._base_url}{path}", json=json_body, headers=self._headers(), timeout=30.0)
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        if self._test_client is not None:
            self._test_client.__exit__(None, None, None)
            self._test_client = None
