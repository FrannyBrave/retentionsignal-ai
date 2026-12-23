"""Pipeline run audit tracking."""

import json
import sqlite3
from typing import Any

from app.storage.repository import utcnow_iso


def start_run(conn: sqlite3.Connection, run_type: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs (run_type, status, started_at) VALUES (?, 'running', ?)",
        (run_type, utcnow_iso()),
    )
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str = "succeeded",
    stats: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    conn.execute(
        "UPDATE runs SET status = ?, finished_at = ?, stats = ?, error = ? WHERE id = ?",
        (status, utcnow_iso(), json.dumps(stats or {}), error, run_id),
    )
    conn.commit()
