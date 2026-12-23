# RetentionSignal AI — System Architecture & Technical Reference

This document details the SQL lineage, customer health scoring formula, post-sales workflow routing, CSM book-balancing algorithm, human-in-the-loop HubSpot CRM sync, REST API endpoints, and MCP tool schemas.

---

## 1. End-to-End Architecture

```mermaid
flowchart LR
    subgraph Sources["Post-Sales Signals"]
        T["Product & AI Credit Telemetry<br/>(POST /webhooks/telemetry)"]
        C["Customer Call Transcripts<br/>(POST /webhooks/calls)"]
        S["Synthetic B2B SaaS Dataset<br/>(data/synthetic/*.json)"]
    end

    subgraph Storage["SQLite Operational + Analytical Layer"]
        RAW["accounts · usage_snapshots<br/>contacts · call_transcripts · team_members"]
        AI["Claude SDK / Deterministic Offline<br/>Call Analyzer -> call_insights"]
        SQL["Ordered ANSI SQL Views<br/>01_stg_usage -> 02_stg_contact<br/>-> 03_stg_call -> 04_mart_customer_health"]
        HS_TBL["health_scores + data_quality_checks"]
    end

    subgraph Workflows["Deterministic GTM Engines"]
        BAL["CSM Book Balancing<br/>(Capacity + 30d Renewal Freeze)"]
        RTE["Post-Sales Routing<br/>(Expansion AE · Churn · Exec Gap)"]
        CRM["Human-in-the-Loop CRM Queue<br/>(pending_approval -> approved -> execute)"]
    end

    subgraph Surfaces["Consumers"]
        HS["HubSpot CRM API (2026-09)<br/>RSREF Reconciliation"]
        MCP["MCP JSON-RPC 2.0 Server<br/>(stdio + POST /mcp)"]
        UI["Streamlit 4-View Console<br/>(Pure API Client)"]
    end

    T --> RAW
    C --> RAW
    S --> RAW
    RAW --> AI --> SQL --> HS_TBL
    HS_TBL --> BAL --> CRM
    HS_TBL --> RTE --> CRM
    CRM --> HS
    HS_TBL --> MCP
    CRM --> MCP
    HS_TBL --> UI
```

---

## 2. SQL Analytical Lineage

All health metrics are calculated transparently in ordered ANSI SQL views (`sql/models/01..04.sql`) executed locally on SQLite, with a Snowflake-native mirror (`QUALIFY`, `COUNT_IF`, `LEAST`/`GREATEST`) provided in `sql/snowflake/customer_health_mart.snowflake.sql`.

| Order | View | Purpose |
| :--- | :--- | :--- |
| 01 | `stg_usage_metrics` | Uses `ROW_NUMBER()` and `LAG()` window functions to compute latest seat utilization %, AI agent feature breadth %, monthly AI credit quota burn %, and week-over-week (WoW) AI credit delta %. |
| 02 | `stg_contact_coverage` | Aggregates stakeholder roles per account: active executive sponsors (`exec_sponsor` with `last_engaged_date`), champions, and key stakeholder depth. |
| 03 | `stg_call_signals` | Aggregates structured `call_insights`: average & latest sentiment, executive attendance on calls, count of calls with expansion triggers, churn risks, and product pitches. |
| 04 | `mart_customer_health` | Computes the 4 bounded 0–100 pillars, weighted composite score, tier, `expansion_ready`, and `churn_risk_flag`. |

### Health Scoring Formula (0–100)

$$\text{health\_score} = 0.30 \cdot \text{adoption} + 0.30 \cdot \text{credit} + 0.20 \cdot \text{coverage} + 0.20 \cdot \text{call\_signal}$$

1. **Product & AI Agent Adoption (30%)**
   `clamp(0, 100, 0.50 * min(100, seat_utilization_pct) + 0.50 * min(100, agent_adoption_pct) - 12 * open_p1_tickets)`
2. **AI Credit Consumption Velocity (30%)**
   Base tier from monthly quota burn (`>=85%`: 95, `>=60%`: 82, `>=35%`: 62, `<35%`: 30) + WoW momentum (`>=+10%`: +8, `<=-20%`: -25, `<=-10%`: -12), clamped to `[0, 100]`.
