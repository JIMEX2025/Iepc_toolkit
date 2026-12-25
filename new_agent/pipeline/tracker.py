"""Fetch today's batch of pending contacts and update their status."""

from __future__ import annotations

from datetime import datetime

from pipeline import db

MAX_ATTEMPTS = 3


def get_batch(limit: int = 300) -> list[dict]:
    with db.session(rows=True) as conn:
        rows = conn.execute(
            """SELECT email, name FROM contacts
               WHERE status = 'pending' AND COALESCE(attempts, 0) < ?
                 AND email NOT IN (SELECT email FROM suppressions)
               ORDER BY added_at, rowid LIMIT ?""",
            (MAX_ATTEMPTS, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def mark(email: str, status: str, error: str | None = None):
    """status: 'sent' | 'failed' | 'unsubscribed' | 'bounced' | 'complained' | 'pending'"""
    with db.session() as conn:
        conn.execute(
            "UPDATE contacts SET status = ?, sent_at = CURRENT_TIMESTAMP, last_error = ? WHERE email = ?",
            (status, error, email),
        )


def is_pending(email: str) -> bool:
    """False once the contact was removed, edited or already handled. Checked right before each send."""
    with db.session() as conn:
        row = conn.execute("SELECT 1 FROM contacts WHERE email = ? AND status = 'pending'", (email,)).fetchone()
    return row is not None


def bump_attempt(email: str, error: str) -> int:
    """A temporary failure: keep the contact pending and retry later, up to MAX_ATTEMPTS."""
    with db.session() as conn:
        conn.execute(
            "UPDATE contacts SET attempts = COALESCE(attempts, 0) + 1, last_error = ? WHERE email = ?",
            (error[:300], email),
        )
        row = conn.execute("SELECT attempts FROM contacts WHERE email = ?", (email,)).fetchone()
        attempts = row[0] if row else 0
        if attempts >= MAX_ATTEMPTS:
            conn.execute("UPDATE contacts SET status = 'failed' WHERE email = ?", (email,))
    return attempts


def counts() -> dict:
    with db.session() as conn:
        return dict(conn.execute("SELECT status, COUNT(*) FROM contacts GROUP BY status").fetchall())


def requeue_failed() -> int:
    """Puts 'failed' contacts back to 'pending' (never touches suppressed ones)."""
    with db.session() as conn:
        return conn.execute(
            "UPDATE contacts SET status = 'pending', attempts = 0, last_error = NULL "
            "WHERE status = 'failed' AND email NOT IN (SELECT email FROM suppressions)"
        ).rowcount


# ---------------------------------------------------------------- per-email send log
NOT_SENT = ("failed", "retry", "skipped")


def log_event(email: str, name: str | None, status: str, detail: str = "", run_id: str = "",
              subject: str = "", body_text: str = "") -> None:
    """One row per send attempt, so the dashboard can show exactly what went out and what didn't.
    subject / body_text keep a permanent copy of the email that was built for this attempt."""
    now = datetime.now()
    with db.session() as conn:
        conn.execute(
            "INSERT INTO send_log (ts, day, email, name, status, detail, run_id, subject, body_text) VALUES (?,?,?,?,?,?,?,?,?)",
            (now.isoformat(timespec="seconds"), now.date().isoformat(), email, name or "", status, (detail or "")[:300], run_id,
             subject or "", body_text or ""),
        )


def _like(q: str) -> str:
    return "%" + q.replace("%", "").replace("_", "").strip().lower() + "%"


def get_activity(kind: str = "all", q: str = "", day: str | None = None, limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    """kind: all | sent | notsent | failed | retry | skipped."""
    where, args = [], []
    if kind == "sent":
        where.append("status = 'sent'")
    elif kind == "notsent":
        where.append("status IN ('failed','retry','skipped')")
    elif kind in NOT_SENT:
        where.append("status = ?"); args.append(kind)
    if day:
        where.append("day = ?"); args.append(day)
    if q.strip():
        where.append("(LOWER(email) LIKE ? OR LOWER(COALESCE(name,'')) LIKE ?)"); args += [_like(q)] * 2
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    with db.session(rows=True) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM send_log {clause}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT id, ts, email, name, status, detail FROM send_log {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            args + [max(1, min(limit, 500)), max(0, offset)],
        ).fetchall()
    return [dict(r) for r in rows], total


def activity_counts(day: str | None = None) -> dict:
    with db.session() as conn:
        if day:
            rows = conn.execute("SELECT status, COUNT(*) FROM send_log WHERE day = ? GROUP BY status", (day,)).fetchall()
        else:
            rows = conn.execute("SELECT status, COUNT(*) FROM send_log GROUP BY status").fetchall()
    out = {"sent": 0, "failed": 0, "retry": 0, "skipped": 0}
    out.update(dict(rows))
    out["notsent"] = out["failed"] + out["retry"] + out["skipped"]
    return out


def get_contacts(status: str = "all", q: str = "", limit: int = 25, offset: int = 0,
                 since: str = "", until: str = "") -> tuple[list[dict], int]:
    where, args = [], []
    if status and status != "all":
        where.append("status = ?"); args.append(status)
    if q.strip():
        where.append("(LOWER(email) LIKE ? OR LOWER(COALESCE(name,'')) LIKE ?)"); args += [_like(q)] * 2
    if since:
        where.append("added_at >= ?"); args.append(since)
    if until:
        where.append("added_at < ?"); args.append(until)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    with db.session(rows=True) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM contacts {clause}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT email, name, status, sent_at, attempts, last_error, added_at FROM contacts {clause} "
            "ORDER BY rowid LIMIT ? OFFSET ?",
            args + [max(1, min(limit, 200)), max(0, offset)],
        ).fetchall()
    return [dict(r) for r in rows], total


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "requeue":
        print(f"Re-queued {requeue_failed()} failed contacts.")
    else:
        print(counts())
