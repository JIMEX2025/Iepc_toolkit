"""Data must still be there after the program is closed and started again (e.g. the next day)."""

import json

import pandas as pd
import pytest
import requests

from agent import invitation
from sender import engine
from sender.brevo_client import SendResult

R1 = {"id": 1, "from_email": "a@example.com", "from_name": "A", "subject": "Re: Hi", "body_text": "yes please",
      "body_html": "", "received_at": "2026-12-11T10:00:00+00:00", "raw_payload": "{}", "is_read": 0}
R2 = {"id": 2, "from_email": "b@example.com", "from_name": "B", "subject": "Re: Hi", "body_text": "count me in",
      "body_html": "", "received_at": "2026-12-12T09:00:00+00:00", "raw_payload": "{}", "is_read": 0}


class _Resp:
    def __init__(self, data): self.data = data
    def raise_for_status(self): pass
    def json(self): return self.data


def _render(monkeypatch, replies=None, down=False):
    from ui import dashboard

    def get(url, **k):
        if down:
            raise requests.ConnectionError("render is asleep")
        return _Resp({"replies": replies})
    monkeypatch.setattr(dashboard.requests, "get", get)
    return dashboard


# ---------------------------------------------------------------- replies
def test_replies_survive_restart_and_render_being_down(sandbox, monkeypatch):
    dash = _render(monkeypatch, [R1, R2])
    replies, connected = dash.fetch_replies()
    assert connected and [r["from_email"] for r in replies] == ["b@example.com", "a@example.com"]  # newest first

    # "Next day": the dashboard restarts (empty memory) and Render is unreachable / was wiped.
    dash._cache.update(replies=[], connected=False)
    dash = _render(monkeypatch, down=True)
    replies, connected = dash.fetch_replies()
    assert connected is False and len(replies) == 2 and replies[0]["body_text"] == "count me in"

    dash._cache.update(replies=[], connected=False)
    dash = _render(monkeypatch, [])  # Render came back with an empty database
    replies, connected = dash.fetch_replies()
    assert connected and len(replies) == 2


def test_replies_are_not_duplicated_and_new_ids_do_not_overwrite(sandbox, monkeypatch):
    dash = _render(monkeypatch, [R1])
    dash.fetch_replies(); dash.fetch_replies()
    assert len(dash.fetch_replies()[0]) == 1

    # Render was wiped and numbers its next reply id 1 again: it must be added, not overwrite reply A.
    other = dict(R2, id=1)
    dash = _render(monkeypatch, [other])
    replies, _ = dash.fetch_replies()
    assert {r["from_email"] for r in replies} == {"a@example.com", "b@example.com"}
    assert len({r["id"] for r in replies}) == 2  # local ids stay unique


def test_read_flag_is_never_lost(sandbox, monkeypatch):
    from pipeline import replies_store

    dash = _render(monkeypatch, [R1])
    rid = dash.fetch_replies()[0][0]["id"]
    replies_store.mark_read(rid)
    dash.fetch_replies()  # Render still says unread
    assert replies_store.get_all()[0]["is_read"] == 1
    assert replies_store.get_all(unread_only=True) == []


def test_api_replies_returns_stored_replies(sandbox, monkeypatch):
    from fastapi.testclient import TestClient

    dash = _render(monkeypatch, [R1, R2])
    client = TestClient(dash.app)
    assert len(client.get("/api/replies").json()["replies"]) == 2
    dash = _render(monkeypatch, down=True)
    d = client.get("/api/replies").json()
    assert d["connected"] is False and len(d["replies"]) == 2


# ---------------------------------------------------------------- sent emails
@pytest.fixture
def sending(sandbox, monkeypatch):
    from monitor import dns_check
    from pipeline import clean_contacts, suppression

    p = sandbox / "c.xlsx"
    pd.DataFrame([["x@example.com", "X"], ["y@example.com", "Y"]], columns=["Email", "Name"]).to_excel(p, index=False)
    clean_contacts.clean_and_store(str(p), verify_mx=False)
    invitation.save_invitation("Join us, {first_name}", "Hi {first_name},\n\nWe would love to see you at our annual gathering next month. Reply to this email for the details and we will gladly help.\n\nWarm regards,\nThe Team")
    monkeypatch.setattr(suppression, "sync_remote", lambda timeout=60: (True, "synced"))
    monkeypatch.setattr(engine, "is_safe_to_send", lambda: (True, "ok"))
    monkeypatch.setattr(dns_check, "cached_or_run", lambda *a, **k: {"spf": {"status": "ok"}, "dkim": {"status": "ok"}, "dmarc": {"status": "ok"}})
    monkeypatch.setattr(engine, "send_email", lambda *a: SendResult(True, "<id>"))
    return sandbox


def test_sent_email_content_is_stored(sending):
    import sqlite3
    from pipeline import db

    engine.run_batch()
    conn = db.connect(); conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT email, status, subject, body_text FROM send_log WHERE status='sent'").fetchall()
    conn.close()
    assert len(rows) == 2
    assert rows[0]["subject"] == "Join us, Sir/Madam" and "annual gathering" in rows[0]["body_text"]