3. **Executive & Stakeholder Coverage (20%)**
   `clamp(0, 100, 45 if active_exec_sponsor >= 1 else 0 + 30 if champion >= 1 else 0 + min(25, key_stakeholders * 8.5))`
4. **Customer Call Signals (20%)**
   `clamp(0, 100, avg_call_sentiment + (8 if any_exec_on_calls else -5) + (7 if expansion_triggers > 0 else 0) - (15 if churn_risks > 0 else 0))`

### Classification & Automated Signals

- **Health Tiers:** `healthy` (`>= 75.0`), `watch` (`52.0 – 74.99`), `at_risk` (`< 52.0`).
- **`expansion_ready = 1`:** `health_score >= 75.0` AND (`credit_utilization_pct >= 80%` OR `seat_utilization_pct >= 85%`) AND (`calls_with_expansion_triggers >= 1` OR `credit_wow_delta_pct >= 12%`).
- **`churn_risk_flag = 1`:** `health_score < 52.0` OR `credit_wow_delta_pct <= -20%` OR `open_p1_tickets >= 2` OR `calls_with_churn_risks >= 1`.

### Automated Data Quality Assertions (`app/services/data_quality.py`)

Executed automatically on every `recompute_health_scores` run:
1. `health_score_completeness` *(critical)* — every account has a materialized `health_scores` row.
2. `score_bounds_0_to_100` *(critical)* — all pillar & composite scores within `[0, 100]`.
3. `weighted_formula_reconciliation` *(critical)* — stored `health_score` matches exact `0.30/0.30/0.20/0.20` formula within `0.05pt`.
4. `usage_telemetry_presence` *(critical)* — every account has at least one usage snapshot.
5. `contract_baseline_invariants` *(critical)* — positive licensed seats & credit quotas, non-negative ARR.
6. `active_owner_referential_integrity` *(critical)* — assigned CSMs/AEs map to active `team_members`.
7. `enterprise_exec_sponsor_hygiene` *(warning)* — flags enterprise accounts lacking an active executive sponsor.

---

## 3. CSM Book Balancing & Post-Sales Routing

### Workload Formula (`app/services/book_balancing.py`)

$$\text{load\_units} = (\text{segment\_base} + \frac{\text{ARR}}{25{,}000}) \times \text{risk\_multiplier}$$

- Segment base: `enterprise = 18`, `mid_market = 11`, `growth = 6`.
- Risk multiplier: `at_risk = 1.45x`, `watch = 1.20x`, `healthy = 1.00x`.
- **Step 1:** Assigns unowned accounts to the segment-compatible CSM with the lowest projected utilization.
- **Step 2:** Rebalances any CSM exceeding `90%` capacity by transferring healthy/watch accounts whose `renewal_date` is **> 30 days away** (renewal-proximity freeze prevents disrupting accounts in active renewal negotiations).

### Routing Rules (`app/services/routing.py`)

| Route | Trigger | Owner Role | Priority | HubSpot Actions Planned |
| :--- | :--- | :--- | :--- | :--- |
| `expansion_routing` | `expansion_ready == True` | Segment Expansion AE | `HIGH` | `create_deal` (est. 30% ARR) + dependent `create_task` |
| `churn_escalation` | `churn_risk_flag == True` | Account CSM | `HIGH` | `create_note` (HTML brief) + `create_task` (24h due) |
| `exec_coverage` | `segment in (enterprise, mid_market)` & `exec_sponsor_active == False` | Account CSM | `MEDIUM` | `create_task` (multi-threading playbook) |
| `book_rebalance` | Book-balancing proposal | Target CSM | `MEDIUM` | `update_company` (`hubspot_owner_id`) + dependent handoff `create_task` |
| `health_sync` | Every scored account | N/A | N/A | `update_company` (`cs_health_score`, `cs_health_tier`, `cs_credit_utilization_pct`, `cs_expansion_ready`) |

---

## 4. HubSpot Safety & Reconciliation

