"""Free checks on every address right before sending: format, typo and throwaway domains, and
whether the domain can receive mail. (Whether the mailbox itself exists only shows when it bounces.)"""

from __future__ import annotations

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from pipeline import db
from pipeline.email_checks import check_email, domain_has_mail_servers
from shared import config


MAX_IMPORT_BYTES = 5_000_000
EMAIL_HEADERS = ("email", "e-mail", "email address", "address")
STATUS_HEADERS = ("status", "result", "verdict", "state", "deliverability")
NOT_DELIVERABLE = {"undeliverable", "invalid", "bad", "undeliverable_email"}


def _init(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS verifications "
                 "(email TEXT PRIMARY KEY, status TEXT, reason TEXT, checked_at TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS external_checks "
                 "(email TEXT PRIMARY KEY, result TEXT, reason TEXT, checked_at TEXT)")


def _column(header: list[str], names: tuple[str, ...], contains: str = "") -> int | None:
    low = [h.strip().lower() for h in header]
    for i, h in enumerate(low):
        if h in names:
            return i
    for i, h in enumerate(low):
        if contains and contains in h:
            return i
    return None


def import_results(data: bytes) -> dict:
    """Reads a results file from a free outside checker (openbounce). Addresses it says are
    undeliverable are never sent to; the rest are only counted. Raises ValueError if unreadable."""
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("That file is too large (limit 5 MB).")
    text = data.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    table = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if len(table) < 2:
        raise ValueError("The file has no rows.")
    head, body = table[0], table[1:]
    i_email = _column(head, EMAIL_HEADERS, "email")
    i_status = _column(head, STATUS_HEADERS)
    i_reason = _column(head, ("reason", "detail", "details"), "reason")
    if i_email is None or i_status is None:
        raise ValueError("Couldn't find an email column and a status column (deliverable / undeliverable / "
                         "risky / unknown). Use the results file from openbounce.")
    counts = {"undeliverable": 0, "deliverable": 0, "risky": 0, "unknown": 0, "applied": 0}
    now = datetime.now(timezone.utc).isoformat()
    from pipeline.tracker import is_pending, mark  # imported late: tracker pulls in the whole pipeline

    with db.session() as conn:
        _init(conn)
        for row in body:
            if len(row) <= max(i_email, i_status):
                continue
            email, status = row[i_email].strip().lower(), row[i_status].strip().lower()
            if "@" not in email:
                continue
            if status in NOT_DELIVERABLE:
                reason = (row[i_reason].strip() if i_reason is not None and len(row) > i_reason else "") \
                    or "Mailbox does not exist"
                conn.execute("INSERT OR REPLACE INTO external_checks VALUES (?,?,?,?)",
                             (email, "undeliverable", reason[:200] + " (checked with openbounce)", now))
                counts["undeliverable"] += 1
            elif status in counts:
                counts[status] += 1
                conn.execute("DELETE FROM external_checks WHERE email=? AND result='undeliverable' "
                             "AND ?='deliverable'", (email, status))
    for row in body:  # leave contacts that are waiting out of the next send
        if len(row) > max(i_email, i_status) and row[i_status].strip().lower() in NOT_DELIVERABLE:
            email = row[i_email].strip().lower()
            if is_pending(email):
                mark(email, "failed", "Not sent: Mailbox does not exist (checked with openbounce)")
                counts["applied"] += 1
    return counts


def release(email: str) -> bool:
    """Lets an address through again after it was held by mistake."""
    email = email.strip().lower()
    with db.session() as conn:
        _init(conn)
        conn.execute("DELETE FROM external_checks WHERE email=?", (email,))
        conn.execute("DELETE FROM verifications WHERE email=?", (email,))
        row = conn.execute("SELECT 1 FROM contacts WHERE email=? AND status='failed' AND last_error LIKE 'Not sent:%'",
                           (email,)).fetchone()
    if row:
        from pipeline.tracker import mark

        mark(email, "pending", None)
    return bool(row)


def _external_reason(email: str) -> str | None:
    with db.session() as conn:
        _init(conn)
        row = conn.execute("SELECT reason FROM external_checks WHERE email=? AND result='undeliverable'",
                           (email,)).fetchone()
    return row[0] if row else None


def check(email: str) -> tuple[str, str]:
    """Returns ('ok' | 'bad', reason). Held addresses are recorded for the Bounces page."""
    outside = _external_reason(email)
    if outside:  # already listed as undeliverable: nothing more to record
        return "bad", outside
    reason = check_email(email)
    if not reason and config.get("VERIFY_MX", "true").lower() not in ("0", "false", "no"):
        if domain_has_mail_servers(email.rsplit("@", 1)[1]) is False:
            reason = "Domain has no mail server"
    with db.session() as conn:
        _init(conn)
        if reason:
            conn.execute("INSERT OR REPLACE INTO verifications VALUES (?,?,?,?)",
                         (email, "bad", reason, datetime.now(timezone.utc).isoformat()))
        else:
            conn.execute("DELETE FROM verifications WHERE email=?", (email,))
    return ("bad", reason) if reason else ("ok", "")


def check_many(emails: list[str]) -> list[tuple[str, str]]:
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(check, emails))


def held() -> list[dict]:
    """Addresses that were stopped before sending."""
    with db.session(rows=True) as conn:
        _init(conn)
        rows = conn.execute(
            "SELECT v.email, c.name, 'held' AS type, v.reason, '' AS subject, v.checked_at AS at "
            "FROM verifications v LEFT JOIN contacts c ON c.email=v.email WHERE v.status='bad' AND v.email NOT IN (SELECT email FROM external_checks) "
            "UNION ALL "
            "SELECT x.email, c.name, 'undeliverable', x.reason, '', x.checked_at "
            "FROM external_checks x LEFT JOIN contacts c ON c.email=x.email WHERE x.result='undeliverable'").fetchall()
    return [dict(r) for r in rows]
