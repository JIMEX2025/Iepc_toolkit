"""Checks that the public "View it in your browser" page really works before emails link to it."""

from __future__ import annotations

import requests

from agent import templates
from shared import config


def check(template_id: str) -> tuple[str, str]:
    """Returns (status, message). status: ok | missing | outdated | unknown."""
    url = f"{config.service_url()}/view-check/{template_id}"
    try:
        r = requests.get(url, timeout=30)
        if r.status_code == 404:
            return "missing", (
                "The “View it in your browser” page isn't on Render yet, so that link would be broken. "
                "Commit and push the project so Render redeploys, then try again."
            )
        r.raise_for_status()
        if r.json().get("version") != templates.version(template_id):
            return "outdated", "Render has an older copy of this email design. Push your latest changes so the browser view matches."
    except (requests.RequestException, ValueError):
        return "unknown", "Couldn't check the “View it in your browser” page. Open that link in your test email."
    return "ok", ""
