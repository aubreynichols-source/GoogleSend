"""Campaign engine: CSV import, scheduling, throttled sending, reply/bounce handling."""
import csv
import io
import json
import random
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db
from .mailer import SendError, build_message, classify
from .templates import MissingField, normalize_key, render

# Hard ceilings so a typo can't push an inbox past safe volume.
MAX_DAILY_PER_INBOX = 200       # Google's Workspace cap is 2,000/day; cold outreach should stay far below.
MIN_GAP_FLOOR_MINUTES = 1
MAX_TEMP_ATTEMPTS = 5

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")

DEFAULT_CAMPAIGN = {
    "steps": [{"subject": "", "body": "", "delay_days": 0}],
    "timezone": "America/New_York",
    "days": [0, 1, 2, 3, 4],
    "window_start": "09:00",
    "window_end": "17:00",
    "min_gap_minutes": 5,
    "max_gap_minutes": 12,
    "inboxes": [],               # empty = every active inbox
    "footer": "",
    "daily_new_limit": 0,        # 0 = no extra cap on brand-new contacts per day
}


class ValidationError(Exception):
    pass


# ---------------- config ----------------

def validate_campaign(cfg):
    out = dict(DEFAULT_CAMPAIGN)
    out.update(cfg or {})
    steps = out.get("steps") or []
    if not steps:
        raise ValidationError("A campaign needs at least one email step.")
    for i, s in enumerate(steps):
        if not (s.get("body") or "").strip():
            raise ValidationError(f"Step {i + 1} has no body.")
        if i == 0 and not (s.get("subject") or "").strip():
            raise ValidationError("The first email needs a subject.")
        s["delay_days"] = max(0, float(s.get("delay_days") or (0 if i == 0 else 3)))
    try:
        ZoneInfo(out["timezone"])
    except Exception:
        raise ValidationError(f"Unknown timezone {out['timezone']!r}.")
    for k in ("window_start", "window_end"):
        if not re.fullmatch(r"\d{1,2}:\d{2}", str(out[k])):
            raise ValidationError(f"{k} must look like 09:00.")
    lo = max(MIN_GAP_FLOOR_MINUTES, float(out["min_gap_minutes"]))
    hi = max(lo, float(out["max_gap_minutes"]))
    out["min_gap_minutes"], out["max_gap_minutes"] = lo, hi
    out["days"] = sorted({int(d) for d in out["days"] if 0 <= int(d) <= 6})
    if not out["days"]:
        raise ValidationError("Pick at least one sending day.")
    out["daily_new_limit"] = max(0, int(out.get("daily_new_limit") or 0))
    return out


def save_campaign(conn, name, cfg):
    name = (name or "").strip()
    if not name:
        raise ValidationError("Campaign name is required.")
    cfg = validate_campaign(cfg)
    conn.execute(
        """INSERT INTO campaigns (name, config) VALUES (?, ?)
           ON CONFLICT(name) DO UPDATE SET config=excluded.config""",
        (name, json.dumps(cfg)),
    )
    conn.commit()
    return cfg


def set_campaign_status(conn, name, status):
    assert status in ("running", "paused")
    conn.execute("UPDATE campaigns SET status=? WHERE name=?", (status, name))
    conn.commit()


def in_window(cfg, now_utc):
    local = now_utc.astimezone(ZoneInfo(cfg["timezone"]))
    if local.weekday() not in cfg["days"]:
        return False
    hm = local.strftime("%H:%M")
    return cfg["window_start"].zfill(5) <= hm < cfg["window_end"].zfill(5)


# ---------------- CSV import ----------------

def _read_csv(text):
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return list(csv.DictReader(io.StringIO(text), dialect=dialect))


def import_inboxes_csv(conn, text, default_limit=30):
    rows = _read_csv(text)
    added, errors = 0, []
    for n, r in enumerate(rows, start=2):
        r = {normalize_key(k): (v or "").strip() for k, v in r.items() if k}
        email = r.get("email") or r.get("email_address") or r.get("username") or ""
        pw = r.get("app_password") or r.get("password") or r.get("smtp_password") or ""
        if not EMAIL_RE.match(email) or not pw:
            errors.append(f"row {n}: needs an email and an app password")
            continue
        name = r.get("from_name") or r.get("name") or " ".join(
            x for x in (r.get("first_name"), r.get("last_name")) if x)
        limit = min(MAX_DAILY_PER_INBOX, int(float(r.get("daily_limit") or default_limit)))
        db.upsert_inbox(conn, email, pw.replace(" ", ""), name, limit)
        added += 1
    conn.commit()
    return {"imported": added, "errors": errors}


