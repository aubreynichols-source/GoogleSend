"""Local web server: JSON API + dashboard UI + background sending worker."""
import argparse
import hashlib
import hmac
import secrets
from http.cookies import SimpleCookie
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import db, engine, gmail_api
from .mailer import (DryRunTransport, ImapChecker, NullChecker, RouterChecker, RouterTransport, SendError,
                     SmtpTransport, build_message)

STATIC = os.path.join(os.path.dirname(__file__), "static")


class App:
    def __init__(self, db_path, dry_run=False, tick_seconds=20, check_minutes=5):
        self.db_path = db_path
        self.dry_run = dry_run
        if dry_run:
            self.transport = DryRunTransport(os.path.join(os.path.dirname(os.path.abspath(db_path)), "outbox"))
            self.checker = NullChecker()
        else:
            g = gmail_api.GmailApiTransport()
            self.transport = RouterTransport(SmtpTransport(), g)
            self.checker = RouterChecker(ImapChecker(), gmail_api.GmailApiChecker(g.tokens))
        self.tick_seconds = tick_seconds
        self.check_minutes = check_minutes
        self.log = deque(maxlen=200)
        self.last_tick = None
        self.last_check = None
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self.api_key = os.environ.get("GOOGLESEND_API_KEY", "")
        self.admin_user = os.environ.get("GOOGLESEND_ADMIN_USER", "admin")
        self.admin_password = os.environ.get("GOOGLESEND_ADMIN_PASSWORD", "")
        self.secret = (os.environ.get("GOOGLESEND_SECRET") or secrets.token_hex(32)).encode()
        self.conn().close()

    # ---- signed tokens (login cookie + OAuth state) ----
    def sign(self, payload, ttl):
        body = f"{payload}|{int(time.time()) + ttl}"
        mac = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}|{mac}"

    def verify(self, token):
        try:
            payload, exp, mac = (token or "").rsplit("|", 2)
        except ValueError:
            return None
        good = hmac.new(self.secret, f"{payload}|{exp}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac, good) or int(exp) < time.time():
            return None
        return payload

    def conn(self):
        c = db.connect(self.db_path)
        c.execute("PRAGMA busy_timeout = 10000")
        return c

    def note(self, kind, text):
        self.log.appendleft({"at": db.iso(db.utcnow()), "kind": kind, "text": text})

    def worker(self):
        last_check = 0.0
        while not self._stop.is_set():
            try:
                with self.lock:
                    c = self.conn()
                    n = engine.tick(c, self.transport)
                    self.last_tick = db.iso(db.utcnow())
                    if n:
                        self.note("send", f"Sent {n} email{'s' if n != 1 else ''}")
                    if time.time() - last_check > self.check_minutes * 60:
                        r = engine.check_inboxes(c, self.checker)
                        last_check = time.time()
                        self.last_check = db.iso(db.utcnow())
                        if r["replies"] or r["bounces"] or r["unsubscribes"]:
                            self.note("inbox", f"{r['replies']} replies, {r['bounces']} bounces, {r['unsubscribes']} unsubscribes")
                        for e in r["errors"]:
                            self.note("error", e)
                    c.close()
            except Exception as ex:  # keep the worker alive no matter what
                self.note("error", f"worker: {ex}")
            self._stop.wait(self.tick_seconds)

    def stop(self):
        self._stop.set()


def make_handler(app):
    class H(BaseHTTPRequestHandler):
        server_version = "GoogleSend/1.0"

        def log_message(self, *a):
            pass

        # ---- helpers ----
        def send_json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 50 * 1024 * 1024:
                raise engine.ValidationError("Upload too large (50 MB max).")
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw or b"{}")

        def session_user(self):
            ck = SimpleCookie(self.headers.get("Cookie", ""))
            return app.verify(ck["gs_session"].value) if "gs_session" in ck else None

        def authed(self):
            if app.api_key and hmac.compare_digest(self.headers.get("X-API-Key", ""), app.api_key):
                return True
            if not app.admin_password:  # local use with no password configured
                return True
            return self.session_user() is not None

        def redirect(self, url, cookie=None):
            self.send_response(302)
            self.send_header("Location", url)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        def cookie(self, value, max_age):
            secure = "; Secure" if os.environ.get("PUBLIC_URL", "").startswith("https") else ""
            return f"gs_session={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}"

        def route(self, method):
            u = urlparse(self.path)
            parts = [unquote(p) for p in u.path.strip("/").split("/") if p]
            qs = parse_qs(u.query)
            if parts == ["api", "login"] and method == "POST":
                d = self.body()
                ok = app.admin_password and hmac.compare_digest(str(d.get("user", "")), app.admin_user) \
                    and hmac.compare_digest(str(d.get("password", "")), app.admin_password)
                if not ok:
                    time.sleep(1)
                    return self.send_json({"error": "Wrong username or password."}, 401)
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Set-Cookie", self.cookie(app.sign(app.admin_user, 14 * 86400), 14 * 86400))
                self.end_headers()
                return self.wfile.write(body)
            if parts == ["api", "logout"]:
                return self.redirect("/", self.cookie("", 0))
            if parts == ["oauth", "start"]:
                if not self.authed():
                    return self.redirect("/")
                if not gmail_api.configured():
                    return self.redirect("/#inboxes?error=" + "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env")
                hint = (qs.get("hint") or [None])[0]
                return self.redirect(gmail_api.auth_url(app.sign(secrets.token_hex(8), 900), hint))
            if parts == ["oauth", "callback"]:
                return self.oauth_callback(qs)
            if not parts or parts[0] != "api":
                return self.static(u.path)
            if not self.authed():
                return self.send_json({"error": "login required"}, 401)
            try:
                c = app.conn()
                try:
                    res = api(app, c, method, parts[1:], parse_qs(u.query), self.body if method != "GET" else None)
                finally:
                    c.close()
                if res is None:
                    return self.send_json({"error": "not found"}, 404)
                self.send_json(res)
            except engine.ValidationError as ex:
                self.send_json({"error": str(ex)}, 400)
            except json.JSONDecodeError:
                self.send_json({"error": "Body must be JSON."}, 400)
            except Exception as ex:
                app.note("error", f"api: {ex}")
                self.send_json({"error": f"Server error: {ex}"}, 500)

        def oauth_callback(self, qs):
            from urllib.parse import quote
            if (qs.get("error") or [None])[0]:
                return self.redirect("/#inboxes?error=" + quote("Google sign-in was cancelled."))
            if not app.verify((qs.get("state") or [""])[0]):
                return self.redirect("/#inboxes?error=" + quote("Sign-in link expired. Try again."))
            try:
                email, refresh = gmail_api.exchange_code((qs.get("code") or [""])[0])
            except Exception as ex:
                app.note("error", f"oauth: {ex}")
                return self.redirect("/#inboxes?error=" + quote(f"Google sign-in failed: {ex}"))
            c = app.conn()
            try:
                db.upsert_oauth_inbox(c, email, refresh)
                c.commit()
            finally:
                c.close()
            app.note("inbox", f"Connected {email}")
            return self.redirect("/#inboxes?connected=" + quote(email))

        def static(self, path):
            name = "index.html" if path in ("/", "") else path.lstrip("/")
            full = os.path.realpath(os.path.join(STATIC, name))
            if not full.startswith(os.path.realpath(STATIC)) or not os.path.isfile(full):
                full = os.path.join(STATIC, "index.html")
            ctype = {"html": "text/html", "js": "text/javascript", "css": "text/css", "svg": "image/svg+xml"}.get(
                full.rsplit(".", 1)[-1], "application/octet-stream")
            data = open(full, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.route("GET")

        def do_POST(self):
            self.route("POST")

        def do_DELETE(self):
            self.route("DELETE")

    return H


def _inbox_public(conn, r):
    now = db.utcnow()
    from datetime import timedelta
    return {
        "email": r["email"], "from_name": r["from_name"], "daily_limit": r["daily_limit"],
        "active": bool(r["active"]), "next_allowed_at": r["next_allowed_at"],
        "auth_type": r["auth_type"],
        "sent_24h": db.sent_today(conn, r["email"], now - timedelta(hours=24)),
    }


def api(app, c, method, p, qs, body):
    """Dispatch /api/... requests. Returns a JSON-able object, or None for 404."""
    B = (lambda: body()) if body else (lambda: {})

    if p == ["status"] and method == "GET":
        return {"dry_run": app.dry_run, "oauth_ready": gmail_api.configured(),
                "redirect_uri": gmail_api.redirect_uri(), "last_tick": app.last_tick, "last_check": app.last_check,
                "log": list(app.log)[:50], "stats": engine.stats(c)}

    # ---------- inboxes ----------
    if p == ["inboxes"] and method == "GET":
        return [_inbox_public(c, r) for r in c.execute("SELECT * FROM inboxes ORDER BY email")]
    if p == ["inboxes"] and method == "POST":
        d = B()
        email = db.norm(d.get("email"))
        if not engine.EMAIL_RE.match(email) or not d.get("password"):
            raise engine.ValidationError("Email and app password are required.")
        limit = min(engine.MAX_DAILY_PER_INBOX, int(d.get("daily_limit") or 30))
        db.upsert_inbox(c, email, d["password"].replace(" ", ""), d.get("from_name", ""), limit)
        c.commit()
        return {"ok": True}
    if p == ["inboxes", "import"] and method == "POST":
        d = B()
        return engine.import_inboxes_csv(c, d.get("csv", ""), int(d.get("daily_limit") or 30))
    if len(p) == 2 and p[0] == "inboxes" and method == "DELETE":
        c.execute("DELETE FROM inboxes WHERE email=?", (db.norm(p[1]),))
        c.commit()
        return {"ok": True}
    if len(p) == 3 and p[0] == "inboxes":
        row = c.execute("SELECT * FROM inboxes WHERE email=?", (db.norm(p[1]),)).fetchone()
        if not row:
            return None
        if p[2] == "toggle" and method == "POST":
            c.execute("UPDATE inboxes SET active=1-active, next_allowed_at=NULL WHERE email=?", (row["email"],))
            c.commit()
            return {"ok": True}
        if p[2] == "limit" and method == "POST":
            limit = max(1, min(engine.MAX_DAILY_PER_INBOX, int(B().get("daily_limit") or 30)))
            c.execute("UPDATE inboxes SET daily_limit=? WHERE email=?", (limit, row["email"]))
            c.commit()
            return {"ok": True, "daily_limit": limit}
        if p[2] == "test" and method == "POST":
            try:
                app.transport.test_login(dict(row))
                return {"ok": True}
            except Exception as ex:
                return {"ok": False, "error": str(ex)}

    # ---------- campaigns ----------
    if p == ["campaigns"] and method == "GET":
        out = []
        for r in c.execute("SELECT * FROM campaigns ORDER BY name"):
            out.append({"name": r["name"], "status": r["status"], "config": json.loads(r["config"]),
                        "summary": engine.campaign_summary(c, r["name"])})
        return out
    if p == ["campaigns"] and method == "POST":
        d = B()
        cfg = engine.save_campaign(c, d.get("name"), d.get("config") or {})
        return {"ok": True, "config": cfg}
    if len(p) >= 2 and p[0] == "campaigns":
        name = p[1]
        row = c.execute("SELECT * FROM campaigns WHERE name=?", (name,)).fetchone()
        if not row:
            return None
        cfg = json.loads(row["config"])
        action = p[2] if len(p) > 2 else None
        if action is None and method == "DELETE":
            c.execute("DELETE FROM sends WHERE enrollment_id IN (SELECT id FROM enrollments WHERE campaign=?)", (name,))
            c.execute("DELETE FROM enrollments WHERE campaign=?", (name,))
            c.execute("DELETE FROM campaigns WHERE name=?", (name,))
            c.commit()
            return {"ok": True}
        if action in ("start", "pause") and method == "POST":
            if action == "start" and not c.execute("SELECT 1 FROM inboxes WHERE active=1").fetchone():
                raise engine.ValidationError("Add at least one active inbox first.")
            engine.set_campaign_status(c, name, "running" if action == "start" else "paused")
            app.note("campaign", f"{name} {'started' if action == 'start' else 'paused'}")
            return {"ok": True}
        if action == "import" and method == "POST":
            r = engine.import_contacts_csv(c, B().get("csv", ""), campaign=name)
            app.note("import", f"{name}: {r['enrolled']} contacts queued")
            return r
        if action == "contacts" and method == "POST":
            # Programmatic add: {"contacts": [{"email": "...", "first_name": "..."}]}
            items = B().get("contacts") or []
            import csv, io
            if not items:
                raise engine.ValidationError("contacts must be a non-empty list.")
            keys = sorted({k for it in items for k in it})
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=keys)
            w.writeheader()
            w.writerows(items)
            return engine.import_contacts_csv(c, buf.getvalue(), campaign=name)
        if action == "contacts" and method == "GET":
            rows = c.execute(
                """SELECT c.email, c.fields, e.status, e.step, e.next_at, e.inbox_email FROM enrollments e
                   JOIN contacts c ON c.id=e.contact_id WHERE e.campaign=? ORDER BY e.id DESC LIMIT 500""",
                (name,)).fetchall()
            return [dict(r) | {"fields": json.loads(r["fields"])} for r in rows]
        if action == "preview" and method == "POST":
            d = B()
            pcfg = engine.validate_campaign(d.get("config") or cfg)
            sample = c.execute(
                "SELECT c.fields FROM enrollments e JOIN contacts c ON c.id=e.contact_id WHERE e.campaign=? LIMIT 1",
                (name,)).fetchone()
            fields = json.loads(sample["fields"]) if sample else {"first_name": "Alex", "company": "Acme", "email": "alex@example.com"}
            out = []
            for i in range(len(pcfg["steps"])):
                try:
                    s, b = engine.compose(pcfg, fields, i, engine.render(pcfg["steps"][0]["subject"], fields) if i else None)
                    out.append({"subject": s, "body": b})
                except engine.MissingField as mf:
                    out.append({"error": f"Missing value for {{{mf}}}. Add a fallback like {{{mf}|there}}."})
            return {"fields": fields, "steps": out}

    # ---------- one-off test send ----------
    if p == ["send-test"] and method == "POST":
        d = B()
        row = c.execute("SELECT * FROM inboxes WHERE email=?", (db.norm(d.get("from")),)).fetchone()
        if not row:
            raise engine.ValidationError("Pick an inbox to send from.")
        to = db.norm(d.get("to"))
        if not engine.EMAIL_RE.match(to):
            raise engine.ValidationError("Enter a valid recipient.")
        msg = build_message(dict(row), to, d.get("subject") or "Test from GoogleSend", d.get("body") or "It works.")
        try:
            app.transport.send(dict(row), msg)
        except SendError as ex:
            return {"ok": False, "error": str(ex)}
        app.note("send", f"Test email sent to {to}")
        return {"ok": True}

    # ---------- suppression & activity ----------
    if p == ["suppression"] and method == "GET":
        return [dict(r) for r in c.execute("SELECT * FROM suppression ORDER BY created_at DESC LIMIT 1000")]
    if p == ["suppression"] and method == "POST":
        d = B()
        emails = d.get("emails") or []
        for e in emails:
            if engine.EMAIL_RE.match(db.norm(e)):
                db.suppress(c, e, d.get("reason") or "manual")
        c.commit()
        return {"ok": True, "count": len(emails)}
    if p == ["activity"] and method == "GET":
        return [dict(r) for r in c.execute(
            """SELECT s.*, e.campaign FROM sends s JOIN enrollments e ON e.id=s.enrollment_id
               ORDER BY s.id DESC LIMIT 200""")]
    return None