- **Human-in-the-loop by default:** `plan_crm_actions` freezes exact JSON payloads as `pending_approval` with deterministic `dedupe_key`.
- **Two safety gates:** An action executes ONLY when (a) a human marks it `approved` AND (b) `HUBSPOT_ALLOW_WRITES=true`.
- **Dependency ordering:** Child tasks (e.g., expansion AE task depending on expansion deal) are skipped until their parent action reaches `succeeded`.
- **RSREF Reconciliation:** Non-idempotent `POST` calls (`/notes`, `/tasks`, `/deals`) are never blindly retried on timeout/5xx. Instead they transition to `needs_reconciliation`. On the next run, RetentionSignal searches HubSpot for the embedded `RSREF-<12HEX>` token first — recovering the object ID without creating duplicates if the original POST actually landed.

---

## 5. REST API Reference

| Method | Endpoint | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | Public | Health status, active mode, scored account counts |
| `GET` | `/accounts` | Public | List accounts (filters: `tier`, `segment`, `csm_id`, `expansion_ready`, `churn_risk`) |
| `GET` | `/accounts/{account_id}` | Public | Full Account 360 (scores, usage history, contacts, calls, CRM actions) |
| `POST` | `/accounts/ingest-synthetic` | `X-API-Key` | Idempotently load synthetic dataset + refresh health scores |
| `POST` | `/accounts/recompute-health` | `X-API-Key` | Re-apply SQL models, materialize `health_scores`, run DQ gates |
| `POST` | `/accounts/{account_id}/usage` | `X-API-Key` | Record usage snapshot and optionally refresh health scores |
| `GET` | `/calls` | Public | List call transcripts & structured insights |
| `POST` | `/calls` | `X-API-Key` | Ingest a single call transcript with content-hash deduplication |
| `POST` | `/calls/analyze` | `X-API-Key` | Analyze pending calls (`mode`: `auto`, `claude`, `deterministic`) |
| `GET` | `/workflows/book-balance` | Public | Preview CSM book-balancing plan & before/after utilization |
| `GET` | `/workflows/routes` | Public | Preview post-sales expansion, churn, and exec coverage routes |
| `GET` | `/growth/summary` | Public | CS Leadership growth visibility, ARR by tier, product pitches |
| `GET` | `/crm/actions` | Public | List HubSpot CRM action queue (filters: `status`, `route`) |
| `POST` | `/crm/plan` | `X-API-Key` | Stage pending HubSpot actions idempotently |
| `POST` | `/crm/actions/{id}/approve` | `X-API-Key` | Human approval of a staged CRM action |
| `POST` | `/crm/actions/{id}/reject` | `X-API-Key` | Human rejection of a staged CRM action |
| `POST` | `/crm/execute` | `X-API-Key` | Execute approved actions in dependency order via HubSpot API |
| `POST` | `/webhooks/telemetry` | HMAC-SHA256 | Ingest signed product/credit telemetry (64 KB limit, atomic idempotency) |
| `POST` | `/webhooks/calls` | HMAC-SHA256 | Ingest signed call transcript webhook |
| `GET` | `/monitoring/summary` | Public | HubSpot endpoint latencies, Claude spend, webhooks, DQ summary, runs |
| `GET` | `/monitoring/data-quality` | Public | Latest automated SQL data quality assertions |
| `GET` | `/mcp/tools` | Public | MCP server metadata & JSON schemas for all 6 CSM tools |
| `POST` | `/mcp` | Public* | JSON-RPC 2.0 MCP endpoint (`initialize`, `tools/list`, `tools/call`; blocked in `DEMO_MODE`) |

---

## 6. MCP Tool Schemas (`mcp_server/`)

The MCP server exposes identical JSON-RPC 2.0 tools over stdio (`python -m mcp_server.server`) and HTTP (`POST /mcp`):

1. `get_account_health_brief(account_id: str)` — Account 360 health breakdown, usage trend, contacts, call quotes, CRM actions.
2. `list_at_risk_accounts(min_arr: int = 0, max_health_score: float = 60)` — Filter accounts flagged for churn risk or below score threshold.
3. `list_expansion_ready_accounts()` — Expansion-ready accounts with assigned Expansion AE and estimated pipeline.
4. `preview_book_rebalance()` — Before/after CSM utilization and proposed reassignments.
5. `get_growth_visibility_summary()` — Executive portfolio ARR, product ownership vs. call pitches, and exec engagement.
6. `propose_hubspot_action(account_id, action_type, subject, body, priority="MEDIUM", route="mcp_agent")` — Stages a `pending_approval` CRM action (refused in read-only `DEMO_MODE`; never bypasses human approval).
