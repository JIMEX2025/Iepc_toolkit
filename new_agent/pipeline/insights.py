"""Plain-language answer to 'why do my emails bounce, and what do I fix?'"""

from __future__ import annotations

import re

# key -> (title, what to do)
CAUSES = {
    "mailbox": ("Mailbox does not exist", "The person has left or the address is wrong. Delete it or get the new "
                "address from the company website or your contact, then upload again."),
    "domain": ("Wrong or dead domain", "Check the spelling after the @. If the company website is gone, delete the contact."),
    "full": ("Mailbox full", "Try again in a few weeks, or ask for another address."),
    "refused": ("Refused by the receiving server", "Often not a wrong address. Check SPF, DKIM and DMARC in Brevo, "
                "send fewer per day and email only people who expect to hear from you."),
    "format": ("Badly written address", "Fix spaces, commas, missing @ or spelling in your sheet, then upload again."),
    "other": ("Other reason", "Read the reason in the list below. Remove the address if it keeps failing."),
}


def cause(row: dict) -> str:
    kind, why = row.get("type"), (row.get("reason") or "").lower()
    if re.search(r"full|quota|5\.2\.2", why):
        return "full"
    if kind in ("blocked", "spam") or re.search(r"spam|polic|spf|dkim|dmarc|blacklist|blocklist|reputation|5\.7\.", why):
        return "refused"
    if re.search(r"format|syntax|typo|role-based|disposable", why):
        return "format"
    if re.search(r"domain|mx|dns|host|mail server", why):
        return "domain"
    if kind in ("hard", "invalid", "undeliverable") or re.search(r"not exist|no such|unknown user|not found|5\.1\.1", why):
        return "mailbox"
    return "other"


def summary(rows: list[dict]) -> list[dict]:
    """Causes by number of different addresses, biggest first."""
    found: dict[str, set] = {}
    for r in rows:
        found.setdefault(cause(r), set()).add(r["email"])
    return [{"title": CAUSES[k][0], "advice": CAUSES[k][1], "count": len(v)}
            for k, v in sorted(found.items(), key=lambda kv: -len(kv[1]))]
