"""Answer a reply from inside the tool. One person at a time, never a bulk send.

The message goes out through Brevo from the normal sender address, with the usual Reply-To, so the
person's answer comes back into the Replies page. Every sent reply is kept in contacts.db."""

from __future__ import annotations

import ast
import json
import re

from pipeline import db, replies_store, suppression
from pipeline.email_checks import check_email
from sender import brevo_client

MAX_BODY = 5000


def _init(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS sent_replies (id INTEGER PRIMARY KEY AUTOINCREMENT, reply_id INTEGER, "
                 "to_email TEXT, subject TEXT, body TEXT, sent_at TEXT DEFAULT CURRENT_TIMESTAMP)")


def _message_id(raw_payload: str) -> str | None:
    """The Message-ID of the incoming email, so our answer lands in the same thread."""
    data = None
    for parse in (json.loads, ast.literal_eval):  # the service stores the payload as a Python dict string
        try:
            data = parse(raw_payload or "")
            break
        except (TypeError, ValueError, SyntaxError, MemoryError):
            continue
    if isinstance(data, dict) and isinstance(data.get("items"), list) and data["items"]:
        data = data["items"][0]
    if not isinstance(data, dict):
        return None
    headers = data.get("Headers") if isinstance(data.get("Headers"), dict) else {}
    found = data.get("MessageId") or data.get("message_id") or headers.get("Message-ID") or headers.get("Message-Id")
    found = str(found or "").strip()
    return found if re.fullmatch(r"<[^<>\s]{3,200}>", found) else None


def send_reply(reply_id: int, body: str) -> tuple[bool, str]:
    body = (body or "").strip()
    if not body:
        return False, "Write a message first."
    if len(body) > MAX_BODY:
        return False, f"That message is too long (limit {MAX_BODY} characters)."
    with db.session(rows=True) as conn:
        row = conn.execute("SELECT from_email, subject, raw_payload FROM replies WHERE id=?", (reply_id,)).fetchone()
    if not row:
        return False, "That reply could not be found."
    match = re.search(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+", row["from_email"] or "")
    to = match.group(0).lower() if match else ""
    if not to or check_email(to):
        return False, "This reply has no usable sender address."
    if suppression.is_suppressed(to):
        return False, "This address is on the do-not-email list (unsubscribed or bounced), so the tool won't send to it."
    subject = (row["subject"] or "").strip() or "Your message"
    if not re.match(r"(?i)re\s*:", subject):
        subject = "Re: " + subject
    res = brevo_client.send_reply(to, subject, body, _message_id(row["raw_payload"]))
    if not res.ok:
        return False, f"The reply was not sent: {res.info}"
    with db.session() as conn:
        _init(conn)
        conn.execute("INSERT INTO sent_replies (reply_id, to_email, subject, body) VALUES (?,?,?,?)",
                     (reply_id, to, subject, body))
    replies_store.mark_read(reply_id)
    return True, "Reply sent."


def all_sent(limit: int = 1000) -> list[dict]:
    with db.session(rows=True) as conn:
        _init(conn)
        rows = conn.execute("SELECT id, reply_id, to_email, subject, body, sent_at FROM sent_replies "
                            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]
