"""Repository helpers for operational tables and analytical SQL views."""

from datetime import datetime, timezone
import json
import sqlite3
from typing import Any


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def upsert_team_member(conn: sqlite3.Connection, member: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO team_members (id, name, email, role, segment, hubspot_owner_id, max_capacity_units, max_arr_usd, active)
        VALUES (:id, :name, :email, :role, :segment, :hubspot_owner_id, :max_capacity_units, :max_arr_usd, :active)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            email = excluded.email,
            role = excluded.role,
            segment = excluded.segment,
            hubspot_owner_id = excluded.hubspot_owner_id,
            max_capacity_units = excluded.max_capacity_units,
            max_arr_usd = excluded.max_arr_usd,
            active = excluded.active
        """,
        {
            "id": member["id"],
            "name": member["name"],
            "email": member["email"],
            "role": member["role"],
            "segment": member["segment"],
            "hubspot_owner_id": member["hubspot_owner_id"],
            "max_capacity_units": float(member.get("max_capacity_units", 100.0)),
            "max_arr_usd": int(member.get("max_arr_usd", 2_000_000)),
            "active": int(member.get("active", 1)),
        },
    )


def upsert_account(conn: sqlite3.Connection, account: dict[str, Any]) -> None:
    products = account.get("products_owned", [])
    products_json = products if isinstance(products, str) else json.dumps(products)
    conn.execute(
        """
        INSERT INTO accounts (
            id, name, domain, segment, industry, arr_usd, licensed_seats, monthly_credit_quota,
            products_owned, renewal_date, csm_id, ae_id, hubspot_company_id, data_provenance, updated_at
        )
        VALUES (
            :id, :name, :domain, :segment, :industry, :arr_usd, :licensed_seats, :monthly_credit_quota,
            :products_owned, :renewal_date, :csm_id, :ae_id, :hubspot_company_id, :data_provenance, :updated_at
        )
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            domain = excluded.domain,
            segment = excluded.segment,
            industry = excluded.industry,
            arr_usd = excluded.arr_usd,
            licensed_seats = excluded.licensed_seats,
            monthly_credit_quota = excluded.monthly_credit_quota,
            products_owned = excluded.products_owned,
            renewal_date = excluded.renewal_date,
            csm_id = excluded.csm_id,
            ae_id = excluded.ae_id,
            hubspot_company_id = COALESCE(excluded.hubspot_company_id, accounts.hubspot_company_id),
            data_provenance = excluded.data_provenance,
            updated_at = excluded.updated_at
        """,
        {
            "id": account["id"],
            "name": account["name"],
            "domain": account["domain"].strip().lower(),
            "segment": account["segment"],
            "industry": account["industry"],
            "arr_usd": int(account["arr_usd"]),
            "licensed_seats": int(account["licensed_seats"]),
            "monthly_credit_quota": int(account["monthly_credit_quota"]),
            "products_owned": products_json,
            "renewal_date": account["renewal_date"],
            "csm_id": account.get("csm_id"),
            "ae_id": account.get("ae_id"),
            "hubspot_company_id": account.get("hubspot_company_id"),
            "data_provenance": account.get("data_provenance", "synthetic"),
            "updated_at": utcnow_iso(),
        },
    )


def upsert_usage_snapshot(conn: sqlite3.Connection, snap: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO usage_snapshots (
            account_id, snapshot_date, active_seats, agent_runs, agent_features_used,
            agent_features_total, credits_consumed, open_p1_tickets, nps_score, event_id, ingested_at
        )
        VALUES (
            :account_id, :snapshot_date, :active_seats, :agent_runs, :agent_features_used,
            :agent_features_total, :credits_consumed, :open_p1_tickets, :nps_score, :event_id, :ingested_at
        )
        ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
            active_seats = excluded.active_seats,
            agent_runs = excluded.agent_runs,
            agent_features_used = excluded.agent_features_used,
            agent_features_total = excluded.agent_features_total,
            credits_consumed = excluded.credits_consumed,
            open_p1_tickets = excluded.open_p1_tickets,
            nps_score = excluded.nps_score,
            event_id = COALESCE(excluded.event_id, usage_snapshots.event_id),
            ingested_at = excluded.ingested_at
        """,
        {
            "account_id": snap["account_id"],
            "snapshot_date": snap["snapshot_date"],
            "active_seats": int(snap["active_seats"]),
            "agent_runs": int(snap.get("agent_runs", 0)),
            "agent_features_used": int(snap["agent_features_used"]),
            "agent_features_total": int(snap["agent_features_total"]),
            "credits_consumed": int(snap["credits_consumed"]),
            "open_p1_tickets": int(snap.get("open_p1_tickets", 0)),
            "nps_score": snap.get("nps_score"),
            "event_id": snap.get("event_id"),
            "ingested_at": utcnow_iso(),
        },
    )


