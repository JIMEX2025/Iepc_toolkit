"""Send orchestration, shared by the dashboard and daily_runner.py.

Every real send passes these gates, in order. If any gate fails, NOTHING is sent:
  1. settings complete (.env)            4. warm-up daily cap not exceeded
  2. unsubscribe list synced (fail closed) 5. Brevo bounce / complaint rates healthy
  3. invitation passes the spam checklist
(Relaxed in this version: SPF/DMARC/DKIM only produce a warning, and a test email is recommended
but not required.) Then each individual email is re-checked and sent with a randomised pause."""

from __future__ import annotations

import json
import os
import random
import threading
import time
from datetime import date, datetime
from pathlib import Path

from agent import webview
from agent.invitation import INVITATION_PATH, build_message, invitation_hash, load_invitation, preflight_report, subject_pool
from agent.safety_check import analyze
from monitor import dns_check, warmup
from monitor.deliverability import is_safe_to_send
from pipeline import bounces, persist, suppression, verifier
from pipeline.email_checks import EMAIL_RE
from pipeline.tracker import bump_attempt, counts, get_batch, is_pending, log_event, mark
from sender.brevo_client import send_email
from sender.rotation import next_subject
from shared import config

DATA = Path(__file__).parent.parent / "data"
QUOTA_PATH = DATA / "send_quota.json"
STATE_PATH = DATA / "state.json"
LOCK_PATH = DATA / "send.lock"
LOCK_STALE_SECONDS = 600
MAX_DELAY_SECONDS = 10.0  # ceiling for the random pause, whatever .env says

def _fresh_state() -> dict:
    return {
        "running": False, "lines": [], "started": None, "finished": None,
        "sent": 0, "failed": 0, "skipped": 0, "retry": 0, "stopped": None,
        "phase": "", "phase_idx": 0,          # which safety gate / stage we are in
        "queue": [],                           # this run's recipients with live state
        "total": 0, "done": 0, "current": None, "next_at": None, "cap": 0,
        "run_id": "",
    }


STATE = _fresh_state()
PHASES = ["Settings", "Domain", "Unsubscribe list", "Deliverability", "Invitation", "Sending"]
_STATE_LOCK = threading.Lock()
_STOP = threading.Event()


# ---------------------------------------------------------------- small persistence helpers
def load_quota() -> tuple[str, int]:
    today = date.today().isoformat()
    try:
        data = json.loads(QUOTA_PATH.read_text(encoding="utf-8"))
        if data.get("date") == today:
            return today, int(data.get("sent_today", 0))
    except Exception:
        pass
    return today, 0


def save_quota(today: str, n: int) -> None:
    QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
    QUOTA_PATH.write_text(json.dumps({"date": today, "sent_today": n}), encoding="utf-8")
    persist.mirror_file("quota", QUOTA_PATH)


def get_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def set_state(**kw) -> None:
    st = get_state()
    st.update(kw)
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st), encoding="utf-8")
    persist.mirror_file("state", STATE_PATH)


def _acquire_lock() -> bool:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        if LOCK_PATH.exists() and time.time() - LOCK_PATH.stat().st_mtime > LOCK_STALE_SECONDS:
            LOCK_PATH.unlink()
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False


def _touch_lock() -> None:
    try:
        LOCK_PATH.touch()
    except OSError:
        pass


def _release_lock() -> None:
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def _log(msg: str) -> None:
    with _STATE_LOCK:
        STATE["lines"].append(msg)
        del STATE["lines"][:-400]
    print(msg, flush=True)


def _phase(idx: int) -> None:
    with _STATE_LOCK:
        STATE["phase_idx"] = idx
        STATE["phase"] = PHASES[idx]


def _q(i: int, state: str, detail: str = "") -> None:
    """Update recipient i of the current run (state: queued|sending|sent|failed|retry|skipped)."""
    with _STATE_LOCK:
        if i < len(STATE["queue"]):
            item = STATE["queue"][i]
            item["state"], item["detail"] = state, detail[:200]
            item["at"] = datetime.now().strftime("%H:%M:%S")
        STATE["current"] = STATE["queue"][i]["email"] if state == "sending" and i < len(STATE["queue"]) else None
        if state in ("sent", "failed", "retry", "skipped"):
            STATE["done"] = sum(1 for x in STATE["queue"] if x["state"] in ("sent", "failed", "retry", "skipped"))
            STATE[{"sent": "sent", "failed": "failed", "retry": "retry", "skipped": "skipped"}[state]] += 1


