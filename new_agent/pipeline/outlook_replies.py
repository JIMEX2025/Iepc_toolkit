"""Reads replies from an Outlook / Microsoft 365 mailbox through Microsoft Graph.

Microsoft no longer accepts a password (or app password) for reading Exchange Online mail, so you sign in
once on Microsoft's own page ("Connect Outlook" on the Replies page). The tool never sees your password; it
keeps a sign-in token in data/outlook_token.json. Keep that file private.

Read-only: the only mail permission asked for is Mail.Read. Which messages count as replies is decided the
same way as for the other mailbox reader (see mailbox_replies._is_reply)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests

from pipeline import db, mailbox_replies, replies_store
from shared import config

TOKEN_PATH = Path(__file__).resolve().parent.parent / "data" / "outlook_token.json"
SCOPES = "offline_access User.Read Mail.Read"
GRAPH = "https://graph.microsoft.com/v1.0"
MIN_GAP_SECONDS = 15
FIRST_RUN_DAYS = 30
OVERLAP = timedelta(hours=1)   # look back a little each time; already saved replies are never duplicated
MAX_PAGES = 20                 # 50 messages each
TIMEOUT = 25

_lock = threading.Lock()
_last = {"at": 0.0, "ok": None, "message": ""}
_pending: dict[str, tuple[str, str, float]] = {}   # state -> (PKCE verifier, redirect uri, started)


class SignInNeeded(Exception):
    """The message is safe to show on screen."""


def configured() -> bool:
    return bool(config.get("OUTLOOK_CLIENT_ID"))


def _authority() -> str:
    return f"https://login.microsoftonline.com/{config.get('OUTLOOK_TENANT_ID') or 'organizations'}/oauth2/v2.0"


def _load() -> dict:
    try:
        return json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_PATH.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKEN_PATH)


def connected_as() -> str:
    """The signed-in address, or "" when not connected."""
    data = _load()
    return data.get("account", "") if data.get("refresh_token") else ""


def status() -> dict:
    return {"configured": configured(), "account": connected_as()}


# ---------------------------------------------------------------- sign-in (authorization code + PKCE)
def start_sign_in(redirect_uri: str) -> str:
    """Returns the Microsoft sign-in page to send the browser to."""
    for state, (_, _, started) in list(_pending.items()):
        if time.time() - started > 900:
            _pending.pop(state, None)
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    _pending[state] = (verifier, redirect_uri, time.time())
    return f"{_authority()}/authorize?" + urlencode({
        "client_id": config.get("OUTLOOK_CLIENT_ID"), "response_type": "code", "redirect_uri": redirect_uri,
        "response_mode": "query", "scope": SCOPES, "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", "prompt": "select_account",
    })


def _token_request(fields: dict) -> dict:
    resp = requests.post(f"{_authority()}/token", timeout=TIMEOUT,
                         data={"client_id": config.get("OUTLOOK_CLIENT_ID"), "scope": SCOPES, **fields})
    body = resp.json()
    if resp.status_code != 200:
        # Only Microsoft's error text (starts with an AADSTS code), never tokens or the sign-in code.
        detail = str(body.get("error_description") or body.get("error") or resp.status_code).splitlines()[0]
        raise SignInNeeded(f"Microsoft refused the sign-in: {detail[:250]}")
    return body


def finish_sign_in(state: str, code: str) -> str:
    """Completes the sign-in. Returns the connected address."""
    pending = _pending.pop(state, None)
    if not pending or not code:
        raise SignInNeeded("That sign-in link is no longer valid. Press Connect Outlook again.")
    verifier, redirect_uri, _ = pending
    tokens = _token_request({"grant_type": "authorization_code", "code": code,
                             "redirect_uri": redirect_uri, "code_verifier": verifier})
    if not tokens.get("refresh_token"):
        raise SignInNeeded("Microsoft did not allow the tool to stay signed in. Ask your admin to approve the app.")
    me = requests.get(f"{GRAPH}/me", timeout=TIMEOUT, headers={"Authorization": f"Bearer {tokens['access_token']}"})
    me.raise_for_status()
    info = me.json()
    account = (info.get("mail") or info.get("userPrincipalName") or "").strip().lower()
    _save({"account": account, "refresh_token": tokens["refresh_token"]})
    with db.session() as conn:      # a new sign-in may be a different mailbox: look back again
        mailbox_replies._kv(conn, "outlook_since", "")
    _last.update(at=0.0, ok=None, message="")
    return account


def _access_token() -> str:
    data = _load()
    if not data.get("refresh_token"):
        raise SignInNeeded("Outlook is not connected yet. Press Connect Outlook.")
    try:
        tokens = _token_request({"grant_type": "refresh_token", "refresh_token": data["refresh_token"]})
    except SignInNeeded as e:
        raise SignInNeeded(f"{e} Press Connect Outlook to sign in again.") from None
    if tokens.get("refresh_token"):          # Microsoft hands out a new one each time: keep the newest
        _save({**data, "refresh_token": tokens["refresh_token"]})
    return tokens["access_token"]


# ---------------------------------------------------------------- reading
def _item(m: dict) -> dict | None:
    sender = (m.get("from") or {}).get("emailAddress") or {}
    addr = (sender.get("address") or "").strip().lower()
    if "@" not in addr:
        return None
    try:
        when = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00")).astimezone(timezone.utc)
    except (KeyError, ValueError):
        return None
    message_id = (m.get("internetMessageId") or "").strip()
    return {"from_email": addr, "from_name": (sender.get("name") or "").strip(),
            "subject": (m.get("subject") or "").strip(),
            "body_text": ((m.get("body") or {}).get("content") or "").strip()[:mailbox_replies.MAX_BODY],
            "received_at": when.isoformat(timespec="seconds"), "is_read": 0,
            "raw_payload": str({"MessageId": message_id}) if message_id else ""}


def _run() -> tuple[bool, str]:
    headers = {"Authorization": f"Bearer {_access_token()}", "Prefer": 'outlook.body-content-type="text"'}
    with db.session() as conn:
        saved = mailbox_replies._kv(conn, "outlook_since")
    if saved:
        since = datetime.fromisoformat(saved) - OVERLAP
    else:
        since = datetime.now(timezone.utc) - timedelta(days=FIRST_RUN_DAYS)
    url = f"{GRAPH}/me/mailFolders/inbox/messages?" + urlencode({
        "$filter": f"receivedDateTime ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "$orderby": "receivedDateTime asc", "$top": "50",
        "$select": "subject,from,receivedDateTime,body,internetMessageId",
    })
    own, found, newest = connected_as(), [], None
    for _ in range(MAX_PAGES):
        resp = requests.get(url, headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        page = resp.json()
        for m in page.get("value", []):
            item = _item(m)
            if not item:
                continue
            newest = item["received_at"]
            if mailbox_replies._is_reply(item, own):
                found.append(item)
        url = page.get("@odata.nextLink")
        if not url:
            break
    new = replies_store.save_many(found)
    if newest:
        with db.session() as conn:
            mailbox_replies._kv(conn, "outlook_since", newest)
    return True, f"{new} new repl{'y' if new == 1 else 'ies'} from Outlook."


def sync() -> dict | None:
    """Checks Outlook (at most every few seconds). Never raises. None = not set up."""
    if not configured():
        return None
    if not _lock.acquire(blocking=False):
        return dict(_last)
    try:
        if time.time() - _last["at"] >= MIN_GAP_SECONDS:
            try:
                ok, message = _run()
            except SignInNeeded as e:
                ok, message = False, str(e)
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else "?"
                ok, message = False, f"Outlook refused the request (error {code}). Check that the account has a mailbox."
            except requests.RequestException:
                ok, message = False, "Couldn't reach Outlook. Check the internet connection."
            except Exception as e:  # noqa: BLE001 - the page must keep working
                ok, message = False, f"Outlook check failed ({type(e).__name__})."
            _last.update(at=time.time(), ok=ok, message=message)
        return dict(_last)
    finally:
        _lock.release()
