"""Human-in-the-loop HubSpot CRM Sync & Action Queue.

Every outbound CRM mutation (company health sync, CSM owner rebalance, expansion deal,
risk task, executive brief note) is planned first as `pending_approval` with its exact
frozen payload and a deterministic `dedupe_key`.

Only actions explicitly approved by a human are sent when `execute_approved_actions` runs,
and only when `HUBSPOT_ALLOW_WRITES=true`. Ambiguous POST failures are marked
`needs_reconciliation` and checked against HubSpot by `RSREF` token before any retry.
"""

from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any

from app.integrations.hubspot.client import HubSpotClient
from app.integrations.hubspot.errors import HubSpotError
from app.integrations.hubspot.models import CompanyWrite
from app.services.book_balancing import compute_book_balance_plan
from app.services.routing import evaluate_post_sales_routes
from app.storage.repository import list_accounts_with_health, utcnow_iso


def _rsref_token(dedupe_key: str) -> str:
    digest = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:12].upper()
    return f"RSREF-{digest}"


def stage_crm_action(
    conn: sqlite3.Connection,
    *,
    dedupe_key: str,
    action_type: str,
    account_id: str,
    hubspot_company_id: str | None,
    payload: dict[str, Any],
    route: str,
    routing_reason: str,
    depends_on: int | None = None,
) -> tuple[int, bool]:
    """Idempotently stage a pending_approval CRM action. Returns (action_id, created)."""
    existing = conn.execute("SELECT id FROM crm_actions WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
    if existing is not None:
        return int(existing["id"]), False
    cur = conn.execute(
        """
        INSERT INTO crm_actions (
            dedupe_key, action_type, account_id, hubspot_company_id, depends_on,
            payload, route, routing_reason, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', ?)
        """,
        (
            dedupe_key,
            action_type,
            account_id,
            hubspot_company_id,
            depends_on,
            json.dumps(payload),
            route,
            routing_reason,
            utcnow_iso(),
        ),
    )
    return int(cur.lastrowid), True


def plan_crm_actions(
    conn: sqlite3.Connection,
    *,
    include_health_sync: bool = True,
    include_rebalance: bool = True,
) -> dict[str, Any]:
    accounts = {a["id"]: a for a in list_accounts_with_health(conn)}
    routes = evaluate_post_sales_routes(conn)
    created_ids: list[int] = []
    skipped_existing = 0

    def add(**kwargs: Any) -> int:
        nonlocal skipped_existing
        aid, created = stage_crm_action(conn, **kwargs)
        if created:
            created_ids.append(aid)
        else:
            skipped_existing += 1
        return aid

    # 1. Sync CS health & AI credit properties onto HubSpot Company records
    if include_health_sync:
        for acc in accounts.values():
            if acc.get("health_score") is None:
                continue
            dedupe_key = f"health_sync:{acc['id']}:{acc['score_date']}"
            add(
                dedupe_key=dedupe_key,
                action_type="update_company",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                payload={
                    "properties": {
                        "cs_health_score": str(acc["health_score"]),
                        "cs_health_tier": acc["health_tier"],
                        "cs_credit_utilization_pct": str(acc["credit_utilization_pct"]),
                        "cs_expansion_ready": str(bool(acc["expansion_ready"])).lower(),
                    }
                },
                route="health_sync",
                routing_reason=f"Sync {acc['score_date']} SQL health score ({acc['health_score']}/100, {acc['health_tier']}) to HubSpot.",
            )

    # 2. Plan expansion routing, churn escalations, and executive coverage tasks
    for r in routes:
        acc = accounts[r["account_id"]]
        score_date = acc.get("score_date") or utcnow_iso()[:10]
        if r["route"] == "expansion_routing":
            deal_key = f"expansion_deal:{acc['id']}:{score_date}"
            token = _rsref_token(deal_key)
            deal_id = add(
                dedupe_key=deal_key,
                action_type="create_deal",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                payload={
                    "dealname": f"{acc['name']} - AI Credit & Seat Expansion",
                    "amount_usd": r["estimated_expansion_usd"],
                    "dealstage": "qualifiedtobuy",
                    "owner_id": r["hubspot_owner_id"],
                    "description": f"{r['reason']} [{token}]",
                    "rsref": token,
                },
                route="expansion_routing",
                routing_reason=r["reason"],
            )
            task_key = f"expansion_task:{acc['id']}:{score_date}"
            task_token = _rsref_token(task_key)
            add(
                dedupe_key=task_key,
                action_type="create_task",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                depends_on=deal_id,
                payload={
                    "subject": f"Expansion Ready: {acc['name']} ({acc['credit_utilization_pct']}% AI credit burn)",
                    "body": f"{r['reason']} [{task_token}]",
                    "due": r["due_date"],
                    "priority": r["priority"],
                    "owner_id": r["hubspot_owner_id"],
                    "rsref": task_token,
                },
                route="expansion_routing",
                routing_reason=r["reason"],
            )
        elif r["route"] == "churn_escalation":
            note_key = f"churn_note:{acc['id']}:{score_date}"
            note_token = _rsref_token(note_key)
            add(
                dedupe_key=note_key,
                action_type="create_note",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                payload={
                    "body_html": (
                        f"<strong>RetentionSignal Churn Risk Brief ({acc['health_score']}/100)</strong><br/>"
                        f"{r['reason']}<br/>"
                        + "<br/>".join(acc.get("explanation", []))
                        + f"<br/><code>{note_token}</code>"
                    ),
                    "rsref": note_token,
                },
                route="churn_escalation",
                routing_reason=r["reason"],
            )
            task_key = f"churn_task:{acc['id']}:{score_date}"
            task_token = _rsref_token(task_key)
            add(
                dedupe_key=task_key,
                action_type="create_task",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                payload={
                    "subject": f"URGENT Save Playbook: {acc['name']} (Health {acc['health_score']}/100)",
                    "body": f"{r['reason']} [{task_token}]",
                    "due": r["due_date"],
                    "priority": "HIGH",
                    "owner_id": r["hubspot_owner_id"],
                    "rsref": task_token,
                },
                route="churn_escalation",
                routing_reason=r["reason"],
            )
        elif r["route"] == "exec_coverage":
            task_key = f"exec_gap_task:{acc['id']}:{score_date}"
            task_token = _rsref_token(task_key)
            add(
                dedupe_key=task_key,
                action_type="create_task",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                payload={
                    "subject": f"Multi-Thread Exec Sponsor: {acc['name']}",
                    "body": f"{r['reason']} [{task_token}]",
                    "due": r["due_date"],
                    "priority": "MEDIUM",
                    "owner_id": r["hubspot_owner_id"],
                    "rsref": task_token,
                },
                route="exec_coverage",
                routing_reason=r["reason"],
            )

    # 3. Plan CSM book-balancing owner reassignments + handoff tasks
    if include_rebalance:
        rebalance = compute_book_balance_plan(conn)
        for p in rebalance["proposals"]:
            acc = accounts[p["account_id"]]
            rebal_key = f"book_rebalance:{acc['id']}:{p['to_csm_id']}"
            owner_action_id = add(
                dedupe_key=rebal_key,
                action_type="update_company",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                payload={
                    "properties": {"hubspot_owner_id": p["to_hubspot_owner_id"]},
                    "target_csm_id": p["to_csm_id"],
                    "target_csm_name": p["to_csm_name"],
                },
                route="book_rebalance",
                routing_reason=p["reason"],
            )
            handoff_key = f"book_rebalance_task:{acc['id']}:{p['to_csm_id']}"
            handoff_token = _rsref_token(handoff_key)
            add(
                dedupe_key=handoff_key,
                action_type="create_task",
                account_id=acc["id"],
                hubspot_company_id=acc.get("hubspot_company_id"),
                depends_on=owner_action_id,
                payload={
                    "subject": f"CSM Handoff: {acc['name']} ({p['from_csm_name']} -> {p['to_csm_name']})",
                    "body": f"{p['reason']} [{handoff_token}]",
                    "due": utcnow_iso(),
                    "priority": "MEDIUM",
                    "owner_id": p["to_hubspot_owner_id"],
                    "rsref": handoff_token,
                },
                route="book_rebalance",
                routing_reason=p["reason"],
            )

    conn.commit()
    return {
        "created_count": len(created_ids),
        "created_ids": created_ids,
        "skipped_existing": skipped_existing,
    }


def list_crm_actions(conn: sqlite3.Connection, *, status: str | None = None, route: str | None = None) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("c.status = ?")
        params.append(status)
    if route:
        clauses.append("c.route = ?")
        params.append(route)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT c.*, a.name AS account_name, a.segment AS account_segment, a.arr_usd AS account_arr_usd
        FROM crm_actions c
        JOIN accounts a ON a.id = c.account_id
        {where_sql}
        ORDER BY c.id ASC
        """,
        params,
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        out.append(d)
    return out


def review_crm_action(
    conn: sqlite3.Connection,
    action_id: int,
    *,
    decision: str,
    reviewed_by: str,
    review_note: str | None = None,
) -> dict[str, Any] | None:
    if decision not in ("approved", "rejected"):
        raise ValueError("Decision must be 'approved' or 'rejected'.")
    row = conn.execute("SELECT * FROM crm_actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        return None
    if row["status"] not in ("pending_approval", "needs_reconciliation", "failed"):
        raise ValueError(f"Action {action_id} cannot be reviewed from status '{row['status']}'.")
    conn.execute(
        """
        UPDATE crm_actions
        SET status = ?, reviewed_by = ?, reviewed_at = ?, review_note = ?
        WHERE id = ?
        """,
        (decision, reviewed_by, utcnow_iso(), review_note, action_id),
    )
    conn.commit()
    updated = dict(conn.execute("SELECT * FROM crm_actions WHERE id = ?", (action_id,)).fetchone())
    updated["payload"] = json.loads(updated["payload"])
    return updated


def execute_approved_actions(
    conn: sqlite3.Connection,
    hubspot: HubSpotClient,
    *,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """Execute only human-approved actions in dependency order, with RSREF reconciliation."""
    rows = conn.execute(
        """
        SELECT * FROM crm_actions
        WHERE status IN ('approved', 'needs_reconciliation')
        ORDER BY COALESCE(depends_on, 0) ASC, id ASC
        """
    ).fetchall()

    succeeded: list[int] = []
    failed: list[dict[str, Any]] = []
    reconciled: list[int] = []
    skipped_dependency: list[int] = []

    for row in rows:
        action_id = int(row["id"])
        if int(row["attempts"]) >= max_attempts:
            continue
        if row["depends_on"] is not None:
            dep = conn.execute("SELECT status FROM crm_actions WHERE id = ?", (row["depends_on"],)).fetchone()
            if dep is None or dep["status"] != "succeeded":
                skipped_dependency.append(action_id)
                continue

        payload = json.loads(row["payload"])
        company_id = row["hubspot_company_id"]
        if not company_id:
            acc = conn.execute("SELECT hubspot_company_id FROM accounts WHERE id = ?", (row["account_id"],)).fetchone()
            company_id = acc["hubspot_company_id"] if acc else None

        if not company_id:
            conn.execute(
                "UPDATE crm_actions SET status = 'failed', attempts = attempts + 1, last_error = ? WHERE id = ?",
                ("Account has no hubspot_company_id mapped.", action_id),
            )
            failed.append({"id": action_id, "error": "Account has no hubspot_company_id mapped."})
            continue

        # Reconcile prior ambiguous POST via RSREF token before sending another POST
        if row["status"] == "needs_reconciliation" and payload.get("rsref"):
            token = payload["rsref"]
            existing_ids: list[str] = []
            if row["action_type"] == "create_note":
                existing_ids = hubspot.find_notes_with_token(token)
            elif row["action_type"] == "create_task":
                existing_ids = hubspot.find_tasks_with_token(token)
            elif row["action_type"] == "create_deal":
                existing_ids = hubspot.find_deals_with_token(token)
            if existing_ids:
                conn.execute(
                    """
                    UPDATE crm_actions
                    SET status = 'succeeded', hubspot_object_id = ?, executed_at = ?, last_error = NULL
                    WHERE id = ?
                    """,
                    (existing_ids[0], utcnow_iso(), action_id),
                )
                reconciled.append(action_id)
                succeeded.append(action_id)
                continue

        try:
            obj_id = _dispatch_hubspot_action(hubspot, row["action_type"], company_id, payload)
            # Keep local account CSM owner in sync after approved book_rebalance executes
            if row["route"] == "book_rebalance" and row["action_type"] == "update_company" and payload.get("target_csm_id"):
                conn.execute(
                    "UPDATE accounts SET csm_id = ?, updated_at = ? WHERE id = ?",
                    (payload["target_csm_id"], utcnow_iso(), row["account_id"]),
                )
            conn.execute(
                """
                UPDATE crm_actions
                SET status = 'succeeded', attempts = attempts + 1, hubspot_object_id = ?,
                    executed_at = ?, last_error = NULL
                WHERE id = ?
                """,
                (obj_id, utcnow_iso(), action_id),
            )
            succeeded.append(action_id)
        except HubSpotError as exc:
            next_status = "needs_reconciliation" if exc.ambiguous else "failed"
            conn.execute(
                "UPDATE crm_actions SET status = ?, attempts = attempts + 1, last_error = ? WHERE id = ?",
                (next_status, exc.message, action_id),
            )
            failed.append({"id": action_id, "status": next_status, "error": exc.message})

    conn.commit()
    return {
        "succeeded_count": len(succeeded),
        "succeeded_ids": succeeded,
        "reconciled_ids": reconciled,
        "failed_count": len(failed),
        "failed": failed,
        "skipped_dependency_ids": skipped_dependency,
    }


def _dispatch_hubspot_action(
    hubspot: HubSpotClient, action_type: str, company_id: str, payload: dict[str, Any]
) -> str:
    if action_type == "update_company":
        company = hubspot.update_company(company_id, CompanyWrite(properties=payload["properties"]))
        return company.id
    if action_type == "create_note":
        return hubspot.create_note(company_id, payload["body_html"], datetime.now(timezone.utc))
    if action_type == "create_task":
        due_raw = payload.get("due")
        due_dt = datetime.fromisoformat(due_raw.replace("Z", "+00:00")) if due_raw else datetime.now(timezone.utc)
        return hubspot.create_task(
            company_id,
            subject=payload["subject"],
            body=payload["body"],
            due=due_dt,
            priority=payload.get("priority", "MEDIUM"),
            owner_id=payload.get("owner_id"),
        )
    if action_type == "create_deal":
        return hubspot.create_deal(
            company_id,
            dealname=payload["dealname"],
            amount_usd=int(payload["amount_usd"]),
            dealstage=payload.get("dealstage", "qualifiedtobuy"),
            description=payload["description"],
            owner_id=payload.get("owner_id"),
        )
    raise ValueError(f"Unsupported CRM action_type: {action_type}")
