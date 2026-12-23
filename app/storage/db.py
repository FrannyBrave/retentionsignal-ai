"""SQLite storage (stdlib sqlite3, no ORM) with Snowflake-compatible analytical SQL models.

One connection per request (sqlite3 connections never cross threads).
`init_db` is idempotent and applies both operational tables and analytical SQL views.
"""

from collections.abc import Iterator
from pathlib import Path
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS team_members (
    id                 TEXT PRIMARY KEY,          -- csm_01, ae_01
    name               TEXT NOT NULL,
    email              TEXT NOT NULL UNIQUE,
    role               TEXT NOT NULL CHECK (role IN ('csm', 'ae', 'cs_leader')),
    segment            TEXT NOT NULL CHECK (segment IN ('enterprise', 'mid_market', 'growth', 'all')),
    hubspot_owner_id   TEXT NOT NULL,
    max_capacity_units REAL NOT NULL DEFAULT 100.0,
    max_arr_usd        INTEGER NOT NULL DEFAULT 2000000,
    active             INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS accounts (
    id                     TEXT PRIMARY KEY,      -- ACC-001
    name                   TEXT NOT NULL,
    domain                 TEXT NOT NULL UNIQUE,
    segment                TEXT NOT NULL CHECK (segment IN ('enterprise', 'mid_market', 'growth')),
    industry               TEXT NOT NULL,
    arr_usd                INTEGER NOT NULL CHECK (arr_usd >= 0),
    licensed_seats         INTEGER NOT NULL CHECK (licensed_seats > 0),
    monthly_credit_quota   INTEGER NOT NULL CHECK (monthly_credit_quota > 0),
    products_owned         TEXT NOT NULL,         -- JSON array of product SKUs owned
    renewal_date           TEXT NOT NULL,         -- YYYY-MM-DD
    csm_id                 TEXT REFERENCES team_members(id),
    ae_id                  TEXT REFERENCES team_members(id),
    hubspot_company_id     TEXT,
    data_provenance        TEXT NOT NULL DEFAULT 'synthetic' CHECK (data_provenance IN ('synthetic', 'live')),
    updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_accounts_csm ON accounts(csm_id);
CREATE INDEX IF NOT EXISTS ix_accounts_segment ON accounts(segment);

CREATE TABLE IF NOT EXISTS usage_snapshots (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id            TEXT NOT NULL REFERENCES accounts(id),
    snapshot_date         TEXT NOT NULL,          -- YYYY-MM-DD
    active_seats          INTEGER NOT NULL CHECK (active_seats >= 0),
    agent_runs            INTEGER NOT NULL CHECK (agent_runs >= 0),
    agent_features_used   INTEGER NOT NULL CHECK (agent_features_used >= 0),
    agent_features_total  INTEGER NOT NULL CHECK (agent_features_total > 0),
    credits_consumed      INTEGER NOT NULL CHECK (credits_consumed >= 0),
    open_p1_tickets       INTEGER NOT NULL DEFAULT 0 CHECK (open_p1_tickets >= 0),
    nps_score             INTEGER CHECK (nps_score IS NULL OR (nps_score BETWEEN -100 AND 100)),
    event_id              TEXT,
    ingested_at           TEXT NOT NULL,
    UNIQUE(account_id, snapshot_date)
);
CREATE INDEX IF NOT EXISTS ix_usage_account_date ON usage_snapshots(account_id, snapshot_date DESC);

CREATE TABLE IF NOT EXISTS contacts (
    id                    TEXT PRIMARY KEY,       -- CON-001
    account_id            TEXT NOT NULL REFERENCES accounts(id),
    name                  TEXT NOT NULL,
    email                 TEXT NOT NULL,
    title                 TEXT NOT NULL,
    persona_role          TEXT NOT NULL CHECK (persona_role IN ('exec_sponsor', 'champion', 'admin', 'power_user', 'end_user')),
    last_engaged_date     TEXT,                   -- YYYY-MM-DD
    hubspot_contact_id    TEXT
);
CREATE INDEX IF NOT EXISTS ix_contacts_account ON contacts(account_id);

CREATE TABLE IF NOT EXISTS call_transcripts (
    id                    TEXT PRIMARY KEY,       -- CALL-001
    account_id            TEXT NOT NULL REFERENCES accounts(id),
    call_date             TEXT NOT NULL,          -- YYYY-MM-DD
    call_type             TEXT NOT NULL CHECK (call_type IN ('qbr', 'checkin', 'onboarding', 'escalation', 'expansion_discovery')),
    title                 TEXT NOT NULL,
    participants          TEXT NOT NULL,          -- JSON array of attendee names/titles
    transcript_text       TEXT NOT NULL,
    content_hash          TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'analyzed', 'duplicate_content', 'failed')),
    duplicate_of          TEXT,
    model                 TEXT,
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    cost_usd              REAL,
    latency_ms            INTEGER,
    processed_at          TEXT
);
CREATE INDEX IF NOT EXISTS ix_calls_account ON call_transcripts(account_id, call_date DESC);
CREATE INDEX IF NOT EXISTS ix_calls_hash ON call_transcripts(content_hash);