# ---------------------------------------------------------------- remember the last run across restarts
def _persist_run(complete: bool = False) -> None:
    """Save the current run (queue, log lines, counters) to the database. Never raises."""
    try:
        with _STATE_LOCK:
            run_id = STATE.get("run_id")
            if not run_id:
                return
            data = json.loads(json.dumps(STATE, default=str))
        data["running"] = False
        persist.save_run(run_id, data, complete)
    except Exception:  # noqa: BLE001 - saving history must never interrupt a send
        pass


def _restore_last_run() -> None:
    """After a restart, show the previous run in the 'Send live' tab instead of an empty page."""
    if STATE.get("running") or STATE.get("run_id"):
        return
    try:
        saved = persist.load_last_run()
    except Exception:  # noqa: BLE001
        return
    if not saved:
        return
    data = dict(saved["state"])
    data["running"] = False
    data["next_at"], data["current"] = None, None
    if not data.get("finished"):
        data["finished"] = saved["updated_at"]
    if not saved["complete"] and not data.get("stopped"):
        data["stopped"] = "This run was interrupted (the program was closed before it finished)."
    with _STATE_LOCK:
        if STATE.get("running") or STATE.get("run_id"):
            return
        STATE.update(data)


# ---------------------------------------------------------------- planning / readiness
def todays_plan() -> dict:
    limit = config.daily_limit()
    cap = warmup.cap_for_today(limit)
    _, sent_today = load_quota()
    return {
        "limit": limit,
        "cap": cap,
        "sent_today": sent_today,
        "remaining": max(0, cap - sent_today),
        "warmup": warmup.status(limit),
    }


def readiness() -> dict:
    """Quick, offline checklist for the dashboard (no network calls)."""
    items: list[dict] = []

    def add(label, status, detail=""):
        items.append({"label": label, "status": status, "detail": detail})

    problems = config.config_problems()
    if problems:
        add("Settings (.env)", "fail", problems[0] + (f" (+{len(problems) - 1} more)" if len(problems) > 1 else ""))
    else:
        add("Settings (.env)", "ok", "All required settings are present.")

    if not INVITATION_PATH.exists():
        add("Invitation", "fail", "Write and save your invitation first.")
        tested = False
    else:
        rep = preflight_report()
        if rep["blocks"]:
            add("Spam checklist", "fail", rep["blocks"][0])
        elif rep["warnings"]:
            add("Spam checklist", "warn", f"Passes, with {len(rep['warnings'])} warning(s) — see the invitation card.")
        else:
            add("Spam checklist", "ok", "Invitation passes every check.")
        tested = get_state().get("tested_hash") == invitation_hash(load_invitation())
        add("Test email", "ok" if tested else "warn",
            "You sent yourself this exact version." if tested else "Recommended: send yourself a test of this exact wording first.")

    dns = dns_check.cached()
    if not dns:
        add("Domain authentication", "warn", "Not checked yet — press “Check my domain” below (also checked automatically before sending).")
    else:
        bl = dns_check.blockers(dns)
        if bl:
            add("Domain authentication", "warn", bl[0] + " (not blocking — sending is still allowed)")
        elif any(dns[k]["status"] in ("missing", "warn") for k in ("spf", "dkim", "dmarc")):
            add("Domain authentication", "warn", "Some records need attention — see the Safety card.")
        else:
            add("Domain authentication", "ok", "SPF, DKIM and DMARC look good.")

    st = get_state()
    if "last_sync_ok" not in st:
        add("Unsubscribe list", "warn", "Will be synced from the reply service right before sending.")
    else:
        add("Unsubscribe list", "ok" if st["last_sync_ok"] else "warn", st.get("last_sync_msg", ""))

    pending = counts().get("pending", 0)
    add("Contacts waiting", "ok" if pending else "fail", f"{pending} pending." if pending else "Upload a contact list first.")
    return {"items": items, "ok": not any(i["status"] == "fail" for i in items)}


