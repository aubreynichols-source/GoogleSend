# GoogleSend

A self-hosted sender for your Google Workspace inboxes (e.g. the ones from Inbox Kit).
Import a CSV, paste your template, press start. It sends slowly and evenly across your
inboxes, threads follow-ups, and stops on replies, bounces and unsubscribes.

No external Python packages are needed (Python 3.11+ standard library only).

## What it does

- **Two ways to connect inboxes**
  - **Connect Google inbox** (Gmail API, OAuth sign-in). Recommended.
  - **App password** (SMTP/IMAP). Add one at a time, or bulk-import a CSV: `email,app_password,name,daily_limit`.
- **Campaigns** are sequences: a first email plus optional follow-ups N days later. Follow-ups are sent from the same inbox in the same thread.
- **CSV import**: an email column is required. Every other column becomes a merge field: `{first_name}`, `{company}`, or anything else. Use `{first_name|there}` for a fallback. A contact missing a field with no fallback is skipped, so nobody gets a broken "Hi {first_name}".
- **Pacing that stays inside Google's limits**
  - Each inbox has a rolling 24-hour cap. The default is 30 and the hard maximum is 200. Google's own Workspace cap is 2,000/day, but cold outreach should stay far below it.
  - Each inbox waits a random 5 to 12 minutes (configurable) between emails.
  - Sending only happens in your window (days, hours, timezone).
  - Optional cap on new contacts per day per campaign.
  - If Google reports a rate limit, that inbox rests for 24 hours. If a login fails, the inbox is turned off.
- **Compliance built in**: a `List-Unsubscribe` header (Gmail shows an Unsubscribe button), a footer with your address and opt-out line, and a global do-not-email list. Hard bounces, "unsubscribe" or "stop" replies, and manual adds are never emailed again.
- **Reply detection**: inboxes are checked every 5 minutes (read-only; nothing gets marked as read). When someone replies, their sequence stops.
- **Dashboard**: overview, inboxes, campaigns (sequence editor with live preview, contacts, schedule), activity log, do-not-email list, settings.
- **API** for adding contacts from other tools (see Settings in the dashboard).

## Google Cloud setup (once)

1. Google Cloud Console → enable the **Gmail API**.
2. **OAuth consent screen**:
   - If all your inboxes are in **one** Google Workspace, choose **Internal**. No Google review is needed and sign-ins don't expire.
   - If they're spread across several Workspaces, it has to be **External**. In Testing mode you can add up to 100 test users, but each sign-in **expires after 7 days** and the inbox has to be reconnected. Publishing an app that uses Gmail scopes requires Google's restricted-scope verification. For many separate Workspaces, app passwords are often simpler.
3. **Credentials → Create OAuth client → Web application**. Authorized redirect URI: `https://YOUR_DOMAIN/oauth/callback`
4. Put the client ID and secret into `.env`.

Scopes used: `gmail.send` (send) and `gmail.readonly` (detect replies and bounces).

## Deploy on a VPS (Docker, automatic HTTPS)

Requirements: a VPS with Docker, and a domain/subdomain with an **A record** pointing to the VPS IP.

```bash
git clone https://github.com/aubreynichols-source/GoogleSend.git
cd GoogleSend
cp .env.example .env
nano .env        # fill in DOMAIN, PUBLIC_URL, Google client, admin password, secret
docker compose up -d --build
```

Open `https://YOUR_DOMAIN` and sign in. Caddy gets the HTTPS certificate automatically. Data lives in `./data/googlesend.db`, so back that file up.

Useful commands:
```bash
docker compose logs -f app      # watch the engine
docker compose restart app      # after editing .env
git pull && docker compose up -d --build   # update
```

## Run locally / test without sending

```bash
python -m googlesend.server --dry-run      # http://127.0.0.1:8787, writes .eml files to ./outbox
python -m unittest discover tests          # run the tests
```

## Limits and honest caveats

- Deliverability depends mostly on your domains (SPF, DKIM, DMARC), warmup, list quality and content. Inbox Kit handles warmup; keep bounce rates under 2% and spam complaints under 0.3%.
- Gmail's bulk-sender rules ask for one-click (HTTPS) unsubscribe once you send 5,000+/day to Gmail addresses from one domain. This tool uses the mailto form, which is fine for low volume.
- Only email people you have a legitimate reason to contact, and honor opt-outs (the tool does this automatically).