def load_dotenv(path=".env"):
    """Minimal .env loader (KEY=VALUE lines). Real environment variables win."""
    if not os.path.isfile(path):
        return
    for line in open(path, encoding="utf-8-sig"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


def main(argv=None):
    load_dotenv(os.environ.get("GOOGLESEND_ENV_FILE", ".env"))
    ap = argparse.ArgumentParser(description="GoogleSend: automated sending from Google Workspace inboxes")
    ap.add_argument("--db", default=os.environ.get("GOOGLESEND_DB", "googlesend.db"))
    ap.add_argument("--host", default=os.environ.get("GOOGLESEND_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("GOOGLESEND_PORT", "8787")))
    ap.add_argument("--dry-run", action="store_true", help="write .eml files to ./outbox instead of sending")
    a = ap.parse_args(argv)
    if a.host not in ("127.0.0.1", "localhost") and not os.environ.get("GOOGLESEND_ADMIN_PASSWORD"):
        raise SystemExit("Refusing to listen on a public address without GOOGLESEND_ADMIN_PASSWORD set.")
    if a.host not in ("127.0.0.1", "localhost") and not os.environ.get("GOOGLESEND_SECRET"):
        raise SystemExit("Set GOOGLESEND_SECRET (any long random text) so logins survive restarts.")
    app = App(a.db, dry_run=a.dry_run or os.environ.get("GOOGLESEND_DRY_RUN") == "1")
    threading.Thread(target=app.worker, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(app))
    mode = "DRY RUN (nothing is really sent)" if app.dry_run else "LIVE"
    print(f"GoogleSend running [{mode}] -> http://{a.host}:{a.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        app.stop()


if __name__ == "__main__":
    main()