def import_contacts_csv(conn, text, campaign=None):
    rows = _read_csv(text)
    if not rows:
        return {"imported": 0, "enrolled": 0, "skipped_invalid": 0, "skipped_suppressed": 0, "duplicates": 0}
    email_col = next((k for k in rows[0] if k and normalize_key(k) in ("email", "email_address", "e_mail", "work_email")), None) \
        or next((k for k in rows[0] if k and "email" in k.lower()), None)
    if not email_col:
        raise ValidationError("Couldn't find an email column in that CSV.")
    stats = {"imported": 0, "enrolled": 0, "skipped_invalid": 0, "skipped_suppressed": 0, "duplicates": 0}
    seen = set()
    now = db.iso(db.utcnow())
    for r in rows:
        email = db.norm(r.get(email_col))
        if not EMAIL_RE.match(email):
            stats["skipped_invalid"] += 1
            continue
        if email in seen:
            stats["duplicates"] += 1
            continue
        seen.add(email)
        if db.is_suppressed(conn, email):
            stats["skipped_suppressed"] += 1
            continue
        fields = {normalize_key(k): (v or "").strip() for k, v in r.items() if k and k != email_col}
        fields["email"] = email
        cid = db.upsert_contact(conn, email, fields)
        stats["imported"] += 1
        if campaign:
            cur = conn.execute(
                "INSERT OR IGNORE INTO enrollments (campaign, contact_id, next_at) VALUES (?,?,?)",
                (campaign, cid, now))
            stats["enrolled"] += cur.rowcount
            if not cur.rowcount:
                stats["duplicates"] += 1
    conn.commit()
    return stats


# ---------------- sending ----------------

def _inboxes_for(conn, cfg):
    rows = conn.execute("SELECT * FROM inboxes WHERE active=1").fetchall()
    wanted = {db.norm(e) for e in cfg.get("inboxes") or []}
    return [dict(r) for r in rows if not wanted or r["email"] in wanted]


def _available(conn, inbox, now):
    nxt = db.parse_iso(inbox.get("next_allowed_at"))
    if nxt and nxt > now:
        return False
    return db.sent_today(conn, inbox["email"], now - timedelta(hours=24)) < inbox["daily_limit"]


def _new_started_today(conn, campaign, now):
    return conn.execute(
        """SELECT COUNT(*) c FROM sends s JOIN enrollments e ON e.id=s.enrollment_id
           WHERE e.campaign=? AND s.step=0 AND s.status='sent' AND s.sent_at>=?""",
        (campaign, db.iso(now - timedelta(hours=24)))).fetchone()["c"]


def compose(cfg, contact_fields, step, thread_subject=None):
    s = cfg["steps"][step]
    body = render(s["body"], contact_fields)
    footer = (cfg.get("footer") or "").strip()
    if footer:
        body = body.rstrip() + "\n\n" + render(footer, contact_fields)
    if step > 0 and not (s.get("subject") or "").strip():
        subj = thread_subject or ""
        subject = subj if subj.lower().startswith("re:") else f"Re: {subj}"
    else:
        subject = render(s["subject"], contact_fields)
    return subject, body


