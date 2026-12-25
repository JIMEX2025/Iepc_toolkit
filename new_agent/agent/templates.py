"""Ready-made HTML invitations.

Every .html file in email_templates/ can be picked in the dashboard. The file itself is never
modified. At send time a few things are filled in on a copy:
  * {name} / {first_name}, with a formal salutation (recipient names are never used)
  * the working one-click unsubscribe link ({unsubscribe_url})
  * the "View it in your browser" link ({view_url})

A template with its own unsubscribe link also has its own footer, so nothing is added to it. Only a
template WITHOUT one gets the "why you got this" + postal address + unsubscribe line appended.
"""

from __future__ import annotations

import hashlib
import html as htmllib
import os
import re
from pathlib import Path

TEMPLATE_DIR = Path(__file__).parent.parent / "email_templates"

# Optional extras per template (file name without .html). Files not listed here work too.
META = {
    "jimex_2027_electrical": {
        "label": "JIMEX 2027 - Electrical, Automation, Solar & Energy Expo",
        # The suggested subject lines shown in the dashboard. The first is the default.
        "subjects": [
            "Indian exporters: meet Arab and Gulf buyers, JIMEX 2027",
            "Meet Arab and Gulf importers in Amman: JIMEX 2027",
            "Take your products to Arab and Gulf buyers: JIMEX 2027",
            "Electrical, solar and automation exporters: meet Arab buyers",
            "Indian exporters: exhibit to Arab and Gulf markets, Amman 2027",
        ],
    },
}

# Every email is worded formally and never uses the contact's name. {name} / {first_name} become this.
SALUTATION = "Sir/Madam"

# <a href="mailto:...?subject=Unsubscribe..."> or href="{unsubscribe_url}"
_UNSUB_HREF_RE = re.compile(
    r"""(href\s*=\s*)(["'])(?:mailto:[^"']*subject=Unsubscribe[^"']*|\{\s*unsubscribe_url\s*\})\2""", re.I
)


# The line that only makes sense inside the email, so the browser version leaves it out.
_VIEW_BLOCK_RE = re.compile(r"(?s)<!-- view-in-browser:start -->.*?<!-- view-in-browser:end -->\s*")


# Backup "view in browser" link, filled in by Brevo itself ({{ mirror }}).
# Set BREVO_MIRROR_LINK=off in .env if it doesn't work in your test email.
_MIRROR_RE = re.compile(r"(?s)<!-- mirror:start -->.*?<!-- mirror:end -->")


def list_templates() -> list[dict]:
    out = []
    for path in sorted(TEMPLATE_DIR.glob("*.html")):
        meta = META.get(path.stem, {})
        out.append({"id": path.stem, "label": meta.get("label") or path.stem.replace("_", " "),
                    "subjects": meta.get("subjects", [])})
    return out


def load_template(template_id: str) -> str:
    # Look the id up among real files, so a crafted id can never read another file.
    for path in TEMPLATE_DIR.glob("*.html"):
        if path.stem == template_id:
            return path.read_text(encoding="utf-8")
    raise ValueError(f"Email template not found: {template_id!r}")


def version(template_id: str) -> str:
    return hashlib.sha256(load_template(template_id).encode()).hexdigest()[:16]


def render(template_id: str, salutation: str, unsub: str, footer_note: str, view_url: str = "") -> tuple[str, str]:
    """Returns (page, added) where added is the footer we had to append ('' for a complete template).

    footer_note is already HTML-escaped plain text. Leave view_url empty for the browser version.
    """
    page = load_template(template_id)

    page = re.sub(r"\{\s*(name|first_name)\s*\}", salutation, page, flags=re.I)

    if not view_url:
        page = _VIEW_BLOCK_RE.sub("", page)
    if os.environ.get("BREVO_MIRROR_LINK", "on").strip().lower() == "off":
        page = _MIRROR_RE.sub("", page)
    page = re.sub(r"\{\s*view_url\s*\}", lambda _: htmllib.escape(view_url, quote=True), page)

    href = htmllib.escape(unsub, quote=True)
    page, links = _UNSUB_HREF_RE.subn(lambda m: f"{m.group(1)}{m.group(2)}{href}{m.group(2)}", page)
    if links:
        return page, ""

    added = (
        '<p style="margin:0;padding:10px 16px;text-align:center;font-family:Arial,Helvetica,sans-serif;'
        f'font-size:12px;line-height:18px;color:#666666">{footer_note}<br>'
        f'<a href="{href}" style="color:#666666">Unsubscribe</a></p>'
    )
    head, sep, tail = page.rpartition("</body>")
    return (f"{head}{added}\n{sep}{tail}" if sep else page + added), added


def visible_html(page: str) -> str:
    """Drops comments, <head> and the hidden preview line, ready for the plain-text twin."""
    page = _MIRROR_RE.sub("", page)  # Brevo tag: keep it out of the plain-text copy
    page = re.sub(r"(?s)<!--.*?-->", "", page)
    page = re.sub(r"(?is)<head\b.*?</head>", "", page)
    page = re.sub(r"""(?is)<div\b[^>]*style\s*=\s*["'][^"']*display\s*:\s*none[^>]*>.*?</div>""", "", page)
    return "\n".join(line.strip() for line in page.splitlines())
