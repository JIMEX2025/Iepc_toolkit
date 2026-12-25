import importlib

import pytest

from pipeline import bounces, insights, suppression, verifier

REAL_SYNC = bounces.sync


class Reply:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


def test_bad_addresses_are_held(sandbox):
    assert verifier.check("a@gmial.com")[0] == "bad" and verifier.check("info@firm.in")[0] == "ok"
    assert [r["email"] for r in verifier.held()] == ["a@gmial.com"]


def test_brake_stops_a_bad_run_only(sandbox, monkeypatch):
    from sender import engine

    sent = [f"u{i}@firm.in" for i in range(20)]
    monkeypatch.setattr(bounces, "bounced_among", lambda s: 1)
    assert engine.bounce_brake(sent) == ""
    monkeypatch.setattr(bounces, "bounced_among", lambda s: 2)
    assert "2 of the last 20" in engine.bounce_brake(sent)
    assert engine.bounce_brake(sent[:19]) == ""


def test_causes_are_explained():
    rows = [{"email": "a@x.in", "type": "hard", "reason": "550 5.1.1 user unknown"},
            {"email": "b@x.in", "type": "blocked", "reason": "rejected by policy"}]
    assert {c["title"] for c in insights.summary(rows)} == {"Mailbox does not exist", "Refused by the receiving server"}


def test_brevo_bounces_are_listed_suppressed_and_exported(sandbox, monkeypatch):
    def get(url, headers, params, timeout):
        hit = params["event"] == "hardBounces"
        return Reply({"events": [{"email": "x@firm.in", "reason": "no such user", "subject": "=Hi",
                                  "date": "2026-12-20T10:00:00Z", "messageId": "m1"}] if hit else []})

    monkeypatch.setattr(bounces.requests, "get", get)
    assert REAL_SYNC()[0] and REAL_SYNC()[0]  # twice: no duplicates
    assert suppression.is_suppressed("x@firm.in") and len(bounces.rows()) == 1
    from fastapi.testclient import TestClient

    client = TestClient(importlib.import_module("ui.dashboard").app)
    assert client.get("/api/bounces").json()["rows"][0]["reason"] == "no such user"
    text = client.get("/api/bounces/export").text
    assert "x@firm.in" in text and "'=Hi" in text
    assert client.get("/api/removed/export").status_code == 200


def test_send_run_holds_bad_address_and_fills_the_batch(sandbox, monkeypatch):
    import pandas as pd

    from monitor import dns_check
    from pipeline import clean_contacts
    from sender import engine
    from sender.brevo_client import SendResult
    from agent import invitation

    path = sandbox / "c.xlsx"
    pd.DataFrame([[f"u{i}@example.com", ""] for i in range(5)], columns=["Email", "Name"]).to_excel(path, index=False)
    clean_contacts.clean_and_store(str(path), verify_mx=False)
    invitation.save_invitation("Join us", "We would love to see you at our annual gathering next month. Reply for details.")
    monkeypatch.setenv("DAILY_LIMIT", "3")
    monkeypatch.setattr(suppression, "sync_remote", lambda timeout=60: (True, "ok"))
    monkeypatch.setattr(engine, "is_safe_to_send", lambda: (True, "ok"))
    monkeypatch.setattr(dns_check, "cached_or_run", lambda *a, **k: {})
    monkeypatch.setattr(verifier, "check", lambda e: ("bad", "dead") if e.startswith("u1@") else ("ok", ""))
    sent = []
    monkeypatch.setattr(engine, "send_email", lambda to, *a: sent.append(to) or SendResult(True, "id"))
    assert engine.run_batch()["sent"] == 3
    assert sent == ["u0@example.com", "u2@example.com", "u3@example.com"]


def _contacts(sandbox, emails):
    import pandas as pd

    from pipeline import clean_contacts

    path = sandbox / "c.xlsx"
    pd.DataFrame([[e, ""] for e in emails], columns=["Email", "Name"]).to_excel(path, index=False)
    clean_contacts.clean_and_store(str(path), verify_mx=False)


def test_openbounce_results_hold_undeliverable_and_can_be_released(sandbox):
    from pipeline import db

    _contacts(sandbox, ["a@firm.in", "b@firm.in", "c@firm.in"])
    csv_text = "Email,Status,Reason\na@firm.in,deliverable,\nb@firm.in,undeliverable,no such mailbox\nc@firm.in,risky,catch-all\n"
    counts = verifier.import_results(csv_text.encode())
    assert (counts["undeliverable"], counts["deliverable"], counts["risky"], counts["applied"]) == (1, 1, 1, 1)
    assert verifier.check("b@firm.in")[0] == "bad" and verifier.check("a@firm.in")[0] == "ok"
    row = next(r for r in bounces.all_rows() if r["email"] == "b@firm.in")
    assert row["type"] == "undeliverable" and row["source"] == "openbounce" and "no such mailbox" in row["reason"]
    assert verifier.release("b@firm.in") is True
    with db.session() as conn:
        assert conn.execute("SELECT status FROM contacts WHERE email='b@firm.in'").fetchone()[0] == "pending"
    assert verifier.check("b@firm.in")[0] == "ok"


def test_import_rejects_files_without_the_right_columns(sandbox):
    with pytest.raises(ValueError):
        verifier.import_results(b"name,phone\nx,1\ny,2\n")
    with pytest.raises(ValueError):
        verifier.import_results(b"email\n")


def test_full_list_has_every_kind_with_dates(sandbox):
    _contacts(sandbox, ["w@firm.in"])
    suppression.suppress("w@firm.in", "hard_bounce", "webhook")  # recorded by the webhook only
    suppression.suppress("u@firm.in", "unsubscribed")  # not a bounce
    verifier.check("typo@gmial.com")
    kinds = {(r["email"], r["type"]) for r in bounces.all_rows()}
    assert kinds == {("w@firm.in", "hard"), ("typo@gmial.com", "held")}
    assert all(r["at"] and r["advice"] for r in bounces.all_rows())