def tick(conn, transport, now=None, rng=random):
    """Send whatever is due right now, respecting windows, gaps and daily caps.
    Returns the number of emails sent."""
    now = now or db.utcnow()
    sent = 0
    for camp in conn.execute("SELECT * FROM campaigns WHERE status='running'").fetchall():
        cfg = json.loads(camp["config"])
        if not in_window(cfg, now):
            continue
        inboxes = {i["email"]: i for i in _inboxes_for(conn, cfg)}
        if not inboxes:
            continue
        new_cap = cfg.get("daily_new_limit") or 0
        new_today = _new_started_today(conn, camp["name"], now) if new_cap else 0
        due = conn.execute(
            """SELECT e.*, c.email AS to_email, c.fields AS fields FROM enrollments e
               JOIN contacts c ON c.id=e.contact_id
               WHERE e.campaign=? AND e.status='active' AND e.next_at<=?
               ORDER BY e.step DESC, e.next_at, e.id LIMIT 500""",
            (camp["name"], db.iso(now))).fetchall()
        for e in due:
            if db.is_suppressed(conn, e["to_email"]):
                conn.execute("UPDATE enrollments SET status='suppressed' WHERE id=?", (e["id"],))
                continue
            if e["step"] == 0 and new_cap and new_today >= new_cap:
                continue
            # A follow-up must come from the same inbox as the first email (same thread).
            if e["inbox_email"]:
                inbox = inboxes.get(e["inbox_email"])
                if not inbox or not _available(conn, inbox, now):
                    continue
            else:
                free = [i for i in inboxes.values() if _available(conn, i, now)]
                if not free:
                    continue
                inbox = min(free, key=lambda i: (db.sent_today(conn, i["email"], now - timedelta(hours=24)), i["email"]))
            try:
                subject, body = compose(cfg, json.loads(e["fields"]), e["step"], e["thread_subject"])
            except MissingField as mf:
                conn.execute("UPDATE enrollments SET status='failed' WHERE id=?", (e["id"],))
                _log(conn, e, inbox, now, None, "failed", f"contact has no value for {{{mf}}} and the template gives no fallback")
                continue
            msg = build_message(inbox, e["to_email"], subject, body, in_reply_to=e["thread_message_id"])
            gap = rng.uniform(cfg["min_gap_minutes"], cfg["max_gap_minutes"])
            try:
                tid = transport.send(inbox, msg, e["gmail_thread_id"])
            except SendError as err:
                _handle_error(conn, e, inbox, now, err)
                continue
            _log(conn, e, inbox, now, msg["Message-ID"], "sent", None)
            nxt_step = e["step"] + 1
            if nxt_step < len(cfg["steps"]):
                next_at = now + timedelta(days=cfg["steps"][nxt_step]["delay_days"])
                status = "active"
            else:
                next_at, status = now, "finished"
            conn.execute(
                """UPDATE enrollments SET inbox_email=?, step=?, next_at=?, status=?, attempts=0,
                   thread_message_id=COALESCE(thread_message_id, ?), thread_subject=COALESCE(thread_subject, ?),
                   gmail_thread_id=COALESCE(gmail_thread_id, ?)
                   WHERE id=?""",
                (inbox["email"], nxt_step, db.iso(next_at), status, msg["Message-ID"], subject, tid, e["id"]))
            nxt_allowed = db.iso(now + timedelta(minutes=gap))
            conn.execute("UPDATE inboxes SET next_allowed_at=? WHERE email=?", (nxt_allowed, inbox["email"]))
            inbox["next_allowed_at"] = nxt_allowed
            if e["step"] == 0:
                new_today += 1
            sent += 1
            conn.commit()
        conn.commit()
    return sent


def _log(conn, e, inbox, now, message_id, status, error):
    conn.execute(
        "INSERT INTO sends (enrollment_id, inbox_email, to_email, step, message_id, sent_at, status, error) VALUES (?,?,?,?,?,?,?,?)",
        (e["id"], inbox["email"], e["to_email"], e["step"], message_id, db.iso(now), status, error))


def _handle_error(conn, e, inbox, now, err):
    _log(conn, e, inbox, now, None, "error", str(err))
    if err.kind == "recipient":
        db.suppress(conn, e["to_email"], "bounced")
    elif err.kind == "inbox":
        if "login" in str(err).lower():
            conn.execute("UPDATE inboxes SET active=0 WHERE email=?", (inbox["email"],))
        else:  # Google said this inbox hit a limit: rest it for a day.
            conn.execute("UPDATE inboxes SET next_allowed_at=? WHERE email=?",
                         (db.iso(now + timedelta(hours=24)), inbox["email"]))
    else:
        attempts = e["attempts"] + 1
        if attempts >= MAX_TEMP_ATTEMPTS:
            conn.execute("UPDATE enrollments SET status='failed', attempts=? WHERE id=?", (attempts, e["id"]))
        else:
            conn.execute("UPDATE enrollments SET attempts=?, next_at=? WHERE id=?",
                         (attempts, db.iso(now + timedelta(minutes=15 * attempts)), e["id"]))
    conn.commit()


