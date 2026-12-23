"""CSM-Facing MCP Tool Registry, JSON Schemas, and Executors.

Exposes 6 production post-sales GTM tools for Claude Code, Cursor, or HTTP MCP clients:
  1. get_account_health_brief(account_id)
  2. list_at_risk_accounts(min_arr=0, max_health_score=60)
  3. list_expansion_ready_accounts()
  4. preview_book_rebalance()
  5. get_growth_visibility_summary()
  6. propose_hubspot_action(account_id, action_type, subject, body, priority="MEDIUM", route="mcp_agent")
     -> Stages a `pending_approval` HubSpot action (never bypasses human approval!).
"""

from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

from app.services.book_balancing import compute_book_balance_plan
from app.services.crm_sync_service import stage_crm_action
from app.services.growth_visibility import get_growth_visibility_summary
from app.storage.repository import get_account_detail, list_accounts_with_health, utcnow_iso

ALLOWED_PROPOSED_ACTION_TYPES = ("create_task", "create_note", "create_deal", "update_company")
ALLOWED_PRIORITIES = ("LOW", "MEDIUM", "HIGH")


class MCPToolError(Exception):
    """Raised on invalid tool name, invalid arguments, or read-only policy refusal."""

    def __init__(self, message: str, *, code: int = -32602) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_account_health_brief",
        "description": (
            "Return a complete Account 360 Customer Success brief: 0-100 health score & pillar breakdown, "
            "AI credit utilization & WoW velocity, seat adoption, executive sponsor coverage, call insights, "
            "and staged/executed HubSpot CRM actions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {
                    "type": "string",
                    "description": "Account identifier (e.g. 'ACC-001').",
                }
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_at_risk_accounts",
        "description": (
            "List accounts flagged at churn risk or below a health score threshold, optionally filtered by "
            "minimum ARR, ordered by lowest health score and highest ARR."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_arr": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Minimum annual recurring revenue in USD.",
                },
                "max_health_score": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 100,
                    "default": 60,
                    "description": "Maximum health score (inclusive) to include alongside churn_risk_flag accounts.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_expansion_ready_accounts",
        "description": (
            "List accounts meeting SQL expansion-readiness criteria (strong health + high AI credit/seat burn "
            "+ expansion momentum) with assigned Expansion AE and estimated upsell pipeline."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "preview_book_rebalance",
        "description": (
            "Preview the deterministic CSM book-balancing plan: before/after capacity utilization per CSM, "
            "unassigned account placements, and minimal-disruption transfer proposals (respecting 30-day renewal freeze)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_growth_visibility_summary",
        "description": (
            "Return the CS Leadership Growth & Usage Visibility summary: portfolio ARR by health tier, "
            "estimated expansion pipeline, product ownership vs. call pitches, and executive call engagement."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_hubspot_action",
        "description": (
            "Stage a human-in-the-loop HubSpot CRM action (`pending_approval`) for CSM/RevOps review. "
            "Never executes a live HubSpot write directly."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {
                    "type": "string",
                    "description": "Target account ID (e.g. 'ACC-004').",
                },
                "action_type": {
                    "type": "string",
                    "enum": list(ALLOWED_PROPOSED_ACTION_TYPES),
                    "description": "HubSpot action type to stage.",
                },
                "subject": {
                    "type": "string",
                    "description": "Task subject, deal name, or note heading.",
                },
                "body": {
                    "type": "string",
                    "description": "Action body, note HTML/text, or deal description.",
                },
                "priority": {
                    "type": "string",
                    "enum": list(ALLOWED_PRIORITIES),
                    "default": "MEDIUM",
                    "description": "Task priority (LOW, MEDIUM, HIGH).",
                },
                "route": {
                    "type": "string",
                    "default": "mcp_agent",
                    "description": "Workflow route label recorded for auditability.",
                },
            },
            "required": ["account_id", "action_type", "subject", "body"],
            "additionalProperties": False,
        },
    },
]


def list_mcp_tools() -> list[dict[str, Any]]:
    return MCP_TOOLS


