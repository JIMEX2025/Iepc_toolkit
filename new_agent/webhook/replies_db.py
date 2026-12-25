"""
replies_db.py

Tiny SQLite helper for storing incoming email replies received via
Brevo's Inbound Parsing webhook.

Everything lives in one local file: replies.db
No external database needed.
"""

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.environ.get("DATA_DIR") or Path(__file__).parent) / "replies.db"


@contextmanager
def _session():
    """Commits on success, rolls back on error, always closes."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    """Create the replies table if it doesn't exist yet. Safe to call every run."""
    with _session() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_email TEXT NOT NULL,
                from_name TEXT,
                subject TEXT,
                body_text TEXT,
                body_html TEXT,
                received_at TEXT NOT NULL,
                raw_payload TEXT,
                is_read INTEGER DEFAULT 0
            )
        """)


def save_reply(from_email, from_name, subject, body_text, body_html, raw_payload):
    """Insert one parsed reply into the database."""
    with _session() as conn:
        conn.execute(
            """
            INSERT INTO replies (from_email, from_name, subject, body_text, body_html, received_at, raw_payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                from_email,
                from_name,
                subject,
                body_text,
                body_html,
                datetime.now(timezone.utc).isoformat(),
                raw_payload,
            ),
        )


def get_all_replies(unread_only=False):
    """Fetch replies, most recent first."""
    query = "SELECT * FROM replies"
    if unread_only:
        query += " WHERE is_read = 0"
    query += " ORDER BY received_at DESC"
    with _session() as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(query).fetchall()]


def mark_as_read(reply_id):
    with _session() as conn:
        conn.execute("UPDATE replies SET is_read = 1 WHERE id = ?", (reply_id,))


if __name__ == "__main__":
    # Running this file directly just initializes the DB — useful for a first-time setup check.
    init_db()
    print(f"Database ready at: {DB_PATH}")
