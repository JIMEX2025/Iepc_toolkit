"""One place that opens contacts.db and makes sure the schema (and upgrades) exist."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(os.environ.get("CONTACTS_DB") or Path(__file__).parent.parent / "data" / "contacts.db")


@contextmanager
def session(rows: bool = False):
    """The way to use contacts.db: everything inside the block is saved together when it ends,
    undone if it raises, and the connection is ALWAYS closed (so the file never stays locked).

        with db.session() as conn:
            conn.execute(...)
    """
    conn = connect()
    try:
        if rows:
            conn.row_factory = sqlite3.Row
        with conn:  # commit on success, rollback on error
            yield conn
    finally:
        conn.close()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS contacts (
            email TEXT PRIMARY KEY,
            name TEXT,
            status TEXT DEFAULT 'pending',
            added_at TEXT DEFAULT CURRENT_TIMESTAMP,
            sent_at TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS removed_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT,
            reason TEXT,
            removed_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS suppressions (
            email TEXT PRIMARY KEY,
            reason TEXT,
            source TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS send_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT,
            day TEXT,
            email TEXT,
            name TEXT,
            status TEXT,      -- sent | failed | retry | skipped
            detail TEXT,
            run_id TEXT
        )"""
    )
    # ---- Durable copies of everything that used to live only in memory / on the reply service ----
    conn.execute(
        """CREATE TABLE IF NOT EXISTS replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT UNIQUE,            -- fingerprint of the reply, so re-syncing never creates duplicates
            remote_id INTEGER,          -- id on the Render service (can restart from 1 if Render is wiped)
            from_email TEXT,
            from_name TEXT,
            subject TEXT,
            body_text TEXT,
            body_html TEXT,
            received_at TEXT,
            raw_payload TEXT,
            is_read INTEGER DEFAULT 0,
            saved_at TEXT DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_replies_received ON replies(received_at)")
    conn.execute("CREATE TABLE IF NOT EXISTS soft_bounce_events (uid TEXT PRIMARY KEY, email TEXT)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS send_runs (
            run_id TEXT PRIMARY KEY,
            updated_at TEXT,
            complete INTEGER DEFAULT 0,
            data TEXT
        )"""
    )
    conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_send_log_status ON send_log(status, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_send_log_day ON send_log(day)")
    # Upgrade databases created by the first version of the tool.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(contacts)")}
    if "attempts" not in cols:
        conn.execute("ALTER TABLE contacts ADD COLUMN attempts INTEGER DEFAULT 0")
    if "last_error" not in cols:
        conn.execute("ALTER TABLE contacts ADD COLUMN last_error TEXT")
    # Keep a copy of what was actually sent (subject + plain-text body) next to each log row.
    log_cols = {r[1] for r in conn.execute("PRAGMA table_info(send_log)")}
    if "subject" not in log_cols:
        conn.execute("ALTER TABLE send_log ADD COLUMN subject TEXT")
    if "body_text" not in log_cols:
        conn.execute("ALTER TABLE send_log ADD COLUMN body_text TEXT")
    conn.commit()
    return conn