def execute_mcp_tool(
    conn: sqlite3.Connection,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    read_only: bool = False,
) -> dict[str, Any]:
    args = arguments or {}
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    if name == "get_account_health_brief":
        account_id = args.get("account_id")
        if not account_id or not isinstance(account_id, str):
            raise MCPToolError("'account_id' (string) is required.")
        detail = get_account_detail(conn, account_id)
        if detail is None:
            raise MCPToolError(f"Account '{account_id}' not found.")
        return detail

    if name == "list_at_risk_accounts":
        min_arr = int(args.get("min_arr", 0))
        max_health_score = float(args.get("max_health_score", 60.0))
        accounts = list_accounts_with_health(conn)
        filtered = [
            {
                "account_id": a["id"],
                "name": a["name"],
                "segment": a["segment"],
                "arr_usd": a["arr_usd"],
                "renewal_date": a["renewal_date"],
                "csm_name": a.get("csm_name"),
                "health_score": a.get("health_score"),
                "health_tier": a.get("health_tier"),
                "credit_utilization_pct": a.get("credit_utilization_pct"),
                "credit_wow_delta_pct": a.get("credit_wow_delta_pct"),
                "seat_utilization_pct": a.get("seat_utilization_pct"),
                "exec_sponsor_active": a.get("exec_sponsor_active"),
                "churn_risk_flag": a.get("churn_risk_flag"),
                "primary_driver": a.get("primary_driver"),
            }
            for a in accounts
            if int(a["arr_usd"]) >= min_arr
            and (
                a.get("churn_risk_flag")
                or (a.get("health_score") is not None and float(a["health_score"]) <= max_health_score)
            )
        ]
        return {
            "count": len(filtered),
            "min_arr": min_arr,
            "max_health_score": max_health_score,
            "total_at_risk_arr_usd": sum(int(a["arr_usd"]) for a in filtered),
            "accounts": filtered,
        }

    if name == "list_expansion_ready_accounts":
        accounts = list_accounts_with_health(conn, expansion_ready=True)
        items = [
            {
                "account_id": a["id"],
                "name": a["name"],
                "segment": a["segment"],
                "arr_usd": a["arr_usd"],
                "estimated_expansion_usd": max(15_000, int(round(int(a["arr_usd"]) * 0.30, -3))),
                "health_score": a["health_score"],
                "credit_utilization_pct": a["credit_utilization_pct"],
                "credit_wow_delta_pct": a["credit_wow_delta_pct"],
                "seat_utilization_pct": a["seat_utilization_pct"],
                "products_owned": a["products_owned"],
                "csm_name": a.get("csm_name"),
                "ae_name": a.get("ae_name"),
            }
            for a in accounts
        ]
        return {
            "count": len(items),
            "total_base_arr_usd": sum(int(i["arr_usd"]) for i in items),
            "estimated_expansion_pipeline_usd": sum(int(i["estimated_expansion_usd"]) for i in items),
            "accounts": items,
        }

    if name == "preview_book_rebalance":
        return compute_book_balance_plan(conn)

    if name == "get_growth_visibility_summary":
        return get_growth_visibility_summary(conn)

    if name == "propose_hubspot_action":
        if read_only:
            raise MCPToolError(
                "propose_hubspot_action is disabled in read-only DEMO_MODE.",
                code=-32001,
            )
        return _handle_propose_hubspot_action(conn, args)

    raise MCPToolError(f"Unknown MCP tool: '{name}'.", code=-32601)


def _handle_propose_hubspot_action(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    account_id = args.get("account_id")
    action_type = args.get("action_type")
    subject = args.get("subject")
    body = args.get("body")
    priority = str(args.get("priority", "MEDIUM")).upper()
    route = str(args.get("route", "mcp_agent")).strip() or "mcp_agent"

    if not account_id or not isinstance(account_id, str):
        raise MCPToolError("'account_id' (string) is required.")
    if action_type not in ALLOWED_PROPOSED_ACTION_TYPES:
        raise MCPToolError(f"'action_type' must be one of {', '.join(ALLOWED_PROPOSED_ACTION_TYPES)}.")
    if not subject or not isinstance(subject, str):
        raise MCPToolError("'subject' (string) is required.")
    if not body or not isinstance(body, str):
        raise MCPToolError("'body' (string) is required.")
    if priority not in ALLOWED_PRIORITIES:
        raise MCPToolError(f"'priority' must be one of {', '.join(ALLOWED_PRIORITIES)}.")

    account = get_account_detail(conn, account_id)
    if account is None:
        raise MCPToolError(f"Account '{account_id}' not found.")

    digest = hashlib.sha256(f"{route}:{account_id}:{action_type}:{subject}:{body}".encode("utf-8")).hexdigest()[:12]
    dedupe_key = f"mcp:{action_type}:{account_id}:{digest}"
    rsref = f"RSREF-{digest.upper()}"

    if action_type == "create_task":
        payload: dict[str, Any] = {
            "subject": subject,
            "body": f"{body} [{rsref}]",
            "due": utcnow_iso(),
            "priority": priority,
            "owner_id": account.get("csm_hubspot_owner_id"),
            "rsref": rsref,
        }
    elif action_type == "create_note":
        payload = {
            "body_html": f"<strong>{subject}</strong><br/>{body}<br/><code>{rsref}</code>",
            "rsref": rsref,
        }
    elif action_type == "create_deal":
        payload = {
            "dealname": subject,
            "amount_usd": max(15_000, int(round(int(account["arr_usd"]) * 0.25, -3))),
            "dealstage": "qualifiedtobuy",
            "owner_id": account.get("ae_hubspot_owner_id") or account.get("csm_hubspot_owner_id"),
            "description": f"{body} [{rsref}]",
            "rsref": rsref,
        }
    else:  # update_company
        payload = {
            "properties": {"cs_agent_note": f"{subject}: {body}"},
            "rsref": rsref,
        }

    action_id, created = stage_crm_action(
        conn,
        dedupe_key=dedupe_key,
        action_type=action_type,
        account_id=account_id,
        hubspot_company_id=account.get("hubspot_company_id"),
        payload=payload,
        route=route,
        routing_reason=f"Proposed via MCP tool ({route}): {subject}",
    )
    conn.commit()
    return {
        "staged": True,
        "created": created,
        "status": "pending_approval",
        "action_id": action_id,
        "dedupe_key": dedupe_key,
        "account_id": account_id,
        "action_type": action_type,
        "message": "Action staged as pending_approval. A human reviewer must approve before HubSpot execution.",
    }
