"""Permanent, local copy of every reply, kept in contacts.db.

The reply service on Render receives the replies, but its disk can be wiped (free tier) and it can be
asleep or unreachable. Every time the dashboard talks to it, the replies are copied here, so they are
still on screen after a restart, the next day, or when Render is down.

Each reply gets a fingerprint (uid) built from its content. Syncing the same reply twice therefore never
duplicates it, even if Render restarts its own numbering from 1.
"""

from __future__ import annotations

import hashlib

from pipeline import db

# Same keys the Render service returns, so the dashboard page needs no change.
_COLUMNS = "id, from_email, from_name, subject, body_text, body_html, received_at, raw_payload, is_read"


def _uid(r: dict) -> str:
    raw = "\x1f".join(
        str(r.get(k) or "") for k in ("from_email", "received_at", "subject", "body_text")
    ).lower()
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()


def save_many(replies: list[dict]) -> int:
    """Store replies that aren't stored yet. Returns how many were new."""
    if not replies:
        return 0
    with db.session() as conn:
        before = conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0]
        for r in replies:
            if not isinstance(r, dict):
                continue
            conn.execute(
                """INSERT INTO replies (uid, remote_id, from_email, from_name, subject, body_text, body_html,
                                        received_at, raw_payload, is_read)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(uid) DO UPDATE SET
                       remote_id = excluded.remote_id,
                       is_read = MAX(COALESCE(replies.is_read, 0), COALESCE(excluded.is_read, 0))""",
                (
                    _uid(r), r.get("id"), r.get("from_email") or "", r.get("from_name") or "", r.get("subject") or "",
                    r.get("body_text") or "", r.get("body_html") or "", r.get("received_at") or "",
                    r.get("raw_payload") or "", 1 if r.get("is_read") else 0,
                ),
            )
        after = conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0]
    return after - before


def get_all(unread_only: bool = False) -> list[dict]:
    """Every stored reply, newest first."""
    where = " WHERE COALESCE(is_read, 0) = 0" if unread_only else ""
    with db.session(rows=True) as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM replies{where} ORDER BY received_at DESC, id DESC").fetchall()
    return [dict(r) for r in rows]


def mark_read(reply_id: int) -> None:
    with db.session() as conn:
        conn.execute("UPDATE replies SET is_read = 1 WHERE id = ?", (reply_id,))


def count() -> int:
    with db.session() as conn:
        return conn.execute("SELECT COUNT(*) FROM replies").fetchone()[0]
