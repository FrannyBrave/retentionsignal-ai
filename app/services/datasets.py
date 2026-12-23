"""Synthetic B2B SaaS dataset loader and idempotent ingestion."""

import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from app.services.runs import finish_run, start_run
from app.storage.repository import upsert_account, upsert_contact, upsert_team_member, upsert_usage_snapshot


class DatasetError(Exception):
    """Raised when a synthetic dataset file is missing or malformed."""


def _resolve_dir(data_dir: str | Path) -> Path:
    path = Path(data_dir)
    if not path.is_absolute():
        candidate = Path(__file__).resolve().parents[2] / path
        if candidate.exists():
            return candidate
    return path


def _load_json(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise DatasetError(f"Dataset file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DatasetError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, list):
        raise DatasetError(f"Expected a JSON list in {path}")
    return data


def normalize_transcript_hash(text: str) -> str:
    collapsed = " ".join(text.lower().split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def ingest_synthetic_dataset(conn: sqlite3.Connection, data_dir: str | Path = "data/synthetic") -> dict[str, Any]:
    run_id = start_run(conn, "ingest_synthetic_dataset")
    root = _resolve_dir(data_dir)
    try:
        team_members = _load_json(root / "csms.json")
        accounts = _load_json(root / "accounts.json")
        usage_snapshots = _load_json(root / "usage_snapshots.json")
        contacts = _load_json(root / "contacts.json")
        calls = _load_json(root / "call_transcripts.json")

        for member in team_members:
            upsert_team_member(conn, member)
        for account in accounts:
            upsert_account(conn, account)
        for snap in usage_snapshots:
            upsert_usage_snapshot(conn, snap)
        for contact in contacts:
            upsert_contact(conn, contact)

        calls_inserted = 0
        for call in calls:
            content_hash = normalize_transcript_hash(call["transcript_text"])
            participants_json = json.dumps(call.get("participants", []))
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO call_transcripts (
                    id, account_id, call_date, call_type, title, participants,
                    transcript_text, content_hash, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    call["id"],
                    call["account_id"],
                    call["call_date"],
                    call["call_type"],
                    call["title"],
                    participants_json,
                    call["transcript_text"],
                    content_hash,
                ),
            )
            calls_inserted += cur.rowcount

        conn.commit()
        stats = {
            "team_members": len(team_members),
            "accounts": len(accounts),
            "usage_snapshots": len(usage_snapshots),
            "contacts": len(contacts),
            "calls_loaded": len(calls),
            "calls_inserted": calls_inserted,
        }
        finish_run(conn, run_id, status="succeeded", stats=stats)
        return {"run_id": run_id, **stats}
    except Exception as exc:
        finish_run(conn, run_id, status="failed", error=str(exc))
        raise
