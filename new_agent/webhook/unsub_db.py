"""Storage for unsubscribes and Brevo delivery events (runs on the public service)."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.environ.get("DATA_DIR") or Path(__file__).parent) / "unsubscribes.db"
BAD_EVENTS = {"hard_bounce", "soft_bounce", "blocked", "spam", "invalid_email", "unsubscribed", "complaint"}


@contextmanager
def _session():
    """Commits on success, rolls back on error, always closes."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS unsubscribes (email TEXT PRIMARY KEY, source TEXT, created_at TEXT)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT, event TEXT, created_at TEXT)"
            )
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with _session():
        pass


def add_unsub(email: str, source: str = "link") -> bool:
    with _session() as conn:
        return conn.execute(
            "INSERT OR IGNORE INTO unsubscribes (email, source, created_at) VALUES (?, ?, ?)",
            (email.strip().lower(), source, datetime.now(timezone.utc).isoformat()),
        ).rowcount > 0


def get_unsubs() -> list[dict]:
    with _session() as conn:
        rows = conn.execute("SELECT email, source, created_at FROM unsubscribes ORDER BY created_at").fetchall()
    return [{"email": r[0], "source": r[1], "created_at": r[2]} for r in rows]


def add_event(email: str, event: str) -> None:
    event = (event or "").lower().replace("-", "_").replace(" ", "_")
    if event not in BAD_EVENTS or not email:
        return  # we only keep events that matter for protecting the sender reputation
    with _session() as conn:
        conn.execute(
            "INSERT INTO events (email, event, created_at) VALUES (?, ?, ?)",
            (email.strip().lower(), event, datetime.now(timezone.utc).isoformat()),
        )


def get_events(limit: int = 20000) -> list[dict]:
    with _session() as conn:
        rows = conn.execute("SELECT email, event, created_at FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [{"email": r[0], "event": r[1], "created_at": r[2]} for r in rows]
