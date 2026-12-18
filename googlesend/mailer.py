"""Sending (SMTP) and inbox checking (IMAP) for Google Workspace inboxes.

Google Workspace inboxes accept SMTP/IMAP with an app password
(2-Step Verification must be on for the inbox). Hosts:
  smtp.gmail.com:587 (STARTTLS)   imap.gmail.com:993 (SSL)
"""
import email
import email.utils
import imaplib
import os
import re
import smtplib
from email.message import EmailMessage
from email.header import decode_header, make_header

SMTP_HOST = os.environ.get("GOOGLESEND_SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("GOOGLESEND_SMTP_PORT", "587"))
IMAP_HOST = os.environ.get("GOOGLESEND_IMAP_HOST", "imap.gmail.com")


class SendError(Exception):
    """kind: 'temporary' (retry later), 'recipient' (bad address, suppress it),
    'inbox' (problem with the sending inbox: bad login or Google's limit hit; pause it)."""

    def __init__(self, msg, kind="temporary"):
        super().__init__(msg)
        self.kind = kind


def _smtp_kind(code, text):
    t = (text or "").lower()
    if "5.4.5" in t or "sending limit" in t or "rate limit" in t or code in (530, 534, 535):
        return "inbox"
    if 500 <= code < 600:
        return "recipient"
    return "temporary"


def build_message(inbox, to_email, subject, body, in_reply_to=None):
    msg = EmailMessage()
    domain = inbox["email"].split("@", 1)[1]
    msg["From"] = email.utils.formataddr((inbox["from_name"] or "", inbox["email"]))
    msg["To"] = to_email
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=domain)
    # Lets Gmail/Yahoo show their own "Unsubscribe" button; requests land in this inbox
    # and the reply checker suppresses the sender.
    msg["List-Unsubscribe"] = f"<mailto:{inbox['email']}?subject=unsubscribe>"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return msg


class SmtpTransport:
    """Real sending through Google's SMTP server."""

    def send(self, inbox, msg, thread_id=None):
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
                s.starttls()
                s.login(inbox["email"], inbox["password"])
                refused = s.send_message(msg)
                if refused:
                    raise SendError(f"recipient refused: {refused}", "recipient")
        except SendError:
            raise
        except smtplib.SMTPAuthenticationError as e:
            raise SendError(f"login failed for {inbox['email']} (check the app password): {e.smtp_error!r}", "inbox")
        except smtplib.SMTPRecipientsRefused as e:
            code, text = next(iter(e.recipients.values()))
            raise SendError(f"recipient refused: {code} {text!r}", _smtp_kind(code, str(text)))
        except smtplib.SMTPResponseException as e:
            raise SendError(f"SMTP {e.smtp_code}: {e.smtp_error!r}", _smtp_kind(e.smtp_code, str(e.smtp_error)))
        except (OSError, smtplib.SMTPException) as e:
            raise SendError(f"connection error: {e}", "temporary")

    def test_login(self, inbox):
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(inbox["email"], inbox["password"])


class DryRunTransport:
    """Writes .eml files instead of sending. Used for testing and previews."""

    def __init__(self, outdir):
        self.outdir = outdir
        os.makedirs(outdir, exist_ok=True)
        self.sent = []

    def send(self, inbox, msg, thread_id=None):
        self.sent.append(msg)
        name = re.sub(r"[^A-Za-z0-9]+", "_", msg["Message-ID"]).strip("_")
        with open(os.path.join(self.outdir, name + ".eml"), "wb") as f:
            f.write(bytes(msg))
        return thread_id or "dry-" + name[:16]

    def test_login(self, inbox):
        return True


# ---------------- inbox checking ----------------

STOP_WORDS = re.compile(r"\b(unsubscribe|remove me|stop|opt[ -]?out|take me off)\b", re.I)


def _dec(v):
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:
        return v or ""


def _text_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() in ("text/plain", "message/delivery-status"):
                try:
                    return part.get_payload(decode=True).decode(errors="replace") if part.get_payload(decode=True) else str(part.get_payload())
                except Exception:
                    continue
        return ""
    payload = msg.get_payload(decode=True)
    return payload.decode(errors="replace") if payload else ""


def classify(raw_bytes):
    """Return (kind, address) for an incoming message:
    ('bounce', failed_addr) | ('unsubscribe', from_addr) | ('reply', from_addr) | (None, None)."""
    msg = email.message_from_bytes(raw_bytes)
    frm = email.utils.parseaddr(_dec(msg.get("From")))[1].lower()
    subject = _dec(msg.get("Subject"))
    body = _text_body(msg)
    if frm.startswith(("mailer-daemon@", "postmaster@")) or "delivery status notification" in subject.lower():
        failed = msg.get("X-Failed-Recipients")
        if not failed:
            m = re.search(r"Final-Recipient:\s*rfc822;\s*([^\s]+)", body, re.I) or re.search(
                r"(?:wasn't delivered to|couldn't be delivered to|delivered to)\s+<?([\w.+-]+@[\w.-]+)", body, re.I)
            failed = m.group(1) if m else None
            if not failed:
                for part in msg.walk():
                    if part.get_content_type() == "message/delivery-status":
                        m = re.search(r"Final-Recipient:\s*rfc822;\s*([^\s]+)", part.as_string(), re.I)
                        if m:
                            failed = m.group(1)
                            break
        return ("bounce", failed.strip().strip("<>").lower()) if failed else (None, None)
    if subject.strip().lower().startswith("unsubscribe"):
        return ("unsubscribe", frm)
    # Only look at the first few lines so quoted text of our own email doesn't match.
    first = "\n".join(l for l in body.splitlines()[:6] if not l.startswith(">"))
    if STOP_WORDS.search(first) and len(first) < 300:
        return ("unsubscribe", frm)
    return ("reply", frm)


class ImapChecker:
    def fetch_new(self, inbox, since_date, seen):
        """Yield (uid, raw_bytes) for messages since since_date not in seen."""
        out = []
        m = imaplib.IMAP4_SSL(IMAP_HOST)
        try:
            m.login(inbox["email"], inbox["password"])
            m.select("INBOX", readonly=True)  # never marks anything as read
            typ, data = m.uid("search", None, "SINCE", since_date.strftime("%d-%b-%Y"))
            for uid in (data[0] or b"").split():
                u = uid.decode()
                if u in seen:
                    continue
                typ, msgdata = m.uid("fetch", uid, "(BODY.PEEK[])")
                if msgdata and msgdata[0]:
                    out.append((u, msgdata[0][1]))
        finally:
            try:
                m.logout()
            except Exception:
                pass
        return out


class NullChecker:
    def __init__(self, messages=None):
        self.messages = messages or {}

    def fetch_new(self, inbox, since_date, seen):
        return [(u, raw) for u, raw in self.messages.get(inbox["email"], []) if u not in seen]


class RouterTransport:
    """Sends through the Gmail API for OAuth-connected inboxes, SMTP otherwise."""

    def __init__(self, smtp, gmail):
        self.smtp, self.gmail = smtp, gmail

    def _pick(self, inbox):
        return self.gmail if inbox.get("auth_type") == "oauth" else self.smtp

    def send(self, inbox, msg, thread_id=None):
        return self._pick(inbox).send(inbox, msg, thread_id)

    def test_login(self, inbox):
        return self._pick(inbox).test_login(inbox)


class RouterChecker:
    def __init__(self, imap, gmail):
        self.imap, self.gmail = imap, gmail

    def fetch_new(self, inbox, since_date, seen):
        c = self.gmail if inbox.get("auth_type") == "oauth" else self.imap
        return c.fetch_new(inbox, since_date, seen)
