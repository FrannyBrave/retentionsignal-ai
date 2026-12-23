"""RetentionSignal AI — FastAPI Application Entrypoint.

Wires all post-sales Customer Success routers, read-only DEMO_MODE middleware,
typed domain exception handlers, and non-blocking API call telemetry flushing.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.routes import accounts, calls, crm, growth, health, mcp_http, monitoring, webhooks, workflows
from app.config import get_settings
from app.integrations.claude.call_analyzer import AnalysisError
from app.integrations.hubspot.errors import (
    HubSpotAuthError,
    HubSpotConfigError,
    HubSpotError,
    HubSpotNotFoundError,
    HubSpotPermissionError,
    HubSpotRateLimitError,
    HubSpotTimeoutError,
    HubSpotUnavailableError,
    HubSpotValidationError,
    HubSpotWritesDisabledError,
)
from app.logging_config import configure_logging
from app.services.datasets import DatasetError
from app.storage.db import connect, init_db, load_snapshot

logger = logging.getLogger(__name__)


def _bootstrap_database() -> None:
    settings = get_settings()
    if settings.demo_mode:
        load_snapshot(
            settings.demo_snapshot_path,
            settings.database_path,
            sql_models_dir=settings.sql_models_dir,
        )
        return
    conn = connect(settings.database_path)
    try:
        init_db(conn, sql_models_dir=settings.sql_models_dir)
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    _bootstrap_database()
    yield


def _hubspot_status_code(exc: HubSpotError) -> int:
    if isinstance(exc, HubSpotAuthError):
        return 401
    if isinstance(exc, (HubSpotPermissionError, HubSpotWritesDisabledError)):
        return 403
    if isinstance(exc, HubSpotNotFoundError):
        return 404
    if isinstance(exc, HubSpotValidationError):
        return 400
    if isinstance(exc, HubSpotRateLimitError):
        return 429
    if isinstance(exc, HubSpotConfigError):
        return 503
    if isinstance(exc, HubSpotTimeoutError):
        return 504
    if isinstance(exc, HubSpotUnavailableError):
        return 502
    return exc.status_code or 502


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description=(
            "Post-sales B2B SaaS Customer Success GTM Engineering platform: SQL customer health scoring, "
            "AI credit & call intelligence, CSM book balancing, human-in-the-loop HubSpot automation, and MCP server."
        ),
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def demo_mode_and_telemetry_middleware(request: Request, call_next):
        cfg = get_settings()
        if cfg.demo_mode and request.method != "GET":
            return JSONResponse(
                status_code=403,
                content={"detail": "Read-only DEMO_MODE is active: write operations are disabled."},
            )
        request.state.api_recorders = []
        try:
            response = await call_next(request)
            return response
        finally:
            for recorder in getattr(request.state, "api_recorders", []):
                try:
                    recorder.flush()
                except Exception:
                    logger.exception("Failed to flush outbound API telemetry recorder")

    @app.exception_handler(HubSpotError)
    async def hubspot_error_handler(_request: Request, exc: HubSpotError) -> JSONResponse:
        return JSONResponse(
            status_code=_hubspot_status_code(exc),
            content={
                "error": type(exc).__name__,
                "detail": exc.message,
                "correlation_id": exc.correlation_id,
                "ambiguous": exc.ambiguous,
            },
        )

    @app.exception_handler(AnalysisError)
    async def analysis_error_handler(_request: Request, exc: AnalysisError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": type(exc).__name__, "detail": exc.message},
        )

    @app.exception_handler(DatasetError)
    async def dataset_error_handler(_request: Request, exc: DatasetError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={"error": "DatasetError", "detail": str(exc)},
        )

    app.include_router(health.router)
    app.include_router(accounts.router)
    app.include_router(calls.router)
    app.include_router(workflows.router)
    app.include_router(growth.router)
    app.include_router(crm.router)
    app.include_router(webhooks.router)
    app.include_router(monitoring.router)
    app.include_router(mcp_http.router)

    return app


app = create_app()