# ---------------------------------------------------------------- test send
def send_test(to_email: str) -> tuple[bool, str]:
    to_email = (to_email or "").strip().lower()
    if not EMAIL_RE.match(to_email):
        return False, "That doesn't look like a valid email address."
    problems = config.config_problems()
    if problems:
        return False, "Setup incomplete: " + problems[0]
    if not INVITATION_PATH.exists():
        return False, "Save your invitation first."
    inv = load_invitation()
    # No name on a test send: the greeting stays "Dear Sir/Madam," and the To line shows only the address.
    msg = build_message(to_email, "", inv)
    rep = analyze(msg)
    if rep["blocks"]:
        return False, "Not sent — fix this first: " + rep["blocks"][0]
    res = send_email(to_email, "", msg.subject, msg.html, msg.text, msg.unsubscribe_url)
    if not res.ok:
        return False, f"Brevo error: {res.info}"
    today, n = load_quota()
    save_quota(today, n + 1)
    web_note = ""
    if msg.view_url:
        web_note = webview.check(inv["template"])[1]
    set_state(tested_hash=invitation_hash(inv), tested_at=datetime.now().isoformat(timespec="seconds"), tested_to=to_email)
    return True, (
        f"Test sent to {to_email}. Check the inbox AND the spam folder. In Gmail open the message, click ⋮ → "
        "“Show original” and confirm SPF, DKIM and DMARC all say PASS. Click the Unsubscribe link in the footer "
        "once to see that it works (use a test address, not a real contact)."
        + (f" Warning: {web_note}" if web_note else "")
    )


# ---------------------------------------------------------------- the send run
def _stop(summary: dict, reason: str) -> None:
    summary["stopped"] = reason
    _log(f"STOPPED — {reason}")


def delay_bounds() -> tuple[float, float]:
    """(min, max) seconds between two sending attempts; SEND_DELAY_MIN / MAX, default 1 to 10."""
    lo = min(max(float(config.get("SEND_DELAY_MIN", "1")), 0.0), MAX_DELAY_SECONDS)
    hi = min(max(float(config.get("SEND_DELAY_MAX", "10")), lo), MAX_DELAY_SECONDS)
    return lo, hi


def _sleep(seconds: float) -> None:
    end = time.monotonic() + seconds
    while not _STOP.is_set():
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.25, left))  # short steps so Stop reacts quickly


def bounce_brake(sent: list[str]) -> str:
    """Every few emails, asks Brevo how this run is doing. Returns the reason to stop, or ''."""
    every = int(config.get("BOUNCE_BRAKE_EVERY", "20"))
    if every <= 0 or not sent or len(sent) % every or not bounces.sync(days=2)[0]:
        return ""
    bad = bounces.bounced_among(sent)
    if bad < 2 or bad / len(sent) <= 0.03:  # same 3% limit as the deliverability guard
        return ""
    return (f"Paused to protect your sender reputation: {bad} of the last {len(sent)} emails bounced. "
            "Open the Bounces page to see why, fix the list, then send again.")


def _verified_batch(candidates: list[dict], wanted: int, run_id: str, summary: dict) -> list[dict]:
    """Checks addresses until there are enough good ones for this run."""
    _log("Checking addresses before sending…")
    good: list[dict] = []
    start = 0
    while len(good) < wanted and start < len(candidates) and not _STOP.is_set():
        chunk = candidates[start:start + min(25, wanted - len(good))]
        start += len(chunk)
        for c, (status, reason) in zip(chunk, verifier.check_many([c["email"] for c in chunk])):
            if status == "ok":
                good.append(c)
                continue
            summary["skipped"] += 1
            with _STATE_LOCK:
                STATE["skipped"] += 1
            mark(c["email"], "failed", f"Not sent: {reason}"[:300])
            log_event(c["email"], c["name"], "skipped", reason, run_id)
            _log(f"HELD {c['email']}: {reason}")
        _touch_lock()
    return good


def run_batch() -> dict:
    summary = {"sent": 0, "failed": 0, "skipped": 0, "stopped": None}
    if not _acquire_lock():
        _stop(summary, "Another send is already running.")
        return summary
    try:
        _STOP.clear()
        _run(summary)
    finally:
        _release_lock()
        _persist_run(complete=True)
    return summary


