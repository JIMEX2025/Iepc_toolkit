"""Pulls bounce history straight from Brevo (no webhook needed), suppresses bad addresses and
keeps a permanent list for the Bounces page."""

from __future__ import annotations

import os
from datetime import datetime, timezone

import requests

from pipeline import db, suppression

URL = "https://api.brevo.com/v3/smtp/statistics/events"
# Brevo filter name -> (type shown in the dashboard, suppression reason; None = not at once)
EVENTS = {"hardBounces": ("hard", "hard_bounce"), "softBounces": ("soft", None),
          "invalid": ("invalid", "invalid_email"), "blocked": ("blocked", "blocked"), "spam": ("spam", "spam")}
PAGE = 2500


def _init(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS bounce_events (email TEXT, type TEXT, reason TEXT, "
                 "subject TEXT, at TEXT, message_id TEXT, PRIMARY KEY (email, type, message_id))")


def sync(days: int = 90) -> tuple[bool, str]:
    """Never raises. 90 days is the most Brevo returns in one request."""
    found: list[tuple] = []
    try:
        for event in EVENTS:
            offset = 0
            while True:
                r = requests.get(URL, headers={"api-key": os.environ["BREVO_API_KEY"]},
                                 params={"event": event, "days": days, "limit": PAGE, "offset": offset}, timeout=30)
                r.raise_for_status()
                batch = r.json().get("events") or []
                found += [((e.get("email") or "").strip().lower(), EVENTS[event][0], e.get("reason") or "",
                           e.get("subject") or "", e.get("date") or "", e.get("messageId") or e.get("date") or "")
                          for e in batch]
                if len(batch) < PAGE:
                    break
                offset += PAGE
    except (requests.RequestException, ValueError, KeyError) as e:
        return False, f"Couldn't read bounces from Brevo ({type(e).__name__})."
    with db.session() as conn:
        _init(conn)
        conn.executemany("INSERT OR IGNORE INTO bounce_events VALUES (?,?,?,?,?,?)", [f for f in found if f[0]])
        repeat_soft = [r[0] for r in conn.execute(
            "SELECT email FROM bounce_events WHERE type='soft' GROUP BY email HAVING COUNT(*) >= ?",
            (suppression.SOFT_BOUNCE_LIMIT,))]
    reasons = {kind: why for kind, why in EVENTS.values() if why}
    new = 0
    for f in found:
        if f[0] and f[1] in reasons:
            new += suppression.suppress(f[0], reasons[f[1]], "brevo-api")
    for email in repeat_soft:
        new += suppression.suppress(email, "hard_bounce", "brevo-soft")
    return True, f"Bounce list is current ({new} newly suppressed)."


def bounced_among(emails: list[str]) -> int:
    """How many of these addresses Brevo has reported as bounced or blocked."""
    with db.session() as conn:
        _init(conn)
        bad = {r[0] for r in conn.execute("SELECT email FROM bounce_events WHERE type IN ('hard','invalid','blocked')")}
    return len(bad.intersection(emails))


def rows() -> list[dict]:
    with db.session(rows=True) as conn:
        _init(conn)
        found = conn.execute(
            "SELECT b.email, c.name, b.type, b.reason, COALESCE(NULLIF(b.subject,''), "
            "(SELECT subject FROM send_log s WHERE s.email=b.email AND s.status='sent' ORDER BY s.id DESC LIMIT 1)) "
            "AS subject, b.at FROM bounce_events b LEFT JOIN contacts c ON c.email=b.email").fetchall()
    return [dict(r) for r in found]


SUPPRESSION_TYPES = {"hard_bounce": "hard", "invalid_email": "invalid", "invalid": "invalid",
                     "blocked": "blocked", "spam": "spam", "complaint": "spam"}
SUPPRESSION_NOTE = {"hard": "Permanent failure reported by Brevo", "invalid": "Brevo says the address is invalid",
                    "blocked": "Blocked by the receiving server", "spam": "Recipient marked the email as spam"}


def _when(value: str) -> str:
    """One sortable UTC timestamp, whatever format the source used."""
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return str(value or "")
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def all_rows() -> list[dict]:
    """Every bounced, blocked, complained or held address, newest first (see insights for the advice)."""
    from pipeline import insights, verifier

    out = [dict(r, source="Brevo") for r in rows()]
    seen = {(r["email"], r["type"]) for r in out}
    with db.session(rows=True) as conn:  # recorded by the webhook or an older run, not yet in the event list
        for r in conn.execute(
            "SELECT s.email, c.name, s.reason, s.created_at AS at, "
            "(SELECT subject FROM send_log l WHERE l.email=s.email AND l.status='sent' ORDER BY l.id DESC LIMIT 1) "
            "AS subject FROM suppressions s LEFT JOIN contacts c ON c.email=s.email"):
            kind = SUPPRESSION_TYPES.get(r["reason"])
            if kind and (r["email"], kind) not in seen:
                out.append({**dict(r), "type": kind, "reason": SUPPRESSION_NOTE[kind], "source": "Brevo"})
    out += [dict(r, source="Address check" if r["type"] == "held" else "openbounce") for r in verifier.held()]
    for r in out:
        r["at"], r["name"], r["subject"] = _when(r.get("at")), r.get("name") or "", r.get("subject") or ""
        r["advice"] = insights.CAUSES[insights.cause(r)][1]
    return sorted(out, key=lambda r: r["at"], reverse=True)
