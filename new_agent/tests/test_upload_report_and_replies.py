import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from pipeline import clean_contacts, db, replies_store, reply_sender, suppression
from sender import brevo_client
from sender.brevo_client import SendResult


@pytest.fixture
def client(sandbox):
    import importlib

    return TestClient(importlib.import_module("ui.dashboard").app)


def _upload(sandbox, rows):
    path = sandbox / "c.xlsx"
    pd.DataFrame(rows, columns=["Email", "Name"]).to_excel(path, index=False)
    return clean_contacts.clean_and_store(str(path), verify_mx=False)


def test_duplicates_and_wrong_addresses_are_listed_with_dates(sandbox, client):
    _upload(sandbox, [["a@firm.in", "A"], ["a@firm.in", "A"], ["bad address", "B"], ["c@firm.in", "C"]])
    _upload(sandbox, [["c@firm.in", "C"], ["d@firm.in", "D"]])  # c is already on the list
    dup = client.get("/api/upload_report?kind=duplicates").json()
    assert dup["total"] == 2 and {r["reason"] for r in dup["rows"]} == {"duplicate in file", "already in list from earlier upload"}
    wrong = client.get("/api/upload_report?kind=wrong").json()
    assert wrong["total"] == 1 and wrong["rows"][0]["email"] == "bad address" and wrong["rows"][0]["removed_at"]
    assert client.get("/api/upload_summary").json() == {"uploaded": 3, "duplicates": 2, "wrong": 1}
    assert client.get("/api/upload_report?kind=duplicates&q=firm").json()["total"] == 2
    assert client.get("/api/upload_report?kind=duplicates&q=zzz").json()["total"] == 0


def test_date_range_separates_days(sandbox, client):
    _upload(sandbox, [["a@firm.in", "A"], ["a@firm.in", "A"], ["x", ""]])
    with db.session() as conn:
        conn.execute("UPDATE contacts SET added_at='2026-12-20 10:00:00'")
        conn.execute("UPDATE removed_contacts SET removed_at='2026-12-20 10:00:00'")
    today = "since=2026-12-21%2000:00:00&until=2026-12-22%2000:00:00"
    yesterday = "since=2026-12-20%2000:00:00&until=2026-12-21%2000:00:00"
    assert client.get(f"/api/upload_summary?{today}").json() == {"uploaded": 0, "duplicates": 0, "wrong": 0}
    assert client.get(f"/api/upload_summary?{yesterday}").json() == {"uploaded": 1, "duplicates": 1, "wrong": 1}
    assert client.get(f"/api/contacts?{today}").json()["total"] == 0
    row = client.get(f"/api/contacts?{yesterday}").json()["rows"][0]
    assert row["added_at"] == "2026-12-20 10:00:00"
    assert client.get("/api/contacts?since=garbage").status_code == 200  # a bad value never breaks the page
    assert "a@firm.in" in client.get(f"/api/contacts/export?{yesterday}").text
    assert "a@firm.in" in client.get(f"/api/removed/export?kind=duplicates&{yesterday}").text
    assert "a@firm.in" not in client.get(f"/api/removed/export?kind=duplicates&{today}").text


def _reply(payload=None):
    replies_store.save_many([{"id": 1, "from_email": "Buyer <buyer@gulf.ae>", "from_name": "Buyer", "subject": "Interested",
                              "body_text": "Please send details", "received_at": "2026-12-21T09:00:00Z",
                              "raw_payload": json.dumps(payload or {"MessageId": "<abc123@mail.example>"})}])
    return replies_store.get_all()[0]["id"]


def test_reply_goes_out_in_the_same_thread_and_is_saved(sandbox, client, monkeypatch):
    for k, v in dict(FROM_NAME="IEPC", FROM_EMAIL="info@iepcin.com", REPLY_TO_EMAIL="hello@reply.iepcin.com", BREVO_API_KEY="k").items():
        monkeypatch.setenv(k, v)
    sent = []

    class R:
        status_code = 201
        text = ""

    monkeypatch.setattr(brevo_client.requests, "post", lambda url, headers, json, timeout: sent.append(json) or R())
    rid = _reply()
    out = client.post("/api/replies/send", json={"reply_id": rid, "body": "Thank you, details attached."})
    assert out.status_code == 200
    assert sent[0]["to"] == [{"email": "buyer@gulf.ae"}] and sent[0]["subject"] == "Re: Interested"
    assert sent[0]["headers"]["In-Reply-To"] == "<abc123@mail.example>" and sent[0]["replyTo"]["email"] == "hello@reply.iepcin.com"
    assert "List-Unsubscribe" not in sent[0].get("headers", {})
    body = client.get("/api/replies").json()
    assert body["sent"][0]["body"] == "Thank you, details attached." and body["replies"][0]["is_read"] == 1


def test_reply_is_refused_for_blocked_or_empty(sandbox, client, monkeypatch):
    monkeypatch.setattr(brevo_client, "send_reply", lambda *a: pytest.fail("must not send"))
    rid = _reply()
    assert client.post("/api/replies/send", json={"reply_id": rid, "body": "  "}).status_code == 400
    suppression.suppress("buyer@gulf.ae", "hard_bounce")
    assert "do-not-email" in client.post("/api/replies/send", json={"reply_id": rid, "body": "Hi"}).json()["message"]
    assert client.post("/api/replies/send", json={"reply_id": 999, "body": "Hi"}).status_code == 400


def test_threading_headers_are_dropped_if_brevo_refuses_them(monkeypatch):
    for k in ("FROM_NAME", "FROM_EMAIL", "REPLY_TO_EMAIL", "BREVO_API_KEY"):
        monkeypatch.setenv(k, "x@y.z")
    calls = []

    class R:
        def __init__(self, code):
            self.status_code, self.text = code, "bad header"

    monkeypatch.setattr(brevo_client.requests, "post", lambda url, headers, json, timeout: calls.append(json) or R(400 if "headers" in json else 201))
    assert brevo_client.send_reply("a@b.co", "Re: x", "hi", "<id@x>").ok and len(calls) == 2 and "headers" not in calls[1]


def test_read_endpoint_marks_a_reply_read(sandbox, client):
    rid = _reply()
    client.post("/api/replies/read", json={"id": rid})
    assert replies_store.get_all()[0]["is_read"] == 1


def test_message_id_is_read_from_the_services_python_style_payload(sandbox):
    payload = str({"MessageId": "<abc@mail.example>", "Subject": "x", "From": {"Address": "a@b.co"}})
    assert reply_sender._message_id(payload) == "<abc@mail.example>"
    assert reply_sender._message_id("not a payload") is None
