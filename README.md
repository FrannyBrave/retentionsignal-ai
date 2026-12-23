# RetentionSignal AI

**Post-Sales GTM Engineering Platform** for B2B SaaS Customer Success — combining SQL-driven customer health scoring, AI credit consumption velocity, Claude call transcript intelligence, deterministic CSM book balancing, human-in-the-loop HubSpot CRM automation, and a CSM-facing MCP server.

Built to run **100% locally with zero credentials and zero paid API calls** in demo/test mode, while supporting live HubSpot CRM (`2026-09`) and Anthropic Claude SDK integrations when explicitly opted in.

---

## Architecture

```mermaid
flowchart TB
    A["Usage & AI Credit Webhooks<br/>(HMAC-SHA256 · Idempotent)"] --> DB[("SQLite + ANSI SQL Views<br/>(Snowflake DDL mirror included)")]
    B["Call Transcripts<br/>(Webhook / Batch)"] --> CA["Call Analyzer<br/>Claude SDK (opt-in, budget-capped)<br/>or Deterministic Offline ($0.00)"]
    CA --> DB
    DB --> DQ["SQL Health Mart + 7 Automated<br/>Data Quality Assertions"]
    DQ --> BAL["CSM Book Balancing<br/>(Capacity Load + 30d Renewal Freeze)"]
    DQ --> RTE["Post-Sales Routing<br/>(Expansion AE · Churn · Exec Gap)"]
    BAL --> QUEUE["Human-in-the-Loop CRM Queue<br/>(pending_approval -> approved)"]
    RTE --> QUEUE
    QUEUE -->|"HUBSPOT_ALLOW_WRITES=true<br/>+ RSREF Reconciliation"| HS["HubSpot CRM API (2026-09)"]
    DQ --> MCP["CSM MCP Server (JSON-RPC 2.0)<br/>stdio (Claude Code/Cursor) + HTTP /mcp"]
    QUEUE --> MCP
    DQ --> UI["Streamlit 4-View Console<br/>(Pure FastAPI Client)"]
```

---

## What It Solves

| Post-Sales GTM Challenge | How RetentionSignal AI Handles It |
| :--- | :--- |
| **Black-box health scores CSMs don't trust** | 4 transparent SQL pillars (`sql/models/01..04.sql`): **30% Product/Agent Adoption**, **30% AI Credit Velocity (WoW)**, **20% Executive & Stakeholder Coverage**, **20% Call Signals**, with line-by-line explanations and 7 automated SQL data quality gates. |
| **Unstructured call transcripts hiding expansion & churn** | `ClaudeCallAnalyzer` (official `anthropic` SDK, structured Pydantic output, per-run USD budget guard, content-hash deduplication) + `DeterministicCallAnalyzer` offline fallback (`$0.00`) extracting sentiment, exec presence, products pitched, and verbatim quotes. |
| **Overloaded CSM books & disruptive reassignments** | Deterministic workload model weighting segment, ARR, and health risk (`at_risk=1.45x`). Automatically places unassigned accounts and rebalances overloaded CSMs (`>90%` capacity) while enforcing a **30-day renewal freeze** (synthetic spread drops `110.0% -> 17.0%`). |
| **Unsafe CRM automation & duplicate HubSpot records** | Every mutation (`update_company`, `create_note`, `create_task`, `create_deal`) is staged with a frozen payload as `pending_approval`. Requires human approval + `HUBSPOT_ALLOW_WRITES=true`, executes in `depends_on` order, and reconciles ambiguous `POST` failures via `RSREF` token search. |
| **CSMs switching tabs across BI, Gong, and HubSpot** | Built-in **MCP Server** (`mcp_server/`) exposing 6 CSM tools over stdio & HTTP — including `propose_hubspot_action`, which stages `pending_approval` actions without bypassing human review. |

---

## Verified Test & Benchmark Results

All checks run locally without external credentials or network calls:

- **Lint (`ruff check app mcp_server ui scripts tests`):** `All checks passed!`
- **Automated Test Suite (`pytest`):** **21 passed in 0.57s** covering SQL health math, positive & negative data quality gates, book balancing & 30-day renewal freeze, post-sales routing, Claude SDK mocking & budget cap, HubSpot retries & `RSREF` reconciliation, HMAC webhook security & concurrency, MCP stdio/HTTP tools, UI client, and `DEMO_MODE` read-only enforcement.
- **Concurrent HMAC Webhook Load & Idempotency Gate (`scripts/load_test_webhooks.py`):**
  - `200` requests @ `25` concurrency (`25%` duplicate `event_id`s, `10%` invalid HMAC signatures)
  - **0** server errors (`5xx`)
  - **20 / 20** invalid HMAC signatures rejected (`401`)
  - **135 / 135** unique valid events stored atomically (`45` concurrent duplicates caught cleanly)
  - Throughput: **594.4 req/s** | Latency: **p50 36.71ms · p95 56.76ms · p99 61.33ms**

---

## Quickstart (Zero Credentials Required)

### 1. Install dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
```

### 2. Run in Read-Only Demo Mode (Instant Snapshot)

The repository includes a pre-built deterministic snapshot (`data/demo/demo_snapshot.sql`) covering 12 B2B SaaS accounts ($2.23M ARR), 36 weekly usage snapshots, 27 stakeholder contacts, 9 analyzed customer calls, 3 book-rebalance proposals, and 36 staged CRM actions.

```bash
# Terminal 1 — FastAPI backend (read-only demo mode)
DEMO_MODE=true uvicorn app.main:app --port 8011