# ---------------------------------------------------------------- last send run
def test_last_run_is_shown_after_restart(sending):
    summary = engine.run_batch()
    assert summary["sent"] == 2
    before = engine.snapshot()

    # Simulate closing and re-opening the program: memory is empty again.
    engine.STATE.clear(); engine.STATE.update(engine._fresh_state())
    after = engine.snapshot()
    assert after["running"] is False and after["run_id"] == before["run_id"]
    assert after["sent"] == 2 and after["total"] == 2
    assert {q["email"]: q["state"] for q in after["queue"]} == {"x@example.com": "sent", "y@example.com": "sent"}
    assert any("SENT x@example.com" in l for l in after["lines"])
    assert after["stopped"] is None


def test_interrupted_run_is_labelled(sandbox):
    from pipeline import persist

    persist.save_run("20261212-010101", {**engine._fresh_state(), "run_id": "20261212-010101", "total": 5, "sent": 2,
                                         "running": True}, complete=False)
    engine.STATE.clear(); engine.STATE.update(engine._fresh_state())
    snap = engine.snapshot()
    assert snap["running"] is False and snap["sent"] == 2 and "interrupted" in snap["stopped"]


def test_no_saved_run_means_empty_page(sandbox):
    engine.STATE.clear(); engine.STATE.update(engine._fresh_state())
    snap = engine.snapshot()
    assert snap["queue"] == [] and snap["run_id"] == ""


# ---------------------------------------------------------------- state files
def test_state_files_are_backed_up_and_restored(sandbox):
    from monitor import warmup
    from pipeline import persist

    invitation.save_invitation("Subject here", "Body of the invitation goes here, long enough.")
    engine.save_quota("2026-12-12", 12)
    engine.set_state(tested_to="me@example.com")
    warmup.record_send_day()

    saved = {k: (p := __import__("importlib").import_module(m)) and getattr(p, a)
             for k, (m, a) in persist.FILES.items()}
    contents = {k: v.read_text(encoding="utf-8") for k, v in saved.items() if v.exists()}
    assert {"quota", "state", "warmup", "invitation"} <= set(contents)

    for path in saved.values():  # the data/*.json files get deleted...
        path.unlink(missing_ok=True)
    result = persist.sync_files_with_db()  # ...and the next start brings them back
    assert result["invitation"] == "restored" and result["quota"] == "restored"
    for k, text in contents.items():
        assert saved[k].read_text(encoding="utf-8") == text
    assert json.loads(saved["quota"].read_text())["sent_today"] == 12
    assert engine.INVITATION_PATH.exists()


def test_existing_files_are_backed_up_on_first_start(sandbox):
    from pipeline import persist

    engine.INVITATION_PATH.write_text(json.dumps({"subject": "old", "body": "an invitation from an older install"}))
    assert persist.sync_files_with_db()["invitation"] == "backed up"
    assert "older install" in persist.kv_get("file:invitation")


# ---------------------------------------------------------------- soft bounces
def test_soft_bounce_count_survives_render_wipe(monkeypatch):
    from pipeline import suppression

    class R:
        status_code = 200
        def __init__(self, d): self.d = d
        def raise_for_status(self): pass
        def json(self): return self.d

    def make(events):
        return lambda url, **k: R({"unsubscribes": []} if url.endswith("/api/unsubscribes") else {"events": events})

    bounce = lambda t: {"email": "s@example.com", "event": "soft_bounce", "created_at": t}
    monkeypatch.setattr(requests, "get", make([bounce("2026-12-10T10:00:00"), bounce("2026-12-11T10:00:00")]))
    assert suppression.sync_remote()[0] and not suppression.is_suppressed("s@example.com")
    monkeypatch.setattr(requests, "get", make([]))              # Render wiped
    suppression.sync_remote()
    assert not suppression.is_suppressed("s@example.com")
    monkeypatch.setattr(requests, "get", make([bounce("2026-12-12T10:00:00")]))   # a 3rd bounce after the wipe
    suppression.sync_remote()
    assert suppression.is_suppressed("s@example.com")
    # re-syncing the same history never double counts
    monkeypatch.setattr(requests, "get", make([bounce("2026-12-12T10:00:00")] * 1))
    assert suppression.sync_remote()[0]


def test_sync_with_hard_bounce_after_soft_bounce_does_not_lock(monkeypatch):
    import time
    from pipeline import suppression

    class R:
        status_code = 200
        def __init__(self, d): self.d = d
        def raise_for_status(self): pass
        def json(self): return self.d

    events = [{"email": "s@example.com", "event": "soft_bounce", "created_at": "t1"},
              {"email": "h@example.com", "event": "hard_bounce", "created_at": "t2"}]
    monkeypatch.setattr(requests, "get", lambda url, **k: R({"unsubscribes": []} if url.endswith("/api/unsubscribes") else {"events": events}))
    t0 = time.time()
    assert suppression.sync_remote()[0] and suppression.is_suppressed("h@example.com")
    assert time.time() - t0 < 5
