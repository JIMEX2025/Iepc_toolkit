"""Subject rotation and the pause between sends. Sending and sleeping are mocked."""
import time
from collections import Counter

import pandas as pd
import pytest

from agent import invitation, templates
from sender import engine
from sender.brevo_client import SendResult
from sender.rotation import next_subject

BODY = "Hi {first_name},\n\nWe would love to see you at our annual gathering next month. Reply for the details.\n\nThe Team"
REAL_SLEEP = engine._sleep
TPL = "jimex_2027_electrical"
SUGGESTED = templates.META[TPL]["subjects"]


@pytest.fixture
def run(sandbox, monkeypatch):
    from monitor import dns_check
    from pipeline import clean_contacts, suppression

    monkeypatch.setenv("ORG_ADDRESS", "Delhi, India")
    monkeypatch.setenv("WARMUP_ENABLED", "false")
    monkeypatch.setenv("DAILY_LIMIT_CEILING", "300")
    monkeypatch.setenv("SEND_DELAY_MIN", "1")
    monkeypatch.setenv("SEND_DELAY_MAX", "10")
    monkeypatch.setattr(suppression, "sync_remote", lambda timeout=60: (True, "synced"))
    monkeypatch.setattr(engine, "is_safe_to_send", lambda: (True, "ok"))
    monkeypatch.setattr(dns_check, "cached_or_run",
                        lambda *a, **k: {d: {"status": "ok"} for d in ("spf", "dkim", "dmarc")})
    monkeypatch.setattr(dns_check, "blockers", lambda dns: [])
    events = []
    monkeypatch.setattr(engine, "_sleep", lambda s: events.append(("sleep", s)))

    def go(count, n_subjects, result=lambda n: SendResult(True, "id")):
        path = sandbox / "c.xlsx"
        pd.DataFrame([[f"user{i}@example.com", "U"] for i in range(count)], columns=["Email", "Name"]).to_excel(path, index=False)
        clean_contacts.clean_and_store(str(path), verify_mx=False)
        names = [f"Subject number {i}" for i in range(n_subjects)]
        monkeypatch.setitem(templates.META, TPL, {"subjects": names})
        invitation.save_invitation(names[0], "", TPL)

        def fake(to, name, subject, html, text, unsub):
            events.append(("send", subject))
            return result(sum(e[0] == "send" for e in events))

        monkeypatch.setattr(engine, "send_email", fake)
        engine.run_batch()
        return events

    return go


def subjects_of(events):
    return [v for k, v in events if k == "send"]


def check_rotation(sent, n):
    for i in range(0, len(sent) - n + 1, n):
        assert len(set(sent[i:i + n])) == n
    counts = Counter(sent)
    assert len(counts) == n and max(counts.values()) - min(counts.values()) <= 1
    if n > 1:
        assert all(a != b for a, b in zip(sent, sent[1:]))


@pytest.mark.parametrize("count,n", [(200, 5), (200, 3), (100, 1), (203, 5), (300, 5)])
def test_rotation_and_pauses(run, count, n):
    events = run(count, n)
    sent = subjects_of(events)
    assert len(sent) == count
    check_rotation(sent, n)
    assert [k for k, _ in events] == ["send", "sleep"] * (count - 1) + ["send"]  # none after the last
    delays = [v for k, v in events if k == "sleep"]
    assert all(1 <= d <= 10 for d in delays) and len(set(delays)) > count // 2


def test_no_back_to_back_repeat_over_many_shuffles():
    deck, sent = {}, []
    for _ in range(5000):
        subject, deck = next_subject(["a", "b", "c"], deck)
        sent.append(subject)
    check_rotation(sent, 3)


def test_cycle_carries_over_to_the_next_run(run, monkeypatch):
    monkeypatch.setenv("DAILY_LIMIT", "7")
    run(20, 5)
    monkeypatch.setenv("DAILY_LIMIT", "14")
    check_rotation(subjects_of(run(20, 5)), 5)


def test_failed_attempt_does_not_use_up_a_subject(run):
    events = run(21, 5, lambda n: SendResult(False, "rejected") if n == 3 else SendResult(True, "id"))
    sent = subjects_of(events)
    check_rotation(sent[:2] + sent[3:], 5)
    assert [k for k, _ in events].count("sleep") == 20  # failures are paced too


def test_no_pause_when_only_skipped_contacts_remain(run, monkeypatch):
    from pipeline import suppression

    def result(n):
        suppression.suppress("user2@example.com", "unsubscribed")
        return SendResult(True, "id")

    assert [k for k, _ in run(3, 2, result)] == ["send", "sleep", "send"]


def test_delay_settings_are_capped_at_ten_seconds(monkeypatch):
    monkeypatch.setenv("SEND_DELAY_MIN", "20")
    monkeypatch.setenv("SEND_DELAY_MAX", "60")
    assert engine.delay_bounds() == (10, 10)
    monkeypatch.delenv("SEND_DELAY_MIN")
    monkeypatch.delenv("SEND_DELAY_MAX")
    assert engine.delay_bounds() == (1, 10)


def test_next_send_really_waits(run, monkeypatch):
    monkeypatch.setattr(engine, "_sleep", REAL_SLEEP)
    monkeypatch.setenv("SEND_DELAY_MIN", "0.2")
    monkeypatch.setenv("SEND_DELAY_MAX", "0.3")
    times = []
    run(4, 1, lambda n: times.append(time.monotonic()) or SendResult(True, "id"))
    assert len(times) == 4 and all(b - a >= 0.2 for a, b in zip(times, times[1:]))


def test_saving_any_suggested_subject_rotates_all_five():
    for saved in SUGGESTED:
        assert invitation.subject_pool({"subject": saved, "template": TPL}) == SUGGESTED


def test_own_subject_is_not_replaced():
    assert invitation.subject_pool({"subject": "My own subject", "template": TPL}) == ["My own subject"]
    assert invitation.subject_pool({"subject": SUGGESTED[0]}) == [SUGGESTED[0]]  # own message, no design


def test_every_rotated_subject_is_spam_checked(sandbox, monkeypatch):
    monkeypatch.setenv("ORG_ADDRESS", "Delhi, India")
    monkeypatch.setitem(templates.META, TPL, {"subjects": ["A normal subject", "FREE MONEY NOW"]})
    rep = invitation.preflight_report({"subject": "A normal subject", "body": "", "template": TPL})
    assert not rep["ok"] and any("CAPS" in b for b in rep["blocks"])
