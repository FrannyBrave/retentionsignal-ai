"""Model Context Protocol (MCP) JSON-RPC 2.0 Server (stdio + shared HTTP handler).

Run over stdio for Claude Code / Cursor / MCP Desktop clients:
    python -m mcp_server.server

Also imported by FastAPI (`app/api/routes/mcp_http.py`) to expose the identical
JSON-RPC 2.0 protocol over `POST /mcp`.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any

from app.config import get_settings
from app.storage.db import connect, init_db, load_snapshot
from mcp_server.tools import MCPToolError, execute_mcp_tool, list_mcp_tools

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {
    "name": "retentionsignal-mcp",
    "version": "0.1.0",
}


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_jsonrpc_request(
    payload: Any,
    conn: sqlite3.Connection,
    *,
    read_only: bool = False,
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message. Returns None for notifications without an id."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object.")

    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}

    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing string 'method'.")

    if method == "notifications/initialized":
        return None if req_id is None else _jsonrpc_result(req_id, {})

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        )

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": list_mcp_tools()})

    if method == "tools/call":
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object with 'name' and 'arguments'.")
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'name' must be a non-empty string.")
        try:
            data = execute_mcp_tool(conn, tool_name, tool_args, read_only=read_only)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                    "structuredContent": data,
                    "isError": False,
                },
            )
        except MCPToolError as exc:
            return _jsonrpc_error(req_id, exc.code, exc.message)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return _jsonrpc_error(req_id, -32603, f"Internal tool error: {exc}")

    return _jsonrpc_error(req_id, -32601, f"Method not found: '{method}'.")


def run_stdio_server() -> None:
    """Line-delimited JSON-RPC 2.0 MCP server loop on stdin/stdout."""
    settings = get_settings()
    if settings.demo_mode:
        load_snapshot(settings.demo_snapshot_path, settings.database_path, sql_models_dir=settings.sql_models_dir)
    conn = connect(settings.database_path)
    init_db(conn, sql_models_dir=settings.sql_models_dir)
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                err = _jsonrpc_error(None, -32700, "Parse error: invalid JSON.")
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
                continue
            response = handle_jsonrpc_request(message, conn, read_only=settings.demo_mode)
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()
    finally:
        conn.close()


if __name__ == "__main__":  # pragma: no cover
    run_stdio_server()
