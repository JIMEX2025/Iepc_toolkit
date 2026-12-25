import imaplib
from email.message import EmailMessage

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from pipeline import clean_contacts, mailbox_replies, replies_store


def _mail(sender, subject, body, date="Fri, 25 Dec 2026 11:13:00 +0530", mid="<m1@x>"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"], m["Message-ID"] = sender, "me@gmail.com", subject, date, mid
    m.set_content(body)
    return m.as_bytes()


class FakeBox:
    messages: dict = {}
    opened: list = []
    fail = None

    def __init__(self, host, timeout=None):
        FakeBox.opened.append(host)

    def login(self, user, password):
        if FakeBox.fail:
            raise FakeBox.fail

    def select(self, folder, readonly=False):
        assert readonly, "the mailbox must be opened read-only"
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in sorted(FakeBox.messages))]
        assert "PEEK" in args[1], "fetching must not mark mail as read"
        return "OK", [(b"1 (BODY[] {10}", FakeBox.messages[int(args[0])]), b")"]

    def logout(self):
        pass


@pytest.fixture
def box(sandbox, monkeypatch):
    for k, v in dict(IMAP_USER="me@gmail.com", IMAP_PASSWORD="app-pass", FROM_EMAIL="info@iepcin.com").items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(mailbox_replies.imaplib, "IMAP4_SSL", FakeBox)
    monkeypatch.setattr(mailbox_replies, "MIN_GAP_SECONDS", 0)
    mailbox_replies._last.update(at=0.0, ok=None, message="")
    FakeBox.messages, FakeBox.opened, FakeBox.fail = {}, [], None
    path = sandbox / "c.xlsx"
    pd.DataFrame([["buyer@gulf.ae", "Buyer"]], columns=["Email", "Name"]).to_excel(path, index=False)
    clean_contacts.clean_and_store(str(path), verify_mx=False)
    return FakeBox


def test_only_real_replies_are_kept(box):
    box.messages = {
        1: _mail("Khalid <buyer@gulf.ae>", "Interested", "Please send the brochure.", mid="<a@x>"),      # a contact
        2: _mail("Sam <sam@other.com>", "Re: Meet Arab buyers", "Yes, tell me more.", mid="<b@x>"),     # "Re:" subject
        3: _mail("Stranger <spam@junk.com>", "Cheap watches", "Buy now", mid="<c@x>"),                   # unrelated
        4: _mail("Mail Delivery <mailer-daemon@googlemail.com>", "Re: delivery failed", "x", mid="<d@x>"),
        5: _mail("IEPC <info@iepcin.com>", "Re: my own mail", "x", mid="<e@x>"),
    }
    assert mailbox_replies.sync()["ok"] is True
    stored = {r["from_email"]: r for r in replies_store.get_all()}
    assert set(stored) == {"buyer@gulf.ae", "sam@other.com"}
    assert stored["buyer@gulf.ae"]["from_name"] == "Khalid" and "brochure" in stored["buyer@gulf.ae"]["body_text"]
    assert stored["buyer@gulf.ae"]["received_at"] == "2026-12-25T05:43:00+00:00"
    assert "<a@x>" in stored["buyer@gulf.ae"]["raw_payload"]


def test_nothing_is_fetched_twice_and_new_mail_is_picked_up(box):
    box.messages = {1: _mail("buyer@gulf.ae", "Re: x", "first", mid="<1@x>")}
    mailbox_replies.sync()
    box.messages[2] = _mail("buyer@gulf.ae", "Re: x", "second", date="Fri, 25 Dec 2026 12:00:00 +0530", mid="<2@x>")
    mailbox_replies.sync(); mailbox_replies.sync()
    assert sorted(r["body_text"] for r in replies_store.get_all()) == ["first", "second"]


def test_bad_password_gives_a_plain_message_and_not_a_crash(box):
    box.fail = imaplib.IMAP4.error("AUTHENTICATIONFAILED app-pass")
    out = mailbox_replies.sync()
    assert out["ok"] is False and "app password" in out["message"] and "app-pass" not in out["message"]


def test_switched_off_without_settings(sandbox, monkeypatch):
    monkeypatch.delenv("IMAP_USER", raising=False)
    assert mailbox_replies.sync() is None


def test_replies_page_works_with_the_mailbox_only(box, monkeypatch):
    import importlib

    monkeypatch.setenv("USE_REPLY_SERVICE", "false")
    dash = importlib.import_module("ui.dashboard")
    monkeypatch.setattr(dash, "fetch_replies", lambda: pytest.fail("the Render service must not be asked"))
    box.messages = {1: _mail("buyer@gulf.ae", "Re: JIMEX", "We want to exhibit.", mid="<z@x>")}
    body = TestClient(dash.app).get("/api/replies").json()
    assert body["connected"] is True and body["replies"][0]["body_text"] == "We want to exhibit."