CREATE TABLE IF NOT EXISTS call_insights (
    call_id               TEXT PRIMARY KEY REFERENCES call_transcripts(id),
    account_id            TEXT NOT NULL REFERENCES accounts(id),
    sentiment_score       INTEGER NOT NULL CHECK (sentiment_score BETWEEN 0 AND 100),
    sentiment_label       TEXT NOT NULL CHECK (sentiment_label IN ('positive', 'neutral', 'mixed', 'negative')),
    exec_engaged          INTEGER NOT NULL DEFAULT 0 CHECK (exec_engaged IN (0, 1)),
    exec_participant      TEXT,
    products_pitched      TEXT NOT NULL,          -- JSON array
    expansion_triggers    TEXT NOT NULL,          -- JSON array of {signal, evidence}
    churn_risks           TEXT NOT NULL,          -- JSON array of {risk, severity, evidence}
    next_steps            TEXT NOT NULL,          -- JSON array of strings
    summary               TEXT NOT NULL,
    evidence_quote        TEXT NOT NULL,
    analyzed_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_call_insights_account ON call_insights(account_id);

CREATE TABLE IF NOT EXISTS health_scores (
    account_id               TEXT PRIMARY KEY REFERENCES accounts(id),
    score_date               TEXT NOT NULL,
    adoption_score           REAL NOT NULL CHECK (adoption_score BETWEEN 0 AND 100),
    credit_score             REAL NOT NULL CHECK (credit_score BETWEEN 0 AND 100),
    coverage_score           REAL NOT NULL CHECK (coverage_score BETWEEN 0 AND 100),
    call_signal_score        REAL NOT NULL CHECK (call_signal_score BETWEEN 0 AND 100),
    health_score             REAL NOT NULL CHECK (health_score BETWEEN 0 AND 100),
    health_tier              TEXT NOT NULL CHECK (health_tier IN ('healthy', 'watch', 'at_risk')),
    credit_utilization_pct   REAL NOT NULL,
    credit_wow_delta_pct     REAL NOT NULL,
    seat_utilization_pct     REAL NOT NULL,
    agent_adoption_pct       REAL NOT NULL,
    exec_sponsor_active      INTEGER NOT NULL CHECK (exec_sponsor_active IN (0, 1)),
    expansion_ready          INTEGER NOT NULL CHECK (expansion_ready IN (0, 1)),
    churn_risk_flag          INTEGER NOT NULL CHECK (churn_risk_flag IN (0, 1)),
    primary_driver           TEXT NOT NULL,
    explanation              TEXT NOT NULL,       -- JSON array of line-by-line explanations
    computed_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS data_quality_checks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER REFERENCES runs(id),
    check_name     TEXT NOT NULL,
    severity       TEXT NOT NULL CHECK (severity IN ('critical', 'warning')),
    passed         INTEGER NOT NULL CHECK (passed IN (0, 1)),
    metric_value   TEXT NOT NULL,
    detail         TEXT NOT NULL,
    checked_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_dq_run ON data_quality_checks(run_id);

CREATE TABLE IF NOT EXISTS crm_actions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key         TEXT NOT NULL UNIQUE,
    action_type        TEXT NOT NULL CHECK (action_type IN ('update_company', 'create_note', 'create_task', 'create_deal')),
    account_id         TEXT NOT NULL REFERENCES accounts(id),
    hubspot_company_id TEXT,
    depends_on         INTEGER REFERENCES crm_actions(id),
    payload            TEXT NOT NULL,             -- JSON frozen for human approval
    route              TEXT NOT NULL,             -- expansion_routing | churn_escalation | book_rebalance | exec_coverage | health_sync
    routing_reason     TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('pending_approval', 'approved', 'rejected', 'succeeded', 'failed', 'needs_reconciliation')),
    attempts           INTEGER NOT NULL DEFAULT 0,
    last_error         TEXT,
    hubspot_object_id  TEXT,
    reviewed_by        TEXT,
    reviewed_at        TEXT,
    review_note        TEXT,
    created_at         TEXT NOT NULL,
    executed_at        TEXT
);
CREATE INDEX IF NOT EXISTS ix_crm_actions_status ON crm_actions(status);
CREATE INDEX IF NOT EXISTS ix_crm_actions_account ON crm_actions(account_id);

CREATE TABLE IF NOT EXISTS webhook_events (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    received_at TEXT NOT NULL,
    result      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    service     TEXT NOT NULL,
    method      TEXT NOT NULL,
    path        TEXT NOT NULL,
    status_code INTEGER,
    latency_ms  INTEGER,
    attempt     INTEGER NOT NULL,
    error       TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_api_calls_created ON api_calls(created_at);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type    TEXT NOT NULL,
    status      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    stats       TEXT,
    error       TEXT
);
"""


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def apply_sql_models(conn: sqlite3.Connection, sql_models_dir: str | Path = "sql/models") -> list[str]:
    """Execute ordered analytical SQL view models (Snowflake-compatible ANSI SQL)."""
    models_path = Path(sql_models_dir)
    if not models_path.is_absolute():
        # Resolve relative to repository root if needed
        repo_root = Path(__file__).resolve().parents[2]
        candidate = repo_root / models_path
        if candidate.exists():
            models_path = candidate
    applied: list[str] = []
    if not models_path.exists():
        return applied
    for sql_file in sorted(models_path.glob("*.sql")):
        conn.executescript(sql_file.read_text(encoding="utf-8"))
        applied.append(sql_file.name)
    return applied


def init_db(conn: sqlite3.Connection, *, sql_models_dir: str | Path = "sql/models") -> None:
    conn.executescript(SCHEMA)
    apply_sql_models(conn, sql_models_dir=sql_models_dir)
    conn.commit()


def connection_scope(path: str) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


def load_snapshot(sql_path: str, db_path: str, *, sql_models_dir: str | Path = "sql/models") -> None:
    """Rebuild a database from a recorded SQL snapshot for read-only DEMO_MODE."""
    target = Path(db_path)
    target.unlink(missing_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(Path(sql_path).read_text(encoding="utf-8"))
        conn.execute("PRAGMA foreign_keys = ON")
        init_db(conn, sql_models_dir=sql_models_dir)
    finally:
        conn.close()