def _run(summary: dict) -> None:
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    with _STATE_LOCK:
        STATE.update(sent=0, failed=0, skipped=0, retry=0, done=0, total=0, queue=[], current=None,
                     next_at=None, run_id=run_id, stopped=None)

    _phase(0)
    problems = config.config_problems()
    if problems:
        return _stop(summary, "Setup incomplete: " + problems[0])

    _phase(1)
    _log("Checking your domain's SPF / DKIM / DMARC…")
    dns = dns_check.cached_or_run(config.from_domain())
    bl = dns_check.blockers(dns)
    if bl:  # warning only: small senders are not required to have SPF/DMARC, so we carry on
        _log("Heads-up (not blocking): " + " ".join(bl))

    _phase(2)
    _log("Checking the unsubscribe list…")
    ok, msg = suppression.sync_remote()
    set_state(last_sync=datetime.now().isoformat(timespec="seconds"), last_sync_ok=ok, last_sync_msg=msg)
    if not ok:
        return _stop(summary, msg)
    _log(msg)
    _log(bounces.sync()[1])  # suppress anything that bounced since the last run

    _phase(3)
    safe, reason = is_safe_to_send()
    if not safe:
        return _stop(summary, f"Deliverability guard: {reason}")

    _phase(4)
    if not INVITATION_PATH.exists():
        return _stop(summary, "No invitation saved yet.")
    inv = load_invitation()
    rep = preflight_report(inv)
    if rep["blocks"]:
        return _stop(summary, "Invitation failed the spam checklist: " + " | ".join(rep["blocks"][:3]))
    if inv.get("template") and build_message("sample@example.com", "", inv).view_url:
        status, note = webview.check(inv["template"])
        if status == "missing":  # never send hundreds of emails with a dead link
            return _stop(summary, note)
        if note:
            _log("Heads-up: " + note)
    if get_state().get("tested_hash") != invitation_hash(inv):
        _log("Heads-up: you haven't sent yourself a test of this exact wording (not required).")

    plan = todays_plan()
    w = plan["warmup"]
    if plan["remaining"] <= 0:
        return _stop(summary, f"Today's cap of {plan['cap']} is used up. Sending resumes tomorrow automatically.")
    candidates = get_batch(100_000)
    if not candidates:
        return _stop(summary, "No pending contacts to send to.")
    batch = _verified_batch(candidates, plan["remaining"], run_id, summary)
    if _STOP.is_set():
        return _stop(summary, "Stopped by you.")
    if not batch:
        return _stop(summary, "No address passed the check. See the Bounces page.")

    _phase(5)
    with _STATE_LOCK:
        STATE["queue"] = [{"email": c["email"], "name": c["name"] or "", "state": "queued", "detail": "", "at": None} for c in batch]
        STATE["total"], STATE["cap"] = len(batch), plan["cap"]
    _log(
        f"Sending to {len(batch)} contacts — today's cap {plan['cap']}"
        + (f" (warm-up day {w['day']})" if w["enabled"] else "")
        + f", {plan['sent_today']} already sent today."
    )

    lo, hi = delay_bounds()
    subjects = subject_pool(inv)
    today, sent_today = load_quota()
    consecutive = 0
    accepted: list[str] = []  # this run's emails, watched by the bounce brake
    pause_due = False  # True after a sending attempt, until the pause before the next one is done

    for i, c in enumerate(batch):
        if _STOP.is_set():
            summary["stopped"] = "Stopped by you."
            _log("STOPPED — by you.")
            break
        if sent_today >= plan["cap"]:  # belt and braces: never exceed today's cap
            summary["stopped"] = f"Today's cap of {plan['cap']} reached."
            _log(f"STOPPED — today's cap of {plan['cap']} reached.")
            break
        email = c["email"]
        # Pause only when another attempt really follows, so nothing waits after the last email.
        if pause_due and is_pending(email) and not suppression.is_suppressed(email):
            delay = random.uniform(lo, hi)
            with _STATE_LOCK:
                STATE["next_at"] = time.time() + delay
            _sleep(delay)
            with _STATE_LOCK:
                STATE["next_at"] = None
            pause_due = False
            _touch_lock()
            if _STOP.is_set():
                summary["stopped"] = "Stopped by you."
                _log("STOPPED — by you.")
                break
        if not suppression.is_suppressed(email) and not is_pending(email):
            summary["skipped"] += 1
            _q(i, "skipped", "Removed or changed after this run started")
            _log(f"SKIPPED {email}: removed or changed after this run started")
            continue
        if suppression.is_suppressed(email):
            summary["skipped"] += 1
            _q(i, "skipped", "On the unsubscribe / bounce list")
            log_event(email, c["name"], "skipped", "On the unsubscribe / bounce list", run_id)
            _log(f"SKIPPED {email}: on the suppression list")
            continue
        deck = None
        subject = subjects[0]
        if len(subjects) > 1:  # the deck is saved, so a cycle carries on into the next run
            subject, deck = next_subject(subjects, get_state().get("subject_deck") or {})
        try:
            msg = build_message(email, c["name"], {**inv, "subject": subject})
        except Exception as e:  # never send a half-built email
            return _stop(summary, f"Couldn't build the email: {e}")
        report = analyze(msg)
        if report["blocks"]:
            mark(email, "failed", "; ".join(report["blocks"])[:300])
            summary["failed"] += 1
            _q(i, "failed", report["blocks"][0])
            log_event(email, c["name"], "failed", report["blocks"][0], run_id, msg.subject, msg.text)
            _log(f"SKIPPED {email}: {report['blocks'][0]}")
            continue

        _q(i, "sending")
        res = send_email(email, c["name"], msg.subject, msg.html, msg.text, msg.unsubscribe_url)
        pause_due = True
        if res.ok:
            mark(email, "sent")
            accepted.append(email)
            if deck:
                set_state(subject_deck=deck)
            sent_today += 1
            save_quota(today, sent_today)
            warmup.record_send_day()
            summary["sent"] += 1
            consecutive = 0
            _q(i, "sent", "Accepted by Brevo")
            log_event(email, c["name"], "sent", "Accepted by Brevo" + (f" · {res.info}" if res.info else ""), run_id,
                      msg.subject, msg.text)
            _log(f"SENT {email}  ({sent_today}/{plan['cap']} today)")
        else:
            consecutive += 1
            summary["failed"] += 1
            if res.fatal:
                _q(i, "failed", res.info)
                log_event(email, c["name"], "failed", res.info, run_id, msg.subject, msg.text)
                return _stop(summary, res.info)
            if res.retryable:
                n = bump_attempt(email, res.info)
                _q(i, "retry", f"{res.info} (attempt {n})")
                log_event(email, c["name"], "retry", f"{res.info} (attempt {n})", run_id, msg.subject, msg.text)
                _log(f"RETRY LATER {email}: {res.info} (attempt {n})")
                if "rate limited" in res.info:
                    _sleep(30)
            else:
                mark(email, "failed", res.info[:300])
                _q(i, "failed", res.info)
                log_event(email, c["name"], "failed", res.info, run_id, msg.subject, msg.text)
                _log(f"FAILED {email}: {res.info}")
            if consecutive >= 8:
                return _stop(summary, "8 failures in a row — something is wrong (check Brevo). Nothing more was sent.")
        _touch_lock()
        _persist_run()
        brake = bounce_brake(accepted) if res.ok and i < len(batch) - 1 else ""
        if brake:
            summary["stopped"] = brake
            _log(f"STOPPED — {brake}")
            break

    with _STATE_LOCK:
        STATE["next_at"], STATE["current"] = None, None
    _log(f"Done: {summary['sent']} sent, {summary['failed']} failed, {summary['skipped']} skipped.")


