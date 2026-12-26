cd .\new_agent
python -m uvicorn ui.dashboard:app --host 127.0.0.1 --port 8000


## Step 4B: Start from PowerShell instead (optional)
Use this if you prefer typing commands, or if `2_START_TOOL.bat` doesn't work for you.

1. Open the tool's folder in File Explorer (the one that contains `ui`, `data` and `.env`).
   Click the address bar at the top, type `powershell` and press **Enter**. PowerShell opens in that folder.


   cd .\new_agent

2. **Activate the environment first.** Run:
   ```powershell
   ..\venv\Scripts\Activate.ps1
   ```
   You should now see **`(venv)`** at the start of the line. If you don't, the next step won't work.
3. **Then start the dashboard:**
   ```powershell
   python -m uvicorn ui.dashboard:app --host 127.0.0.1 --port 8000
   ```
4. Open **http://127.0.0.1:8000** in your browser. Keep the PowerShell window open while you work.
   To stop the tool, press **Ctrl+C** in that window.

Next time, repeat only steps 1 to 4. Never skip step 2.

**If PowerShell says "running scripts is disabled"**, run this once, then repeat step 2:
```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

**If it says `venv\Scripts\Activate.ps1 is not recognized`**, you are in the wrong folder. The `venv` folder must be inside the folder you opened PowerShell in. Run `dir` to check that you can see `venv`, `ui` and `data` in the list.

# IEPC Email Invitation Tool (v2: spam-safe edition)

Sends up to **250 invitation emails a day** (Brevo's free plan allows 300) through Brevo **without wrecking your sender reputation**:
warm-up ramp, working one-click unsubscribe, automatic bounce/complaint suppression, spam checklist,
domain-authentication check, and hard stops whenever something looks unhealthy.

> **Honest limit:** no tool can *guarantee* inbox placement. Gmail/Outlook decide that. This tool removes every
> avoidable cause of spam-foldering. The two things only you control are **(1)** that your domain's DNS is
> authenticated (step 6) and **(2)** that you only email people who expect to hear from you.

## What it does for you

| Guardrail | How it works |
|---|---|
| **Daily limit: 250** | Hard-capped at 250/day (`DAILY_LIMIT`, ceiling `DAILY_LIMIT_CEILING`). Test emails count too. Even if `.env` says 300 it stops at 250. The rest of a long list continues the next day. |
| **Warm-up ("heating up")** | Daily cap ramps 20 → 30 → 40 → 50 → 75 → 100 → 125 → 150 → 200 → 250, one step per day you send. Pause >7 days and it steps back. |
| **Real unsubscribe** | Every email gets a signed one-click link, the `List-Unsubscribe` headers (Gmail/Yahoo's native Unsubscribe button), and a footer with your postal address. Unsubscribed people are blocked forever. |
| **Bounce + complaint handling** | Brevo reports bounces/spam complaints to your Render service; they join the suppression list automatically. 3 soft bounces = suppressed. |
| **Fail-closed** | If the unsubscribe list can't be checked, **nothing is sent**. |
| **Spam checklist** | ~50 blocked scam phrases, ~40 warn phrases, ALL CAPS, `!!!`, link shorteners, hidden text, fake `Re:`, phishing-style links, too many links/images, unfilled `{placeholders}`. Blocks stop the send. |
| **Test first** | Recommended (not required): send yourself a test of the exact wording before a real send. |
| **Domain check** | Looks up SPF / DKIM / DMARC and shows warnings. Missing records no longer block sending. |
| **Health monitor** | Pauses if bounces >3%, blocks >2%, or complaints >0.1% (Gmail's own line). Also aborts mid-run after 8 failures in a row. |
| **List hygiene** | On upload: removes duplicates, bad syntax, system addresses (`noreply@`, `postmaster@`…), disposable domains, typo domains (`gmial.com`), domains with no mail server, and anyone suppressed before. |
| **Human pacing** | Random 3–8 s pause between emails, plain-text twin of every email, no tracking pixels, one email at a time. |

## The dashboard (v3)
One page, seven tabs, everything updates live — no refreshing:

| Tab | What you get |
|---|---|
| **Dashboard** | “What to do next” banner, today's quota, a 4-step workflow, and the *Ready to send?* checklist. |
| **Contacts** | Drag-and-drop upload, cleaning summary, searchable/filterable list, and why anything was removed. |
| **Invitation** | Editor with **live email preview + spam check as you type**, placeholder buttons, test-send. |
| **Send live** | Progress ring, sent / not-sent counters, “next email in 4.2 s” countdown, ETA, safety-gate steps, and every recipient moving *waiting → sending → sent / not sent* with the reason for each failure. Stop button. |
| **Sent & not sent** | Permanent log of every attempt. Filter Sent / Not sent (failed, retry later, skipped), Today / All time, search, **export CSV**, one-click *Retry failed*. |
| **Replies** | Live feed with unread markers and search. |
| **Safety** | SPF/DKIM/DMARC status, warm-up chart, unsubscribe list, Brevo delivery stats. |

**Try it without sending anything:** `python -m tools.demo` (or double-click `run_demo.bat`) → http://127.0.0.1:8001 with fake contacts and fake sends.

## Setup (in this order)

### 1. Put the new files in your project
Unzip **over** your existing `new_agent` folder (keeps your `.env`, `.git` and `data/contacts.db`; the old database upgrades itself automatically).

### 2. Install (PowerShell, in the project folder)
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m tools.make_secrets
```
`make_secrets` prints three random values. Keep that window handy.

