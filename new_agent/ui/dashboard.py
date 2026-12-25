"""IEPC Mailer dashboard (FastAPI).

Run locally:  python -m uvicorn ui.dashboard:app --port 8000     then open http://localhost:8000

The page itself is a single static file (ui/static/index.html) that talks to the JSON API below,
so everything on screen — send progress, sent / not-sent emails, replies — updates live without
reloading. Replies are fetched from the always-on service on Render.

Sending limit: 250 emails/day (Brevo's free plan allows 300). The limit is enforced in
sender/engine.py and shared/config.py, so the dashboard, daily_runner.py and the CLI all obey it.
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import shutil
import time
from datetime import date
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

import uvicorn  # noqa: E402
from fastapi import FastAPI, Form, Request, UploadFile  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from agent.invitation import DEFAULT_INVITATION, INVITATION_PATH, build_message, invitation_hash, preflight_report  # noqa: E402
from agent.invitation import save_invitation as save_inv  # noqa: E402
from agent.templates import list_templates  # noqa: E402
from monitor import dns_check  # noqa: E402
from pipeline import bounces, contacts_edit, email_status, insights, mailbox_replies, outlook_replies, persist, reply_sender, replies_store, suppression, verifier  # noqa: E402
from pipeline.clean_contacts import clean_and_store, get_removed_log, removed_report, upload_summary  # noqa: E402
from pipeline.clean_contacts import init_db as init_contacts_db  # noqa: E402
from pipeline.tracker import activity_counts, counts, get_activity, get_contacts, requeue_failed  # noqa: E402
from sender import engine  # noqa: E402
from sender.brevo_client import get_stats  # noqa: E402
from shared import config  # noqa: E402

app = FastAPI(title="IEPC Mailer")
init_contacts_db()
try:  # back up / restore the small state files (quota, warm-up, invitation...) from contacts.db
    persist.sync_files_with_db()
except Exception:  # noqa: BLE001 - never stop the dashboard from starting
    pass

ROOT = Path(__file__).parent.parent
STATIC = Path(__file__).parent / "static"
RAW_XLSX = ROOT / "data" / "contacts_raw.xlsx"

REPLIES_BASE_URL = config.service_url()
REPLIES_API_URL = f"{REPLIES_BASE_URL}/replies"
REPLIES_TIMEOUT = 20

def _stored_replies() -> list:
    try:
        return replies_store.get_all()
    except Exception:  # noqa: BLE001
        return []


# Start with everything saved in contacts.db, so replies are on screen immediately after a restart.
_cache = {"replies": _stored_replies(), "connected": False}


def fetch_replies():
    """Copies any new replies from the Render service into contacts.db, then returns EVERY stored reply.
    If Render is asleep or unreachable the saved replies are still shown (connected=False)."""
    try:
        resp = requests.get(REPLIES_API_URL, timeout=REPLIES_TIMEOUT, headers={"X-API-Key": os.getenv("ADMIN_API_KEY", "")})
        resp.raise_for_status()
        replies = resp.json().get("replies", [])
        try:
            replies_store.save_many(replies)
        except Exception:  # noqa: BLE001 - if saving fails, still show what Render sent
            replies.sort(key=lambda r: r.get("received_at", ""), reverse=True)
            _cache["replies"], _cache["connected"] = replies, True
            return _cache["replies"], True
        connected = True
    except Exception:
        connected = False
    stored = _stored_replies()
    if stored or connected:
        _cache["replies"] = stored
    _cache["connected"] = connected
    return _cache["replies"], _cache["connected"]


def _today() -> str:
    return date.today().isoformat()


def _inv() -> dict:
    if INVITATION_PATH.exists():
        try:
            return json.loads(INVITATION_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return dict(DEFAULT_INVITATION)


# ------------------------------------------------------------------ page
@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ bounces
_BOUNCE_SYNC = {"at": 0.0, "ok": True, "message": "", "rate": None}


class ReleaseIn(BaseModel):
    email: str


@app.get("/api/bounces")
def api_bounces(refresh: bool = False, force: bool = False):
    """The complete bounce list. Brevo is asked at most once a minute unless the person clicks Refresh."""
    if (refresh or force) and (force or time.time() - _BOUNCE_SYNC["at"] > 60):
        ok, message = bounces.sync()
        rate = None
        try:
            s = get_stats(days=3)
            if s.get("requests"):
                rate = round(100 * (s.get("hardBounces", 0) + s.get("invalid", 0)) / s["requests"], 1)
        except Exception:  # the page still works without the live figure
            pass
        _BOUNCE_SYNC.update(at=time.time(), ok=ok, message=message, rate=rate)
    rows = bounces.all_rows()
    return {"ok": _BOUNCE_SYNC["ok"], "message": _BOUNCE_SYNC["message"], "rate": _BOUNCE_SYNC["rate"],
            "rows": rows, "why": insights.summary(rows)}


@app.get("/api/bounces/export")
def api_bounces_export():
    keys = ["email", "name", "type", "reason", "subject", "at", "source", "advice"]
    return _csv("bounces.csv", ["Email", "Name", "Type", "Reason", "Email subject", "Date (UTC)", "Source", "What to do"],
                [[r[k] for k in keys] for r in bounces.all_rows()])


@app.post("/api/bounces/import")
def api_bounces_import(file: UploadFile):
    """Results file from openbounce (a free checker you run yourself); undeliverable addresses are held back."""
    try:
        counts = verifier.import_results(file.file.read(verifier.MAX_IMPORT_BYTES + 1))
    except ValueError as e:
        return JSONResponse({"ok": False, "message": str(e)}, status_code=400)
    return {"ok": True, **counts}


@app.post("/api/bounces/release")
def api_bounces_release(data: ReleaseIn):
    return {"ok": True, "requeued": verifier.release(data.email)}


@app.get("/api/removed/export")
def api_removed_export(kind: str = "", since: str = "", until: str = ""):
    """What the upload check removed or corrected, so it can be fixed and uploaded again."""
    if kind in ("duplicates", "wrong"):
        rows, _ = removed_report(kind, "", since, until, 100_000, 0)
        return _csv(f"{kind}_contacts.csv", ["Email", "Name", "Reason", "Date (UTC)"],
                    [[r["email"], r["name"], r["reason"], r["removed_at"]] for r in rows])
    return _csv("removed_contacts.csv", ["Email", "Reason", "Date"],
                [[r["email"], r["reason"], r["removed_at"]] for r in get_removed_log(100_000)])


def _csv(name: str, header: list[str], rows: list[list]) -> Response:
    def safe(v):  # stop spreadsheet programs treating a value as a formula
        v = str(v or "")
        return "'" + v if v[:1] in ("=", "+", "-", "@") else v

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows([safe(v) for v in r] for r in rows)
    return Response("\ufeff" + out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={name}"})


# ------------------------------------------------------------------ overview
@app.get("/api/overview")
def api_overview():
    c = counts()
    plan = engine.todays_plan()
    ready = engine.readiness()
    st = engine.get_state()
    inv_saved = INVITATION_PATH.exists()
    tested = inv_saved and st.get("tested_hash") == invitation_hash(_inv())
    total = sum(c.values())
    steps = [
        {"key": "upload", "label": "Upload contacts", "done": total > 0, "detail": f"{total} loaded" if total else "No list yet"},
        {"key": "invite", "label": "Write invitation", "done": inv_saved, "detail": "Saved" if inv_saved else "Not written yet"},
        {"key": "test", "label": "Send a test", "done": bool(tested), "detail": "Tested" if tested else "Optional (recommended)"},
        {"key": "send", "label": "Send", "done": c.get("sent", 0) > 0, "detail": f"{c.get('sent', 0)} sent" if c.get("sent") else "Ready when you are"},
    ]
    sup = suppression.counts()
    return {
        "counts": c,
        "total": total,
        "plan": plan,
        "ready": ready,
        "steps": steps,
        "today": activity_counts(_today()),
        "alltime": activity_counts(),
        "running": engine.STATE["running"],
        "sender": {"email": config.from_email(), "name": config.get("FROM_NAME"), "org": config.org_name()},
        "suppression": {
            "unsubscribed": sup.get("unsubscribed", 0) + sup.get("manual", 0),
            "bounced": sup.get("hard_bounce", 0) + sup.get("blocked", 0) + sup.get("invalid_email", 0) + sup.get("invalid", 0),
            "complained": sup.get("spam", 0) + sup.get("complaint", 0),
        },
        "sync": {"msg": st.get("last_sync_msg", ""), "ok": st.get("last_sync_ok"), "at": st.get("last_sync", "")},
        "tested_to": st.get("tested_to", ""),
        "tested_at": st.get("tested_at", ""),
        "warmup": plan["warmup"],
    }


# ------------------------------------------------------------------ contacts
@app.get("/api/contacts")
def api_contacts(status: str = "all", q: str = "", limit: int = 25, offset: int = 0,
                 since: str = "", until: str = ""):
    rows, total = get_contacts(status, q, limit, offset, since, until)
    return {"rows": rows, "total": total, "counts": counts()}


@app.get("/api/contacts/export")
def api_contacts_export(status: str = "all", q: str = "", since: str = "", until: str = ""):
    rows, _ = get_contacts(status, q, 100_000, 0, since, until)
    return _csv("uploaded_contacts.csv", ["Email", "Name", "Status", "Uploaded (UTC)"],
                [[r["email"], r["name"], r["status"], r["added_at"]] for r in rows])


@app.get("/api/upload_summary")
def api_upload_summary(since: str = "", until: str = ""):
    return upload_summary(since, until)


@app.get("/api/upload_report")
def api_upload_report(kind: str = "duplicates", q: str = "", since: str = "", until: str = "",
                      limit: int = 25, offset: int = 0):
    rows, total = removed_report("wrong" if kind == "wrong" else "duplicates", q, since, until, limit, offset)
    return {"rows": rows, "total": total}


class ContactEdit(BaseModel):
    email: str           # the address as it is now
    new_email: str
    name: str = ""


class ContactRemove(BaseModel):
    emails: list[str]


@app.post("/api/contacts/update")
def api_contact_update(data: ContactEdit):
    ok, msg = contacts_edit.update_contact(data.email, data.new_email, data.name)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


@app.post("/api/contacts/remove")
def api_contact_remove(data: ContactRemove):
    removed, kept = contacts_edit.remove_contacts(data.emails)
    msg = f"{removed} contact(s) removed" + (f"; {kept} kept (already emailed or gone)" if kept else "")
    return {"ok": True, "removed": removed, "kept": kept, "message": msg}


@app.get("/api/removed")
def api_removed(limit: int = 100):
    return {"rows": get_removed_log(limit)}


@app.post("/api/upload")
def api_upload(file: UploadFile, consent: str = Form("")):  # "consent" is accepted but no longer required
    RAW_XLSX.parent.mkdir(exist_ok=True)
    with open(RAW_XLSX, "wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        result = clean_and_store(str(RAW_XLSX))
    except ValueError as e:
        return JSONResponse({"ok": False, "message": str(e)}, status_code=400)
    return {"ok": True, "result": result}


@app.post("/api/requeue")
def api_requeue():
    return {"ok": True, "requeued": requeue_failed()}


# ------------------------------------------------------------------ invitation
class InvitationIn(BaseModel):
    subject: str = ""
    body: str = ""
    template: str = ""  # id of a ready-made template; empty = your own message


def _analyse(subject: str, body: str, template: str = "") -> dict:
    inv = {"subject": subject, "body": body, "template": template}
    if template and template not in {t["id"] for t in list_templates()}:
        inv["template"] = ""  # saved template was removed: show the written message instead
    rep = preflight_report(inv)
    msg = build_message("sample@example.com", "Alex Sample", inv, preview=True)
    return {
        "blocks": rep.get("blocks", []),
        "warnings": rep.get("warnings", []),
        "risk": rep.get("risk", "low"),
        "word_count": rep.get("word_count", 0),
        "subject_preview": msg.subject,
        "html_preview": msg.html,
        "text_preview": msg.text,
    }


@app.get("/api/invitation")
def api_invitation():
    inv = _inv()
    st = engine.get_state()
    saved = INVITATION_PATH.exists()
    out = {"saved": saved, "subject": inv["subject"], "body": inv["body"],
           "tested": bool(saved and st.get("tested_hash") == invitation_hash(inv)),
           "tested_to": st.get("tested_to", ""), "tested_at": st.get("tested_at", "")}
    out["template"] = inv.get("template", "")
    out.update(_analyse(inv["subject"], inv["body"], out["template"]))
    return out


@app.post("/api/invitation/preview")
def api_invitation_preview(data: InvitationIn):
    return _analyse(data.subject, data.body, data.template)


@app.get("/api/templates")
def api_templates():
    return {"templates": list_templates()}


@app.post("/api/invitation")
def api_invitation_save(data: InvitationIn):
    if data.template and data.template not in {t["id"] for t in list_templates()}:
        return JSONResponse({"ok": False, "message": "That email template no longer exists."}, status_code=400)
    if not data.subject.strip() or not (data.body.strip() or data.template):
        return JSONResponse({"ok": False, "message": "Both the subject and the message are required."}, status_code=400)
    save_inv(data.subject, data.body, data.template)
    return {"ok": True, "message": "Saved. Send yourself a fresh test before sending (the wording changed).", **_analyse(data.subject, data.body, data.template)}


class TestIn(BaseModel):
    to_email: str


@app.post("/api/test_send")
def api_test_send(data: TestIn):
    ok, msg = engine.send_test(data.to_email)
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 400)


# ------------------------------------------------------------------ sending (live)
@app.post("/api/send")
def api_send():
    ready = engine.readiness()
    if not ready["ok"]:
        bad = next(i for i in ready["items"] if i["status"] == "fail")
        return JSONResponse({"ok": False, "message": f"Not ready — {bad['label']}: {bad['detail']}"}, status_code=400)
    ok, msg = engine.start_background()
    return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)


@app.post("/api/stop")
def api_stop():
    engine.request_stop()
    return {"ok": True}


@app.get("/api/send_status")
def api_send_status():
    return JSONResponse(engine.snapshot())


# ------------------------------------------------------------------ activity: sent vs not sent
@app.get("/api/activity")
def api_activity(kind: str = "all", q: str = "", scope: str = "all", limit: int = 50, offset: int = 0):
    day = _today() if scope == "today" else None
    rows, total = get_activity(kind, q, day, limit, offset)
    return {"rows": rows, "total": total, "counts": activity_counts(day)}


def _safe_cell(v):  # stop spreadsheet programs treating a value as a formula
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v


def _csv_download(header: list, rows: list, filename: str) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows([_safe_cell(v) for v in row] for row in rows)
    # The leading BOM makes Excel read non-English names correctly.
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/activity.csv")
def api_activity_csv(kind: str = "all", scope: str = "all"):
    day = _today() if scope == "today" else None
    log, total = get_activity(kind, "", day, 500, 0)
    while len(log) < total:  # every row, not only the first 500
        more, _ = get_activity(kind, "", day, 500, len(log))
        if not more:
            break
        log += more
    rows = [[r["ts"], r["email"], r["name"], r["status"], r["detail"]] for r in log]

    # "All" and "Not sent" also list the addresses that never reach the send log: unsubscribed,
    # bounced, complaints, filtered at upload and still waiting. These are current totals, so they
    # are included for "Today" as well.
    if kind in ("all", "notsent"):
        listed = {r["email"] for r in log if r["status"] != "sent"}
        for g in email_status.report()["groups"]:
            always = g["key"] in ("unsubscribed", "bounced", "complained")
            rows += [[r["at"], r["email"], r["name"], g["label"], r["reason"]]
                     for r in g["rows"] if always or r["email"] not in listed]

    name = kind if kind.isalpha() else "all"
    return _csv_download(["time", "email", "name", "status", "detail"], rows, f"emails-{name}-{_today()}.csv")


# ------------------------------------------------------------------ email status: exact addresses
@app.get("/api/email_status")
def api_email_status():
    return email_status.report()


@app.get("/api/email_report.xlsx")
def api_email_report_xlsx():
    return Response(email_status.excel_report(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="email-report-{_today()}.xlsx"'})


@app.get("/api/email_status.csv")
def api_email_status_csv(group: str = "all"):
    rows = [[g["label"], *(r[k] for k in ("email", "name", "reason", "at"))]
            for g in email_status.report()["groups"] if group in ("all", g["key"]) for r in g["rows"]]
    name = group if group.isalpha() else "all"
    return _csv_download(["category", "email", "name", "reason", "time"], rows, f"email-status-{name}-{_today()}.csv")


# ------------------------------------------------------------------ replies, delivery stats, safety
@app.get("/api/replies")
def api_replies():
    """Order: your mailbox first (Outlook if set up, otherwise IMAP). The Render service is only a
    backup, asked when there is no mailbox or the mailbox check failed."""
    box = outlook_replies.sync()
    if box is None:
        box = mailbox_replies.sync()      # None unless an IMAP mailbox is set up in .env
    message, backup = "", False
    if box and box["ok"]:
        replies, connected = _stored_replies(), True
    else:
        if config.get("USE_REPLY_SERVICE", "true").lower() in ("0", "false", "no"):
            replies, connected = _stored_replies(), False
        else:
            replies, connected = fetch_replies()
            backup = bool(box) and connected
        if box:
            message = box["message"] or "Checking the mailbox…"
            if backup:
                message += " Showing the reply service as a backup for now."
    return JSONResponse({"replies": replies, "connected": connected, "sent": reply_sender.all_sent(),
                         "mailbox": box, "message": message, "backup": backup,
                         "outlook": outlook_replies.status()})


# ------------------------------------------------------------------ Outlook sign-in
def _page(title: str, text: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
                        f"<body style='font:16px system-ui;max-width:34rem;margin:4rem auto;padding:0 1rem'>"
                        f"<h2>{html.escape(title)}</h2><p>{html.escape(text)}</p><p><a href='/'>Back to the tool</a></p>")


@app.get("/outlook/connect")
def outlook_connect(request: Request):
    if not outlook_replies.configured():
        return _page("Outlook is not set up", "Add OUTLOOK_CLIENT_ID to .env and restart the tool.")
    # Microsoft allows plain http only for "localhost", on any port.
    return RedirectResponse(outlook_replies.start_sign_in(f"http://localhost:{request.url.port or 80}/outlook/callback"))


@app.get("/outlook/callback")
def outlook_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    if error:
        first = (error_description or error).splitlines()[0]
        return _page("Outlook was not connected", first[:300])
    try:
        account = outlook_replies.finish_sign_in(state, code)
    except outlook_replies.SignInNeeded as e:
        return _page("Outlook was not connected", str(e))
    except requests.RequestException:
        return _page("Outlook was not connected", "Couldn't reach Microsoft. Check the internet connection and try again.")
    return _page("Outlook connected", f"Replies sent to {account} will now appear on the Replies page.")


class ReplyIn(BaseModel):
    reply_id: int
    body: str


class ReplyRead(BaseModel):
    id: int


@app.post("/api/replies/send")
def api_replies_send(data: ReplyIn):
    ok, message = reply_sender.send_reply(data.reply_id, data.body)
    return JSONResponse({"ok": ok, "message": message}, status_code=200 if ok else 400)


@app.post("/api/replies/read")
def api_replies_read(data: ReplyRead):
    replies_store.mark_read(data.id)
    _cache["replies"] = _stored_replies()
    return {"ok": True}


@app.get("/api/live")
def api_live():
    try:
        return JSONResponse({"live": get_stats(days=30)})
    except Exception:
        return JSONResponse({"error": "unavailable"})


@app.get("/api/safety")
def api_safety():
    return {"dns": dns_check.cached(24 * 30), "domain": config.from_domain()}


@app.post("/api/dns_check")
def api_dns_check():
    return JSONResponse(dns_check.cached_or_run(config.from_domain(), force=True))


@app.post("/api/sync")
def api_sync():
    ok, msg = suppression.sync_remote()
    engine.set_state(last_sync=time.strftime("%Y-%m-%dT%H:%M:%S"), last_sync_ok=ok, last_sync_msg=msg)
    return JSONResponse({"ok": ok, "message": msg})


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
