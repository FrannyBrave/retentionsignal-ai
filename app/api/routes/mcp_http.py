"""HTTP transport for the RetentionSignal MCP JSON-RPC 2.0 Server + Tool Catalog."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from app.api.deps import get_db
from app.config import get_settings
from mcp_server.server import PROTOCOL_VERSION, SERVER_INFO, handle_jsonrpc_request
from mcp_server.tools import list_mcp_tools

router = APIRouter(prefix="/mcp", tags=["mcp"])


@router.get("/tools")
def get_mcp_tools() -> dict[str, Any]:
    settings = get_settings()
    return {
        "protocol_version": PROTOCOL_VERSION,
        "server": SERVER_INFO,
        "read_only": settings.demo_mode,
        "count": len(list_mcp_tools()),
        "tools": list_mcp_tools(),
    }


@router.post("")
async def mcp_jsonrpc(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> Any:
    settings = get_settings()
    try:
        payload = await request.json()
    except Exception:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid JSON."}}

    resp = handle_jsonrpc_request(payload, conn, read_only=settings.demo_mode)
    if resp is None:
        return Response(status_code=204)
    return resp