# Terminal 2 — Streamlit 4-View Console (talks to API)
RETENTIONSIGNAL_API_URL=http://localhost:8011 streamlit run ui/streamlit_app.py --server.port 8502
```

Or launch Streamlit standalone (boots FastAPI in-process in `DEMO_MODE=true` automatically):

```bash
streamlit run ui/streamlit_app.py --server.port 8502
```

### 3. Run with Docker Compose

```bash
docker compose up --build
# API: http://localhost:8011/docs
# UI:  http://localhost:8502
```

### 4. Local Read/Write Development (Optional Live HubSpot / Claude)

```bash
cp .env.example .env
# Set ADMIN_API_KEY and WEBHOOK_SECRET for local write endpoints
# Optionally set HUBSPOT_ACCESS_TOKEN (+ HUBSPOT_ALLOW_WRITES=true) and ANTHROPIC_API_KEY (+ CLAUDE_ANALYSIS_ENABLED=true)
uvicorn app.main:app --reload --port 8011
```

Rebuild the demo snapshot at any time:

```bash
python scripts/build_demo_snapshot.py
```

---

## Connecting the CSM MCP Server (Claude Code / Cursor)

Add the stdio MCP server to your Claude Code or Cursor MCP configuration:

```json
{
  "mcpServers": {
    "retentionsignal": {
      "command": "/path/to/retentionsignal-ai/.venv/bin/python",
      "args": ["-m", "mcp_server.server"],
      "cwd": "/path/to/retentionsignal-ai",
      "env": {
        "DEMO_MODE": "true"
      }
    }
  }
}
```

Available MCP tools:
1. `get_account_health_brief(account_id)`
2. `list_at_risk_accounts(min_arr=0, max_health_score=60)`
3. `list_expansion_ready_accounts()`
4. `preview_book_rebalance()`
5. `get_growth_visibility_summary()`
6. `propose_hubspot_action(account_id, action_type, subject, body, priority="MEDIUM", route="mcp_agent")` *(stages `pending_approval`; disabled when `DEMO_MODE=true`)*

---

## Verification Commands

```bash
ruff check app mcp_server ui scripts tests
pytest -v
python scripts/load_test_webhooks.py --in-process --total-requests 200 --concurrency 25 --duplicate-ratio 0.25 --invalid-sig-ratio 0.10 --check-gates
```

---

## Project Layout

```text
retentionsignal-ai/
├── app/
│   ├── api/                # FastAPI routes, HMAC + admin key auth, deps
│   ├── integrations/
│   │   ├── claude/         # Official Anthropic SDK + Deterministic offline analyzer
│   │   └── hubspot/        # HubSpot 2026-09 client, typed errors, Pydantic models
│   ├── services/           # Health scoring, DQ gates, book balancing, routing, CRM sync, growth visibility
│   └── storage/            # SQLite schema, WAL connections, repository helpers
├── sql/
│   ├── models/             # Ordered ANSI SQL staging & customer health mart views (01..04)
│   └── snowflake/          # Snowflake-native DDL mirror (QUALIFY, COUNT_IF, LEAST/GREATEST)
├── mcp_server/             # JSON-RPC 2.0 MCP server (stdio + shared FastAPI HTTP handler)
├── ui/                     # Streamlit 4-view console (pure HTTP/in-process API client)
├── data/
│   ├── synthetic/          # 12 B2B SaaS accounts, 36 usage snapshots, 27 contacts, 9 call transcripts
│   └── demo/               # Pre-built read-only demo_snapshot.sql
├── scripts/                # build_demo_snapshot.py & load_test_webhooks.py
├── docs/architecture.md    # Detailed formulas, SQL lineage, API reference & MCP schemas
└── tests/                  # 21 pytest tests across SQL, DQ, routing, HubSpot, Claude, webhooks, MCP & DEMO_MODE
```

---

## Known Limitations & Honest Trade-Offs

- **Single-node SQLite locally:** Operational storage uses SQLite in WAL mode with `BEGIN IMMEDIATE` transactions for zero-setup portability. For multi-writer production scale, swap the repository connection to Postgres and schedule `sql/snowflake/customer_health_mart.snowflake.sql` in Snowflake/dbt.
- **Synthetic dataset:** All accounts, contacts, usage snapshots, and call transcripts in `data/synthetic/` are synthetic B2B SaaS fixtures designed to exercise healthy expansion, churn escalation, executive sponsor gaps, and CSM book rebalancing without exposing real customer data.
- **Offline deterministic call analyzer:** When `CLAUDE_ANALYSIS_ENABLED=false`, call insights use transparent regex/keyword heuristics (`model="deterministic-offline"`) rather than an LLM; enable Claude in `.env` for nuanced semantic extraction on real customer transcripts.
- **HubSpot custom properties:** Syncing `cs_health_score`, `cs_health_tier`, `cs_credit_utilization_pct`, and `cs_expansion_ready` assumes those custom Company properties exist in your target HubSpot portal.

See [docs/architecture.md](docs/architecture.md) for full technical specifications.