# ---------------- replies / bounces ----------------

def check_inboxes(conn, checker, now=None, lookback_days=7):
    now = now or db.utcnow()
    result = {"replies": 0, "bounces": 0, "unsubscribes": 0, "errors": []}
    for inbox in conn.execute("SELECT * FROM inboxes WHERE active=1").fetchall():
        inbox = dict(inbox)
        seen = {r["uid"] for r in conn.execute("SELECT uid FROM seen_uids WHERE inbox_email=?", (inbox["email"],))}
        try:
            msgs = checker.fetch_new(inbox, now - timedelta(days=lookback_days), seen)
        except Exception as ex:
            result["errors"].append(f"{inbox['email']}: {ex}")
            continue
        for uid, raw in msgs:
            kind, addr = classify(raw)
            if kind == "bounce" and addr:
                db.suppress(conn, addr, "bounced")
                result["bounces"] += 1
            elif kind == "unsubscribe" and addr and _is_contact(conn, addr):
                db.suppress(conn, addr, "unsubscribed")
                result["unsubscribes"] += 1
            elif kind == "reply" and addr:
                cur = conn.execute(
                    """UPDATE enrollments SET status='replied' WHERE status IN ('active','finished')
                       AND contact_id IN (SELECT id FROM contacts WHERE email=?)""", (addr,))
                result["replies"] += 1 if cur.rowcount else 0
            conn.execute("INSERT OR IGNORE INTO seen_uids (inbox_email, uid) VALUES (?,?)", (inbox["email"], uid))
        conn.commit()
    return result


def _is_contact(conn, addr):
    return conn.execute("SELECT 1 FROM contacts WHERE email=?", (db.norm(addr),)).fetchone() is not None


# ---------------- reporting ----------------

def stats(conn, now=None):
    now = now or db.utcnow()
    day = db.iso(now - timedelta(hours=24))
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    capacity = q("SELECT COALESCE(SUM(daily_limit),0) FROM inboxes WHERE active=1")
    sent24 = q("SELECT COUNT(*) FROM sends WHERE status='sent' AND sent_at>=?", day)
    hours = []
    for h in range(23, -1, -1):
        a, b = now - timedelta(hours=h + 1), now - timedelta(hours=h)
        hours.append(q("SELECT COUNT(*) FROM sends WHERE status='sent' AND sent_at>=? AND sent_at<?", db.iso(a), db.iso(b)))
    return {
        "sent_24h": sent24,
        "capacity_24h": capacity,
        "sent_total": q("SELECT COUNT(*) FROM sends WHERE status='sent'"),
        "errors_24h": q("SELECT COUNT(*) FROM sends WHERE status IN ('error','failed') AND sent_at>=?", day),
        "replied": q("SELECT COUNT(*) FROM enrollments WHERE status='replied'"),
        "bounced": q("SELECT COUNT(*) FROM suppression WHERE reason='bounced'"),
        "unsubscribed": q("SELECT COUNT(*) FROM suppression WHERE reason='unsubscribed'"),
        "queued": q("SELECT COUNT(*) FROM enrollments WHERE status='active'"),
        "contacts": q("SELECT COUNT(*) FROM contacts"),
        "inboxes_active": q("SELECT COUNT(*) FROM inboxes WHERE active=1"),
        "hourly": hours,
    }


def campaign_summary(conn, name):
    rows = conn.execute("SELECT status, COUNT(*) c FROM enrollments WHERE campaign=? GROUP BY status", (name,)).fetchall()
    counts = {r["status"]: r["c"] for r in rows}
    q = lambda sql: conn.execute(sql, (name,)).fetchone()[0]
    sent = q("SELECT COUNT(*) FROM sends s JOIN enrollments e ON e.id=s.enrollment_id WHERE e.campaign=? AND s.status='sent'")
    contacted = q("SELECT COUNT(DISTINCT s.enrollment_id) FROM sends s JOIN enrollments e ON e.id=s.enrollment_id WHERE e.campaign=? AND s.status='sent'")
    total = sum(counts.values())
    return {"total": total, "sent": sent, "contacted": contacted, **counts,
            "reply_rate": round(100 * counts.get("replied", 0) / contacted, 1) if contacted else 0.0}
