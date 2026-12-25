"""Fix or remove uploaded contacts before they are emailed.

Only contacts that have NOT been emailed yet ('pending' or 'failed') can be changed. Sent,
unsubscribed, bounced and complained rows are history: deleting them would allow the same person to be
uploaded and emailed again. Every removal and correction is recorded in removed_contacts.
"""

from __future__ import annotations

from pipeline import db, suppression
from pipeline.email_checks import check_domains, check_email, clean_name
from shared import config

EDITABLE = ("pending", "failed")


def _record(conn, email: str, reason: str) -> None:
    conn.execute("INSERT INTO removed_contacts (email, reason) VALUES (?, ?)", (email, reason))


def _domain_is_dead(email: str) -> bool:
    if config.get("VERIFY_MX", "true").lower() in ("0", "false", "no"):
        return False
    domain = email.split("@", 1)[1]
    return check_domains({domain}).get(domain) is False


def update_contact(email: str, new_email: str, name: str = "") -> tuple[bool, str]:
    """Saves a corrected address and/or name. A changed address goes back to 'pending'."""
    old = (email or "").strip().lower()
    new = (new_email or "").strip().lower()
    changed = new != old
    if changed:  # same rules as an upload (network check happens before the database is opened)
        reason = check_email(new)
        if reason:
            return False, f"{new or 'The empty address'} can't be used: {reason}."
        if _domain_is_dead(new):
            return False, f"{new} can't be used: that domain has no mail server, so the email would bounce."

    with db.session() as conn:
        row = conn.execute("SELECT status FROM contacts WHERE email = ?", (old,)).fetchone()
        if not row:
            return False, "That contact is no longer in the list."
        if row[0] not in EDITABLE:
            return False, f"This contact is already '{row[0]}', so it can't be edited."
        if not changed:
            conn.execute("UPDATE contacts SET name = ? WHERE email = ?", (clean_name(name), old))
            return True, "Name saved."
        if suppression.is_suppressed(new, conn):
            return False, f"{new} has unsubscribed, bounced or complained, so it can't be emailed."
        if conn.execute("SELECT 1 FROM contacts WHERE email = ?", (new,)).fetchone():
            return False, f"{new} is already in your list."
        conn.execute(
            "UPDATE contacts SET email = ?, name = ?, status = 'pending', attempts = 0, last_error = NULL, "
            "sent_at = NULL WHERE email = ?",
            (new, clean_name(name), old),
        )
        _record(conn, old, f"corrected by you to {new}")
    return True, f"Saved: {new}"


def remove_contacts(emails: list[str]) -> tuple[int, int]:
    """Removes not-yet-emailed contacts. Returns (removed, kept because they can't be removed)."""
    removed = kept = 0
    with db.session() as conn:
        for email in dict.fromkeys((e or "").strip().lower() for e in emails):
            cur = conn.execute(
                f"DELETE FROM contacts WHERE email = ? AND status IN ({','.join('?' * len(EDITABLE))})",
                (email, *EDITABLE),
            )
            if cur.rowcount:
                _record(conn, email, "removed by you")
                removed += 1
            else:
                kept += 1
    return removed, kept