def upsert_contact(conn: sqlite3.Connection, contact: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO contacts (id, account_id, name, email, title, persona_role, last_engaged_date, hubspot_contact_id)
        VALUES (:id, :account_id, :name, :email, :title, :persona_role, :last_engaged_date, :hubspot_contact_id)
        ON CONFLICT(id) DO UPDATE SET
            account_id = excluded.account_id,
            name = excluded.name,
            email = excluded.email,
            title = excluded.title,
            persona_role = excluded.persona_role,
            last_engaged_date = excluded.last_engaged_date,
            hubspot_contact_id = COALESCE(excluded.hubspot_contact_id, contacts.hubspot_contact_id)
        """,
        {
            "id": contact["id"],
            "account_id": contact["account_id"],
            "name": contact["name"],
            "email": contact["email"],
            "title": contact["title"],
            "persona_role": contact["persona_role"],
            "last_engaged_date": contact.get("last_engaged_date"),
            "hubspot_contact_id": contact.get("hubspot_contact_id"),
        },
    )


def list_accounts_with_health(
    conn: sqlite3.Connection,
    *,
    tier: str | None = None,
    segment: str | None = None,
    csm_id: str | None = None,
    expansion_ready: bool | None = None,
    churn_risk: bool | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if tier:
        clauses.append("h.health_tier = ?")
        params.append(tier)
    if segment:
        clauses.append("a.segment = ?")
        params.append(segment)
    if csm_id:
        clauses.append("a.csm_id = ?")
        params.append(csm_id)
    if expansion_ready is not None:
        clauses.append("h.expansion_ready = ?")
        params.append(1 if expansion_ready else 0)
    if churn_risk is not None:
        clauses.append("h.churn_risk_flag = ?")
        params.append(1 if churn_risk else 0)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT
            a.*,
            csm.name AS csm_name,
            csm.hubspot_owner_id AS csm_hubspot_owner_id,
            ae.name AS ae_name,
            ae.hubspot_owner_id AS ae_hubspot_owner_id,
            h.score_date,
            h.adoption_score,
            h.credit_score,
            h.coverage_score,
            h.call_signal_score,
            h.health_score,
            h.health_tier,
            h.credit_utilization_pct,
            h.credit_wow_delta_pct,
            h.seat_utilization_pct,
            h.agent_adoption_pct,
            h.exec_sponsor_active,
            h.expansion_ready,
            h.churn_risk_flag,
            h.primary_driver,
            h.explanation,
            h.computed_at
        FROM accounts a
        LEFT JOIN team_members csm ON csm.id = a.csm_id
        LEFT JOIN team_members ae ON ae.id = a.ae_id
        LEFT JOIN health_scores h ON h.account_id = a.id
        {where_sql}
        ORDER BY COALESCE(h.health_score, 0) ASC, a.arr_usd DESC
        """,
        params,
    ).fetchall()
    return [_deserialize_account_row(r) for r in rows]


