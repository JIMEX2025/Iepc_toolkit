"""Editing the uploaded list, the browser view, suggested subjects and the single footer."""
import pytest
from fastapi.testclient import TestClient

from agent import invitation, templates, webview
from agent.safety_check import analyze
from pipeline import contacts_edit, db, email_status, suppression
from pipeline.tracker import log_event, mark
from sender import engine
from sender.brevo_client import SendResult
from shared.tokens import make_token

TPL = "jimex_2027_electrical"
SUBJECTS = templates.META[TPL]["subjects"]


@pytest.fixture(autouse=True)
def address(monkeypatch):
    monkeypatch.setenv("ORG_ADDRESS", "Delhi, India")


def add(*emails, status="pending"):
    with db.session() as conn:
        for e in emails:
            conn.execute("INSERT INTO contacts (email, name, status) VALUES (?, '', ?)", (e, status))


def emails():
    with db.session() as conn:
        return [r[0] for r in conn.execute("SELECT email FROM contacts ORDER BY rowid")]


def test_exactly_the_five_subjects_and_all_pass_the_spam_check():
    assert templates.list_templates()[0]["subjects"] == SUBJECTS and len(SUBJECTS) == 5
    for subject in SUBJECTS:
        m = invitation.build_message("a@firm.in", "", {"subject": subject, "body": "", "template": TPL})
        rep = analyze(m)
        assert rep["ok"] and not any("Subject" in w for w in rep["warnings"]), (subject, rep)
        assert not any("links" in w for w in rep["warnings"])


def test_footer_line_appears_once_and_browser_link_is_at_the_top():
    m = invitation.build_message("a@firm.in", "", {"subject": SUBJECTS[0], "body": "", "template": TPL})
    assert m.html.count("You received this email because") == 1
    assert m.text.count("You received this email because") == 1
    assert m.html.count(f'href="{m.unsubscribe_url}"') == 1
    assert 'r.mail.iepcin.com/tr/cl/iMERNfQB8x8' not in m.html  # the old tracked unsubscribe link
    assert m.view_url == f"https://svc.example.org/view/{TPL}/{make_token('a@firm.in')}"
    assert m.html.index("View it in your browser") < m.html.index("22nd Edition")
    assert m.view_url in m.text and "{view_url}" not in m.html


def test_browser_view_page():
    from webhook.main import app

    c = TestClient(app)
    token = make_token("a@firm.in")
    r = c.get(f"/view/{TPL}/{token}")
    assert r.status_code == 200 and "Exhibition Sectors" in r.text and f'href="/unsubscribe/{token}"' in r.text
    assert "View it in your browser" not in r.text and "{" + "view_url}" not in r.text
    assert r.headers["x-robots-tag"].startswith("noindex") and r.headers["referrer-policy"] == "no-referrer"
    assert c.get(f"/view/{TPL}/forged.token").status_code == 400
    assert c.get(f"/view/nope/{token}").status_code == 404
    assert c.get(f"/view-check/{TPL}").json()["version"] == templates.version(TPL)


def test_send_stops_if_browser_page_is_not_deployed(monkeypatch):
    add("a@firm.in")
    invitation.save_invitation(SUBJECTS[0], "", TPL)
    monkeypatch.setattr(webview, "check", lambda t: ("missing", "not on Render yet"))
    monkeypatch.setattr(engine.suppression, "sync_remote", lambda: (True, "ok"))
    monkeypatch.setattr(engine, "is_safe_to_send", lambda: (True, ""))
    monkeypatch.setattr(engine.dns_check, "cached_or_run", lambda d: {})
    monkeypatch.setattr(engine, "send_email", lambda *a: pytest.fail("must not send"))
    assert engine.run_batch()["stopped"] == "not on Render yet"


def test_edit_and_remove_contacts():
    add("wrong@firm.in", "two@firm.in", "three@firm.in")
    add("done@firm.in", status="sent")
    assert contacts_edit.update_contact("wrong@firm.in", "Right@Firm.in ", "ravi kumar")[0]
    assert emails()[0] == "right@firm.in"  # same position in the queue
    assert not contacts_edit.update_contact("right@firm.in", "bad-address")[0]
    assert not contacts_edit.update_contact("right@firm.in", "two@firm.in")[0]
    suppression.suppress("gone@firm.in", "unsubscribed")
    assert not contacts_edit.update_contact("right@firm.in", "gone@firm.in")[0]
    assert not contacts_edit.update_contact("done@firm.in", "new@firm.in")[0]
    assert contacts_edit.remove_contacts(["two@firm.in", "done@firm.in"]) == (1, 1)
    assert emails() == ["right@firm.in", "three@firm.in", "done@firm.in"]


def test_removed_contact_is_reported_as_removed_not_as_queued():
    add("x@firm.in")
    log_event("x@firm.in", "", "retry", "network error")
    contacts_edit.remove_contacts(["x@firm.in"])
    groups = {g["key"]: [r["email"] for r in g["rows"]] for g in email_status.report()["groups"]}
    assert groups["removed"] == ["x@firm.in"] and groups["failed"] == []


def test_contact_removed_during_a_run_is_not_emailed(monkeypatch):
    add("first@firm.in", "second@firm.in")
    invitation.save_invitation(SUBJECTS[0], "", TPL)
    monkeypatch.setattr(engine.suppression, "sync_remote", lambda: (True, "ok"))
    monkeypatch.setattr(engine, "is_safe_to_send", lambda: (True, ""))
    monkeypatch.setattr(engine.dns_check, "cached_or_run", lambda d: {})
    sent = []

    def fake(to, *a):
        sent.append(to)
        contacts_edit.remove_contacts(["second@firm.in"])
        return SendResult(True, "id")

    monkeypatch.setattr(engine, "send_email", fake)
    summary = engine.run_batch()
    assert sent == ["first@firm.in"] and summary["skipped"] == 1


def test_contact_api():
    from ui import dashboard

    add("a@firm.in", "b@firm.in")
    c = TestClient(dashboard.app)
    ok = c.post("/api/contacts/update", json={"email": "a@firm.in", "new_email": "c@firm.in", "name": "C"})
    assert ok.status_code == 200
    assert c.post("/api/contacts/update", json={"email": "c@firm.in", "new_email": "nope"}).status_code == 400
    assert c.post("/api/contacts/remove", json={"emails": ["b@firm.in"]}).json()["removed"] == 1
    assert [r["email"] for r in c.get("/api/contacts").json()["rows"]] == ["c@firm.in"]


def test_failed_database_block_is_rolled_back_and_unlocked():
    with pytest.raises(RuntimeError):
        with db.session() as conn:
            conn.execute("INSERT INTO contacts (email) VALUES ('half@firm.in')")
            raise RuntimeError("boom")
    assert emails() == []
    mark("nobody@firm.in", "sent")  # would raise "database is locked" if the connection had leaked