# ---------------------------------------------------------------- background control (dashboard)
def start_background() -> tuple[bool, str]:
    with _STATE_LOCK:
        if STATE["running"]:
            return False, "A send is already running."
        STATE.clear()
        STATE.update(_fresh_state())
        STATE.update(running=True, started=datetime.now().isoformat(timespec="seconds"))

    def work():
        try:
            summary = run_batch()
            STATE["stopped"] = summary.get("stopped")
        except Exception as e:  # noqa: BLE001
            _log(f"ERROR: {e}")
            STATE["stopped"] = f"Unexpected error: {e}"
        finally:
            with _STATE_LOCK:
                STATE["running"] = False
                STATE["next_at"], STATE["current"] = None, None
                STATE["finished"] = datetime.now().isoformat(timespec="seconds")
            _persist_run(complete=True)

    threading.Thread(target=work, daemon=True).start()
    return True, "Started."


def request_stop() -> None:
    _STOP.set()


def snapshot() -> dict:
    _restore_last_run()
    with _STATE_LOCK:
        snap = {k: v for k, v in STATE.items() if k != "queue"}
        snap["queue"] = [dict(x) for x in STATE["queue"]]
        snap["lines"] = list(STATE["lines"])
    lo, hi = delay_bounds()
    remaining = sum(1 for x in snap["queue"] if x["state"] in ("queued", "sending"))
    snap["eta_seconds"] = int(remaining * ((lo + hi) / 2 + 1.0)) if snap["running"] else 0
    snap["remaining"] = remaining
    snap["phases"] = PHASES
    snap["now"] = time.time()
    snap["plan"] = todays_plan()
    return snap
