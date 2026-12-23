"""Request authentication for webhooks and CRM administration endpoints.

* Webhooks: HMAC-SHA256 over "<timestamp>.<raw body>" with WEBHOOK_SECRET.
  Headers: X-RetentionSignal-Timestamp (unix seconds) and X-RetentionSignal-Signature ("sha256=<hex>").
  Timestamp bounds replay to WEBHOOK_MAX_SKEW_SECONDS; event_id makes redelivery idempotent.
* Admin / CRM write endpoints: X-API-Key must match ADMIN_API_KEY (constant-time compare).
"""

import hashlib
import hmac
import time
from typing import Annotated

from fastapi import Header, HTTPException, Request

from app.config import get_settings


def sign(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook(body: bytes, timestamp: str | None, signature: str | None, *, now: float | None = None) -> None:
    settings = get_settings()
    if settings.webhook_secret is None or not settings.webhook_secret.get_secret_value():
        raise HTTPException(status_code=503, detail="Webhook disabled: WEBHOOK_SECRET is not set.")
    if not timestamp or not signature:
        raise HTTPException(status_code=401, detail="Missing signature headers.")
    try:
        sent_at = int(timestamp)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid timestamp header.") from None
    if abs((now or time.time()) - sent_at) > settings.webhook_max_skew_seconds:
        raise HTTPException(status_code=401, detail="Timestamp outside allowed window (possible replay).")
    expected = sign(settings.webhook_secret.get_secret_value(), timestamp, body)
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="Invalid signature.")


def require_admin_key(request: Request, x_api_key: Annotated[str | None, Header()] = None) -> None:
    settings = get_settings()
    if settings.demo_mode and request.method == "GET":
        return
    configured = settings.admin_api_key
    if configured is None or not configured.get_secret_value():
        raise HTTPException(status_code=503, detail="Admin endpoints disabled: ADMIN_API_KEY is not set.")
    if not x_api_key or not hmac.compare_digest(x_api_key, configured.get_secret_value()):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key.")