### 3. Edit `.env` (compare with `.env.example`)
Add: `ORG_NAME`, `ORG_ADDRESS` (a real postal address), `UNSUBSCRIBE_SECRET`, `ADMIN_API_KEY`, `WEBHOOK_SECRET`, `PUBLIC_BASE_URL`.
The dashboard's **“Ready to send?”** list tells you exactly what's still missing.

### 4. Update the Render service (it hosts the unsubscribe page, so this is mandatory)
1. `git add . && git commit -m "v2" && git push` (Render redeploys). Start command stays: `uvicorn webhook.main:app --host 0.0.0.0 --port $PORT`
2. In Render → your service → **Environment**, add the **same** values: `UNSUBSCRIBE_SECRET`, `ADMIN_API_KEY`, `WEBHOOK_SECRET`, `ORG_NAME`, and (optional) `BREVO_API_KEY`.
3. **Keep it awake:** Render's free tier sleeps after ~15 min and takes ~1 minute to wake, which can make Gmail's one-click unsubscribe fail. Add a free [UptimeRobot](https://uptimerobot.com) monitor pinging `https://<your-service>/health` every 5 minutes (or use a paid instance).
4. Free-tier disk is wiped on redeploy. That's OK: the local app copies every unsubscribe into `contacts.db` before each send. Still, avoid redeploying while a campaign is running.

### 5. Connect Brevo's webhooks (once)
```powershell
python -m webhook.update_webhook https://reply-inbox-agent.onrender.com
python -m webhook.setup_event_webhook https://reply-inbox-agent.onrender.com
```
The first re-points reply capture (it now needs the secret key). The second sends bounces/complaints to your service.

### 6. Authenticate your domain (the biggest spam factor)
In Brevo: **Senders, Domains & Dedicated IPs → Domains → add/authenticate `iepcin.com`**, and add the DNS records it shows (SPF, DKIM, and the Brevo code). Then add DMARC at your DNS host:
`TXT  _dmarc.iepcin.com  →  v=DMARC1; p=none; rua=mailto:you@iepcin.com`
Check with the dashboard's **Check my domain** button, or `python -m monitor.dns_check`.

### 7. Run
```powershell
.\run_dashboard.bat        # or: python -m uvicorn ui.dashboard:app --port 8000
```
Open http://localhost:8000, then: **Upload list → Write invitation (read the checklist) → Send test to yourself → Send now.**
In the test email in Gmail: ⋮ → *Show original* → SPF, DKIM, DMARC should all say **PASS**. Also try [mail-tester.com](https://www.mail-tester.com) (aim for 9+/10).

## Daily use
Click **Send now** each day (or schedule `send_daily.bat`). Keep it running every day during warm-up. Skipping days slows the ramp.
Failed contacts from the old version? `python -m pipeline.tracker requeue` puts them back in the queue.

## Rules that protect you
* Only email people who know you. Complaints are what get a domain blacklisted.
* Keep the invitation short, plain text, 1–2 links, no images, no ALL CAPS, no "free/act now" wording.
* If the dashboard stops sending ("STOPPED — …"), read the reason; it is protecting your domain. Don't work around it.
* Replies and "stop emailing me" requests are normal. Reply politely; add anyone who asks to be removed (they're auto-suppressed via the link, or run `python -c "from pipeline.suppression import suppress; suppress('x@y.com','manual')"`).

## Where your data is stored (nothing is lost when you restart)
Everything is kept in one SQLite file, `data/contacts.db`, so closing the program and opening it again
(even days later) shows the same data. **Back up that one file** and you've backed up everything.

| What | Table | Notes |
|---|---|---|
| Contacts, filtered-out addresses, unsubscribe / bounce list | `contacts`, `removed_contacts`, `suppressions` | as before |
| Every send attempt, **plus a copy of the subject and text that was sent** | `send_log` | as before + `subject`, `body_text` |
| **Replies** | `replies` | every reply is copied here from the Render service. They stay on screen after a restart, and when Render is asleep, redeployed or wiped. Syncing twice never duplicates a reply. |
| **Last send run** (queue, log lines, counters of the *Send live* tab) | `send_runs` | shown again after a restart. A run cut short by closing the program is labelled "interrupted". |
| Soft-bounce history | `soft_bounce_events` | so 3 soft bounces still suppress an address even if Render's history was wiped |
| Today's quota, warm-up step, test-email status, domain check, saved invitation | `kv` | still stored in `data/*.json` exactly as before; each write is also copied into the database. On start, a missing file is restored from the database. |

Render side: the reply service writes to `webhook/replies.db` / `unsubscribes.db` (or `$DATA_DIR`). On Render's free tier
that disk is wiped on redeploy, which is why the local copy above exists. For a permanent copy on Render too, attach a
persistent disk and set `DATA_DIR` to its mount path.

## Tests
`pip install pytest httpx` then `python -m pytest -q tests`

## Bounce protection
Before each send the tool reads Brevo's bounces, then checks each address (format, typo and throwaway domains, mail server). All free.
While sending, bounces are checked every 20 emails and the run pauses if more than 3% (at least 2) bounced.
The **Bounces** page explains the causes and lists and exports bounced and held addresses.

### Optional: checking mailboxes for free with openbounce
[openbounce](https://github.com/levychain/openbounce) is a free, open-source checker. It needs port 25, which Render
blocks, so run it on your own computer, then bring the results into this tool (nothing on Render changes):
1. Install it on a computer (see its README), and run `openbounce doctor` to see whether your network allows port 25.
2. Check your spreadsheet with it. It writes a results file with an email column and a status column
   (`deliverable`, `undeliverable`, `risky`, `unknown`).
3. In this tool open **Bounces → Import openbounce results**. Undeliverable addresses are held back from sending;
   the others are not touched. **Allow** on a row reverses a mistake.

## Replies from Outlook / Microsoft 365
Microsoft does not accept passwords for reading this mail, so you register the tool once (free) and sign in.

1. Go to https://entra.microsoft.com and sign in with a work account. **App registrations → New registration**.
2. Name: `IEPC Mailer`. Account types: **this organizational directory only**.
   Redirect URI: platform **Public client/native (mobile & desktop)**, value `http://localhost/outlook/callback`.
3. On the app's **Overview** page copy the **Application (client) ID** and **Directory (tenant) ID**.
4. **API permissions → Add → Microsoft Graph → Delegated**: add `Mail.Read` and `offline_access`
   (`User.Read` is already there). Then press **Grant admin consent** (needs a Microsoft 365 admin).
5. In `.env`, then restart the tool:

       REPLY_TO_EMAIL=name@yourcompany.com
       OUTLOOK_CLIENT_ID=the application id
       OUTLOOK_TENANT_ID=the directory id
       USE_REPLY_SERVICE=true

6. Open `http://localhost:8000` → Replies → **Connect Outlook** and sign in to the mailbox.

The sign-in is saved in `data/outlook_token.json`. Treat it like a password; delete it to disconnect.
Only the Inbox is read (check Junk now and then). Nothing is changed in the mailbox.

**Backup:** if the Outlook check fails, the Replies page also asks the Render service (`USE_REPLY_SERVICE=true`).
The service only has replies that were actually delivered to it, so mail sent to your Outlook address is not
there. It waits in Outlook and is picked up when the connection works again.

## Replies from a normal mailbox (free)
If Brevo's inbound parsing is not available on your plan, replies can be read from any mailbox over IMAP:
1. Set `REPLY_TO_EMAIL` to that mailbox's address. Emails are still sent from `FROM_EMAIL`.
2. For Gmail, turn on 2-step verification, then create an **App password** (Google Account → Security).
3. Add `IMAP_USER` (the Gmail address) and `IMAP_PASSWORD` (the app password) to `.env`, and restart.
The Render service is asked only if the mailbox check fails; `USE_REPLY_SERVICE=false` turns that off. The mailbox is read-only: nothing is marked as
read, moved or deleted, and only messages that look like replies (from your contacts, or "Re:") are kept.

## Ready-made HTML emails
Invitation tab → **Email design** → pick the template → **Save** → **Send test** → send.
The design's suggested subjects rotate automatically while the saved subject is one of them (each once per
shuffled cycle). A subject you write yourself is used alone.

Templates are the `.html` files in `email_templates/`; drop in another file and restart to add one.
The file is not edited when sending: these are filled in on a copy:

| Write this in the template | Becomes |
|---|---|
| `{unsubscribe_url}` | the reader's one-click unsubscribe link |
| `{view_url}` | the “View it in your browser” page |

A template with `{unsubscribe_url}` is treated as having its own complete footer, so nothing is added under it.
Its footer must contain your postal address: **if you change `ORG_ADDRESS`, change the template footer too**
(otherwise the spam check blocks sending). Keep the lines around `{view_url}`
(`<!-- view-in-browser:start -->` / `end`): they are left out of the browser copy.

### View it in your browser
The page is served by your Render service from the same file, so **after changing a template, commit and push**.
Sending is stopped if the page is missing, so nobody receives a dead link. Emails already sent show the latest
pushed version of the design, so use a new file name for a new campaign. Typed messages have no browser view.

## Fixing the list before sending
**Contacts → Review and edit your list** is read live from `contacts.db`. **Edit** a name or address, **Remove**
one, or tick several and **Remove selected**. Only *pending* and *failed* contacts can be changed. Changes are
listed under **Removed or corrected**. A contact removed while a send is running is skipped if not yet sent.

## Email status
The **Email status** tab lists the actual addresses: unsubscribed, failed, bounced, complained,
filtered at upload (with the reason) and still waiting. Each list can be searched, copied or exported.
**Download Excel report** (here and on the Dashboard) saves all of them in one `.xlsx` file, one sheet per group.
