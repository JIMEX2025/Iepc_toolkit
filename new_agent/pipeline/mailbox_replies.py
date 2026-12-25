"""Reads replies straight from an ordinary mailbox (IMAP), so replies don't depend on a paid Brevo plan
or on the reply service. Point REPLY_TO_EMAIL at that mailbox (for example a free Gmail address).

The mailbox is opened read-only: nothing is marked as read, moved or deleted. Only messages that look
like replies to your emails are kept: they come from someone on your contact list, or the subject starts
with "Re:". Bounce notices, no-reply senders and your own sender address are ignored."""

from __future__ import annotations

import email
import imaplib
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

from pipeline import db, replies_store
from shared import config

MIN_GAP_SECONDS = 15
FIRST_RUN_DAYS = 30
MAX_PER_RUN = 200
MAX_BODY = 20_000
IGNORED_SENDERS = re.compile(r"(mailer-daemon|postmaster|no-?reply|donotreply|bounce|microsoftexchange)", re.I)

_lock = threading.Lock()
_last = {"at": 0.0, "ok": None, "message": ""}


def enabled() -> bool:
    return bool(config.get("IMAP_USER") and config.get("IMAP_PASSWORD"))


def _kv(conn, key: str, value: str | None = None) -> str | None:
    conn.execute("CREATE TABLE IF NOT EXISTS mailbox_sync (key TEXT PRIMARY KEY, value TEXT)")
    if value is None:
        row = conn.execute("SELECT value FROM mailbox_sync WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    conn.execute("INSERT OR REPLACE INTO mailbox_sync VALUES (?,?)", (key, value))
    return value


def _text(msg) -> str:
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        return part.get_content().strip()
    part = msg.get_body(preferencelist=("html",))
    if part is not None:  # no plain version: drop the tags
        html = re.sub(r"(?is)<(script|style).*?</\1>", "", part.get_content())
        return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"(?s)<[^>]+>", " ", re.sub(r"(?i)<br\s*/?>|</p>", "\n", html))).strip()
    return ""


def _parse(raw: bytes) -> dict | None:
    msg = email.message_from_bytes(raw, policy=policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    addr = addr.strip().lower()
    if not addr or "@" not in addr:
        return None
    try:
        when = parsedate_to_datetime(str(msg.get("Date"))).astimezone(timezone.utc)
    except (TypeError, ValueError):
        when = datetime.now(timezone.utc)
    message_id = str(msg.get("Message-ID", "")).strip()
    return {"from_email": addr, "from_name": name.strip(), "subject": str(msg.get("Subject", "")).strip(),
            "body_text": _text(msg)[:MAX_BODY], "received_at": when.isoformat(timespec="seconds"), "is_read": 0,
            "raw_payload": str({"MessageId": message_id}) if message_id else ""}


def _is_reply(item: dict, own: str = "") -> bool:
    addr = item["from_email"]
    if IGNORED_SENDERS.search(addr) or addr == config.get("FROM_EMAIL").lower() or addr == (own or config.get("IMAP_USER")).lower():
        return False
    if re.match(r"(?i)\s*(re|aw|sv)\s*:", item["subject"]):
        return True
    with db.session() as conn:
        return conn.execute("SELECT 1 FROM contacts WHERE email=?", (addr,)).fetchone() is not None


def _run() -> tuple[bool, str]:
    box = imaplib.IMAP4_SSL(config.get("IMAP_HOST") or "imap.gmail.com", timeout=25)
    try:
        box.login(config.get("IMAP_USER"), config.get("IMAP_PASSWORD"))
        box.select(config.get("IMAP_FOLDER") or "INBOX", readonly=True)   # read-only: nothing is changed
        with db.session() as conn:
            last = int(_kv(conn, "last_uid") or 0)
        if last:
            _, data = box.uid("SEARCH", None, f"UID {last + 1}:*")
        else:
            since = (datetime.now(timezone.utc) - timedelta(days=FIRST_RUN_DAYS)).strftime("%d-%b-%Y")
            _, data = box.uid("SEARCH", None, "SINCE", since)
        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last)[:MAX_PER_RUN]
        found = []
        for uid in uids:
            _, parts = box.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            item = _parse(raw) if raw else None
            if item and _is_reply(item):
                found.append(item)
        replies_store.save_many(found)
        if uids:
            with db.session() as conn:
                _kv(conn, "last_uid", str(uids[-1]))
        return True, f"{len(found)} new repl{'y' if len(found) == 1 else 'ies'} from the mailbox."
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


def sync() -> dict | None:
    """Checks the mailbox (at most every few seconds). Never raises. None = not set up."""
    if not enabled():
        return None
    if not _lock.acquire(blocking=False):
        return dict(_last)
    try:
        if time.time() - _last["at"] >= MIN_GAP_SECONDS:
            try:
                ok, message = _run()
            except imaplib.IMAP4.error:
                ok, message = False, "The mailbox refused the sign-in. Check IMAP_USER and the app password in .env."
            except OSError:
                ok, message = False, "Couldn't reach the mailbox server. Check IMAP_HOST and the internet connection."
            except Exception as e:  # noqa: BLE001 - the page must keep working
                ok, message = False, f"Mailbox check failed ({type(e).__name__})."
            _last.update(at=time.time(), ok=ok, message=message)
        return dict(_last)
    finally:
        _lock.release()