def get_account_detail(conn: sqlite3.Connection, account_id: str) -> dict[str, Any] | None:
    rows = conn.execute(
        """
        SELECT
            a.*,
            csm.name AS csm_name,
            csm.hubspot_owner_id AS csm_hubspot_owner_id,
            ae.name AS ae_name,
            ae.hubspot_owner_id AS ae_hubspot_owner_id,
            h.score_date,
            h.adoption_score,
            h.credit_score,
            h.coverage_score,
            h.call_signal_score,
            h.health_score,
            h.health_tier,
            h.credit_utilization_pct,
            h.credit_wow_delta_pct,
            h.seat_utilization_pct,
            h.agent_adoption_pct,
            h.exec_sponsor_active,
            h.expansion_ready,
            h.churn_risk_flag,
            h.primary_driver,
            h.explanation,
            h.computed_at
        FROM accounts a
        LEFT JOIN team_members csm ON csm.id = a.csm_id
        LEFT JOIN team_members ae ON ae.id = a.ae_id
        LEFT JOIN health_scores h ON h.account_id = a.id
        WHERE a.id = ?
        """,
        (account_id,),
    ).fetchone()
    if rows is None:
        return None
    account = _deserialize_account_row(rows)
    account["usage_history"] = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM usage_snapshots WHERE account_id = ? ORDER BY snapshot_date ASC",
            (account_id,),
        ).fetchall()
    ]
    account["contacts"] = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM contacts WHERE account_id = ? ORDER BY persona_role, name",
            (account_id,),
        ).fetchall()
    ]
    calls = conn.execute(
        """
        SELECT
            ct.id, ct.call_date, ct.call_type, ct.title, ct.participants, ct.status,
            ct.model, ct.cost_usd, ct.latency_ms,
            ci.sentiment_score, ci.sentiment_label, ci.exec_engaged, ci.exec_participant,
            ci.products_pitched, ci.expansion_triggers, ci.churn_risks, ci.next_steps,
            ci.summary, ci.evidence_quote, ci.analyzed_at
        FROM call_transcripts ct
        LEFT JOIN call_insights ci ON ci.call_id = ct.id
        WHERE ct.account_id = ?
        ORDER BY ct.call_date DESC
        """,
        (account_id,),
    ).fetchall()
    parsed_calls: list[dict[str, Any]] = []
    for c in calls:
        d = dict(c)
        for col in ("participants", "products_pitched", "expansion_triggers", "churn_risks", "next_steps"):
            if d.get(col):
                d[col] = json.loads(d[col])
            else:
                d[col] = []
        d["exec_engaged"] = bool(d["exec_engaged"]) if d.get("exec_engaged") is not None else False
        parsed_calls.append(d)
    account["calls"] = parsed_calls
    account["crm_actions"] = [
        _deserialize_crm_action(r)
        for r in conn.execute(
            "SELECT * FROM crm_actions WHERE account_id = ? ORDER BY id DESC",
            (account_id,),
        ).fetchall()
    ]
    return account


def _deserialize_account_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["products_owned"] = json.loads(d["products_owned"]) if d.get("products_owned") else []
    d["explanation"] = json.loads(d["explanation"]) if d.get("explanation") else []
    for flag in ("exec_sponsor_active", "expansion_ready", "churn_risk_flag"):
        if d.get(flag) is not None:
            d[flag] = bool(d[flag])
    return d


def _deserialize_crm_action(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = json.loads(d["payload"]) if d.get("payload") else {}
    return d


def list_team_members(conn: sqlite3.Connection, *, role: str | None = None) -> list[dict[str, Any]]:
    if role:
        rows = conn.execute(
            "SELECT * FROM team_members WHERE active = 1 AND role = ? ORDER BY id",
            (role,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM team_members WHERE active = 1 ORDER BY role, id").fetchall()
    return [dict(r) for r in rows]


def get_webhook_event(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM webhook_events WHERE event_id = ?", (event_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["result"] = json.loads(d["result"])
    return d


def save_webhook_event(conn: sqlite3.Connection, event_id: str, source: str, result: dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO webhook_events (event_id, source, received_at, result) VALUES (?, ?, ?, ?)",
        (event_id, source, utcnow_iso(), json.dumps(result)),
    )
