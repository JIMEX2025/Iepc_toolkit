"""Outlook reader and the backup order, against a simulated Microsoft (no network)."""
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient

from pipeline import clean_contacts, outlook_replies, replies_store
from ui import dashboard as dash


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


def _msg(sender, subject, body, when="2026-12-25T05:43:00Z"):
    return {"from": {"emailAddress": {"address": sender, "name": "N"}}, "subject": subject,
            "body": {"content": body}, "receivedDateTime": when, "internetMessageId": "<a@x>"}


@pytest.fixture
def ms(sandbox, monkeypatch):
    class MS:
        messages, refuse, down, tokens = [], False, False, []

        def post(self, url, data=None, timeout=None):
            assert url.startswith("https://login.microsoftonline.com/tenant-1/")
            MS.tokens.append(data)
            if MS.refuse:
                return Resp({"error": "invalid_grant", "error_description": "AADSTS700082: expired\r\nTrace"}, 400)
            return Resp({"access_token": "at", "refresh_token": f"rt{len(MS.tokens)}"})

        def get(self, url, headers=None, timeout=None):
            if MS.down:
                raise requests.ConnectionError()
            if url.endswith("/me"):
                return Resp({"mail": "Team@Company.com"})
            return Resp({"value": MS.messages})

    fake = MS()
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-1")
    monkeypatch.setenv("OUTLOOK_TENANT_ID", "tenant-1")
    monkeypatch.setenv("FROM_EMAIL", "info@iepcin.com")
    monkeypatch.setattr(outlook_replies.requests, "post", fake.post)
    monkeypatch.setattr(outlook_replies.requests, "get", fake.get)
    monkeypatch.setattr(outlook_replies, "MIN_GAP_SECONDS", 0)
    outlook_replies._last.update(at=0.0, ok=None, message="")
    outlook_replies._pending.clear()
    path = sandbox / "c.xlsx"
    pd.DataFrame([["buyer@gulf.ae", "Buyer"]], columns=["Email", "Name"]).to_excel(path, index=False)
    clean_contacts.clean_and_store(str(path), verify_mx=False)
    return MS


def _connect():
    client = TestClient(dash.app, base_url="http://127.0.0.1:8000")
    go = client.get("/outlook/connect", follow_redirects=False)
    q = parse_qs(urlsplit(go.headers["location"]).query)
    assert q["redirect_uri"] == ["http://localhost:8000/outlook/callback"] and q["code_challenge_method"] == ["S256"]
    assert "client_secret" not in q
    return client, client.get("/outlook/callback", params={"code": "c", "state": q["state"][0]})


def test_connect_then_replies_come_from_outlook_without_asking_render(ms, monkeypatch):
    monkeypatch.setattr(dash, "fetch_replies", lambda: pytest.fail("Render must not be asked"))
    client, done = _connect()
    assert "team@company.com" in done.text
    ms.messages = [_msg("buyer@gulf.ae", "Interested", "Brochure please"),
                   _msg("spam@junk.com", "Cheap", "x"), _msg("team@company.com", "Re: me", "x")]
    out = client.get("/api/replies").json()
    client.get("/api/replies")
    assert out["connected"] and not out["backup"] and out["message"] == ""
    assert [r["from_email"] for r in replies_store.get_all()] == ["buyer@gulf.ae"]
    assert ms.tokens[-1]["refresh_token"] == "rt2"          # the newest token is the one used next


@pytest.mark.parametrize("problem", ["not signed in", "expired", "offline"])
def test_render_is_the_backup_when_outlook_fails(ms, monkeypatch, problem):
    client = TestClient(dash.app)
    if problem != "not signed in":
        _connect()
        ms.refuse, ms.down = problem == "expired", problem == "offline"
    asked = []
    monkeypatch.setattr(dash, "fetch_replies", lambda: (asked.append(1) or [], True))
    out = client.get("/api/replies").json()
    assert asked and out["backup"] and "backup" in out["message"] and "Trace" not in out["message"]


def test_backup_can_be_turned_off(ms, monkeypatch):
    monkeypatch.setenv("USE_REPLY_SERVICE", "false")
    monkeypatch.setattr(dash, "fetch_replies", lambda: pytest.fail("Render must not be asked"))
    out = TestClient(dash.app).get("/api/replies").json()
    assert out["connected"] is False and "Connect Outlook" in out["message"]


def test_a_forged_or_cancelled_sign_in_saves_nothing(ms):
    client = TestClient(dash.app)
    assert "no longer valid" in client.get("/outlook/callback", params={"code": "c", "state": "nope"}).text
    page = client.get("/outlook/callback", params={"error": "access_denied", "error_description": "<b>no</b>"}).text
    assert "<b>no" not in page and outlook_replies.connected_as() == ""
