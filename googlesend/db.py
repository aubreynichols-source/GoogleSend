"""SQLite storage for inboxes, contacts, campaigns, enrollments and send log."""
import json
import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS inboxes (
    email TEXT PRIMARY KEY,
    password TEXT NOT NULL,
    from_name TEXT NOT NULL DEFAULT '',
    daily_limit INTEGER NOT NULL DEFAULT 30,
    active INTEGER NOT NULL DEFAULT 1,
    next_allowed_at TEXT
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    fields TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS suppression (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS campaigns (
    name TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'paused'
);
CREATE TABLE IF NOT EXISTS enrollments (
    id INTEGER PRIMARY KEY,
    campaign TEXT NOT NULL REFERENCES campaigns(name),
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    inbox_email TEXT,
    step INTEGER NOT NULL DEFAULT 0,
    next_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    thread_message_id TEXT,
    thread_subject TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE (campaign, contact_id)
);
CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY,
    enrollment_id INTEGER NOT NULL REFERENCES enrollments(id),
    inbox_email TEXT NOT NULL,
    to_email TEXT NOT NULL,
    step INTEGER NOT NULL,
    message_id TEXT,
    sent_at TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS seen_uids (
    inbox_email TEXT NOT NULL,
    uid TEXT NOT NULL,
    PRIMARY KEY (inbox_email, uid)
);
CREATE INDEX IF NOT EXISTS idx_enroll_due ON enrollments(status, next_at);
CREATE INDEX IF NOT EXISTS idx_sends_inbox ON sends(inbox_email, sent_at);
"""


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s):
    return datetime.fromisoformat(s) if s else None


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn):
    cols = lambda t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
    if "auth_type" not in cols("inboxes"):
        conn.execute("ALTER TABLE inboxes ADD COLUMN auth_type TEXT NOT NULL DEFAULT 'app_password'")
    if "refresh_token" not in cols("inboxes"):
        conn.execute("ALTER TABLE inboxes ADD COLUMN refresh_token TEXT")
    if "gmail_thread_id" not in cols("enrollments"):
        conn.execute("ALTER TABLE enrollments ADD COLUMN gmail_thread_id TEXT")
    conn.commit()


def norm(email):
    return (email or "").strip().lower()


def upsert_inbox(conn, email, password, from_name="", daily_limit=30):
    conn.execute(
        """INSERT INTO inboxes (email, password, from_name, daily_limit) VALUES (?,?,?,?)
           ON CONFLICT(email) DO UPDATE SET password=excluded.password,
             from_name=excluded.from_name, daily_limit=excluded.daily_limit""",
        (norm(email), password, from_name, int(daily_limit)),
    )


def upsert_oauth_inbox(conn, email, refresh_token, from_name="", daily_limit=30):
    conn.execute(
        """INSERT INTO inboxes (email, password, from_name, daily_limit, auth_type, refresh_token, active)
           VALUES (?, '', ?, ?, 'oauth', ?, 1)
           ON CONFLICT(email) DO UPDATE SET auth_type='oauth', refresh_token=excluded.refresh_token,
             active=1, next_allowed_at=NULL""",
        (norm(email), from_name, int(daily_limit), refresh_token),
    )


def upsert_contact(conn, email, fields):
    email = norm(email)
    conn.execute(
        """INSERT INTO contacts (email, fields) VALUES (?, ?)
           ON CONFLICT(email) DO UPDATE SET fields=excluded.fields""",
        (email, json.dumps(fields)),
    )
    return conn.execute("SELECT id FROM contacts WHERE email=?", (email,)).fetchone()["id"]


def suppress(conn, email, reason):
    conn.execute(
        "INSERT OR IGNORE INTO suppression (email, reason, created_at) VALUES (?,?,?)",
        (norm(email), reason, iso(utcnow())),
    )
    # Stop every active sequence for this address.
    conn.execute(
        """UPDATE enrollments SET status=? WHERE status='active' AND contact_id IN
           (SELECT id FROM contacts WHERE email=?)""",
        (reason, norm(email)),
    )


def is_suppressed(conn, email):
    return conn.execute("SELECT 1 FROM suppression WHERE email=?", (norm(email),)).fetchone() is not None


def sent_today(conn, inbox_email, day_start_utc):
    return conn.execute(
        "SELECT COUNT(*) c FROM sends WHERE inbox_email=? AND status='sent' AND sent_at>=?",
        (inbox_email, iso(day_start_utc)),
    ).fetchone()["c"]
