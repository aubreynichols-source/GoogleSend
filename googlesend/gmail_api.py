"""Gmail API transport and inbox checker, using per-inbox OAuth refresh tokens.

Flow: dashboard "Connect inbox" -> Google consent -> /oauth/callback stores a
refresh token for that inbox. Sending uses users.messages.send; reply/bounce
checking uses users.messages.list + get(format=raw). Stdlib only.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]

from .mailer import SendError


def client_id():
    return os.environ.get("GOOGLE_CLIENT_ID", "")


def client_secret():
    return os.environ.get("GOOGLE_CLIENT_SECRET", "")


def redirect_uri():
    return os.environ.get("PUBLIC_URL", "http://localhost:8787").rstrip("/") + "/oauth/callback"


def configured():
    return bool(client_id() and client_secret())


def auth_url(state, login_hint=None):
    q = {
        "client_id": client_id(), "redirect_uri": redirect_uri(), "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": state,
    }
    if login_hint:
        q["login_hint"] = login_hint
    return AUTH_URL + "?" + urllib.parse.urlencode(q)


def _post_form(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def exchange_code(code):
    """Returns (email, refresh_token)."""
    tok = _post_form(TOKEN_URL, {
        "code": code, "client_id": client_id(), "client_secret": client_secret(),
        "redirect_uri": redirect_uri(), "grant_type": "authorization_code"})
    if "refresh_token" not in tok:
        raise SendError("Google returned no refresh token. Remove the app's access at "
                        "myaccount.google.com/permissions and connect again.", "inbox")
    profile = _call("GET", "/profile", tok["access_token"])
    return profile["emailAddress"].lower(), tok["refresh_token"]


def _call(method, path, token, body=None, query=None):
    url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


class _Tokens:
    """Caches short-lived access tokens per inbox."""

    def __init__(self):
        self.cache = {}

    def get(self, inbox, force=False):
        hit = self.cache.get(inbox["email"])
        if hit and not force and hit[1] > time.time() + 60:
            return hit[0]
        try:
            tok = _post_form(TOKEN_URL, {
                "client_id": client_id(), "client_secret": client_secret(),
                "refresh_token": inbox["refresh_token"], "grant_type": "refresh_token"})
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            if "invalid_grant" in detail:
                raise SendError(f"login expired for {inbox['email']}: reconnect it in the dashboard", "inbox")
            raise SendError(f"token refresh failed: {e.code} {detail[:200]}", "temporary")
        except OSError as e:
            raise SendError(f"connection error: {e}", "temporary")
        self.cache[inbox["email"]] = (tok["access_token"], time.time() + int(tok.get("expires_in", 3600)))
        return tok["access_token"]


def _classify_http(e):
    detail = e.read().decode(errors="replace")
    low = detail.lower()
    if e.code == 429 or "ratelimitexceeded" in low.replace(" ", "") or "limit exceeded" in low or "dailylimit" in low:
        return SendError(f"Google rate limit: {detail[:300]}", "inbox")
    if e.code in (401, 403):
        return SendError(f"login failed / not permitted ({e.code}): {detail[:300]}", "inbox")
    if e.code == 400 and ("invalid to header" in low or "recipient" in low or "invalid" in low and "address" in low):
        return SendError(f"bad recipient: {detail[:300]}", "recipient")
    if e.code >= 500:
        return SendError(f"Google error {e.code}", "temporary")
    return SendError(f"Gmail API {e.code}: {detail[:300]}", "temporary")


class GmailApiTransport:
    def __init__(self):
        self.tokens = _Tokens()

    def send(self, inbox, msg, thread_id=None):
        raw = base64.urlsafe_b64encode(bytes(msg)).decode()
        body = {"raw": raw}
        if thread_id:
            body["threadId"] = thread_id
        for attempt in range(2):
            token = self.tokens.get(inbox, force=attempt > 0)
            try:
                res = _call("POST", "/messages/send", token, body)
                return res.get("threadId")
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    continue
                raise _classify_http(e)
            except OSError as e:
                raise SendError(f"connection error: {e}", "temporary")

    def test_login(self, inbox):
        _call("GET", "/profile", self.tokens.get(inbox, force=True))
        return True


class GmailApiChecker:
    def __init__(self, tokens=None):
        self.tokens = tokens or _Tokens()

    def fetch_new(self, inbox, since_date, seen):
        token = self.tokens.get(inbox)
        days = max(1, int((time.time() - since_date.timestamp()) // 86400) + 1)
        out, page = [], None
        while True:
            q = {"q": f"in:inbox newer_than:{days}d", "maxResults": 100}
            if page:
                q["pageToken"] = page
            res = _call("GET", "/messages", token, query=q)
            for m in res.get("messages", []):
                if m["id"] in seen:
                    continue
                full = _call("GET", f"/messages/{m['id']}", token, query={"format": "raw"})
                out.append((m["id"], base64.urlsafe_b64decode(full["raw"] + "==")))
            page = res.get("nextPageToken")
            if not page or len(out) > 500:
                return out
