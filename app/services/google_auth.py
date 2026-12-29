"""Sign in with Google, and signed-in requests to Google's APIs.

How signing in works (OAuth for installed apps, with PKCE):
1. Coldout opens Google's own sign-in page in your normal browser. Coldout never sees your password.
2. Google sends the browser back to Coldout on this PC with a one-time code.
3. Coldout exchanges the code for a "refresh token", which it keeps encrypted for your Windows user.

Which app is asking is identified by GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env (one Google Cloud
project for Coldout, not one per user).
"""
import base64
import hashlib
import json
import secrets
import sys
import threading
import time
from urllib.parse import urlencode

import httpx

from app.services import keys, settings_store
from app.services.outlook import MailUnavailable, MaybeSent, RefusedEmail

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"

READ_MAIL = "https://www.googleapis.com/auth/gmail.readonly"
# Drafts, and sending the emails you approved. It can't change or delete other emails.
WRITE_DRAFTS = "https://www.googleapis.com/auth/gmail.compose"
READ_CALENDAR = "https://www.googleapis.com/auth/calendar.events.readonly"
SCOPES = (READ_MAIL, WRITE_DRAFTS, READ_CALENDAR)

SIGN_IN_MINUTES = 15
_lock = threading.RLock()
_pending: dict[str, dict] = {}   # sign-ins started but not finished: state -> verifier, redirect, time
_access = {"token": None, "until": 0.0}


class GoogleUnavailable(MailUnavailable):
    """Google can't be reached or refused; the message is shown to the user."""


class SignInNeeded(GoogleUnavailable):
    """Access was revoked or expired: only signing in again helps."""


def http() -> httpx.Client:
    """Tests replace this with a fake Google."""
    return httpx.Client(timeout=30)


def configured() -> bool:
    return bool(keys.get("GOOGLE_CLIENT_ID") and keys.get("GOOGLE_CLIENT_SECRET"))


# ---- The saved sign-in ---------------------------------------------------------------------------

def _token_file():
    return settings_store.PATH.with_name("google_account.bin")


def _encrypt(data: bytes) -> bytes:
    if sys.platform != "win32":
        return data
    import win32crypt  # part of pywin32: only this Windows user can decrypt it
    return win32crypt.CryptProtectData(data, "Coldout", None, None, None, 0)


def _decrypt(data: bytes) -> bytes:
    if sys.platform != "win32":
        return data
    import win32crypt
    return win32crypt.CryptUnprotectData(data, None, None, None, 0)[1]


def _save_refresh_token(token: str) -> None:
    path = _token_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_bytes(_encrypt(json.dumps({"refresh_token": token}).encode()))
    tmp.replace(path)


def _refresh_token() -> str | None:
    try:
        return json.loads(_decrypt(_token_file().read_bytes()))["refresh_token"]
    except Exception:  # missing, damaged, or copied from another PC
        return None


def forget() -> None:
    """Sign out: ask Google to cancel the access, and delete it here either way."""
    with _lock:
        token = _refresh_token()
        _access.update(token=None, until=0.0)
        _token_file().unlink(missing_ok=True)
    if token:
        try:
            with http() as client:
                client.post(REVOKE_URL, data={"token": token})
        except httpx.HTTPError:
            pass  # offline: the local copy is gone, which is what matters here


# ---- Signing in -----------------------------------------------------------------------------------

def start(redirect_uri: str) -> str:
    """The address of Google's sign-in page for a new sign-in."""
    if not configured():
        raise GoogleUnavailable("Google sign-in isn't set up in this copy of Coldout yet.")
    now = time.monotonic()
    verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    with _lock:
        for old in [s for s, p in _pending.items() if now - p["at"] > SIGN_IN_MINUTES * 60]:
            del _pending[old]
        _pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "at": now}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return AUTH_URL + "?" + urlencode({
        "client_id": keys.get("GOOGLE_CLIENT_ID"), "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(SCOPES), "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent select_account"})


def finish(state: str, code: str, error: str = "") -> tuple[str, bool]:
    """Google sent the browser back. Returns (the address you signed in with, may the calendar be read)."""
    with _lock:
        pending = _pending.pop(state, None)
    if pending is None or time.monotonic() - pending["at"] > SIGN_IN_MINUTES * 60:
        raise GoogleUnavailable("This sign-in has expired. Start again from Coldout.")
    if error or not code:
        raise GoogleUnavailable("Google sign-in was cancelled. Nothing was changed.")
    try:
        with http() as client:
            answer = client.post(TOKEN_URL, data={
                "client_id": keys.get("GOOGLE_CLIENT_ID"), "client_secret": keys.get("GOOGLE_CLIENT_SECRET"),
                "code": code, "code_verifier": pending["verifier"], "redirect_uri": pending["redirect_uri"],
                "grant_type": "authorization_code"})
            if answer.status_code != 200:
                raise GoogleUnavailable("Google didn't accept the sign-in. Try again.")
            tokens = answer.json()
            granted = set(tokens.get("scope", "").split())
            if not {READ_MAIL, WRITE_DRAFTS} <= granted:  # Google lets people untick single permissions
                raise GoogleUnavailable("Coldout needs both Gmail permissions to work. Sign in again and leave "
                                        "the Gmail boxes ticked.")
            profile = client.get(f"{GMAIL}/profile", headers={"Authorization": f"Bearer {tokens['access_token']}"})
            if profile.status_code != 200:
                raise GoogleUnavailable("Signed in, but Gmail couldn't be opened with this account.")
            address = profile.json()["emailAddress"].lower()
            refresh_token = tokens["refresh_token"]
    except httpx.HTTPError as e:
        raise GoogleUnavailable("Couldn't reach Google. Check your internet connection.") from e
    except (KeyError, ValueError) as e:
        raise GoogleUnavailable("Google's answer was incomplete. Try signing in again.") from e
    with _lock:
        _save_refresh_token(refresh_token)
        _access.update(token=tokens["access_token"], until=time.monotonic() + tokens.get("expires_in", 0) - 60)
    return address, READ_CALENDAR in granted


# ---- Signed-in requests ---------------------------------------------------------------------------

def _access_token(client: httpx.Client, renew: bool = False) -> str:
    with _lock:
        if _access["token"] and not renew and time.monotonic() < _access["until"]:
            return _access["token"]
        refresh_token = _refresh_token()
        if refresh_token is None:
            raise SignInNeeded("You're signed out of Google. Sign in again.")
        answer = client.post(TOKEN_URL, data={
            "client_id": keys.get("GOOGLE_CLIENT_ID"), "client_secret": keys.get("GOOGLE_CLIENT_SECRET"),
            "refresh_token": refresh_token, "grant_type": "refresh_token"})
        if answer.status_code in (400, 401):
            raise SignInNeeded("Google no longer lets Coldout in (access expired or was removed). Sign in again.")
        if answer.status_code != 200:
            raise GoogleUnavailable("Google is having problems. Coldout will try again.")
        tokens = answer.json()
        _access.update(token=tokens["access_token"], until=time.monotonic() + tokens.get("expires_in", 0) - 60)
        return tokens["access_token"]


def _too_fast(answer: httpx.Response) -> bool:
    return answer.status_code == 429 or (answer.status_code == 403 and "ratelimit" in answer.text.lower())


def request(client: httpx.Client, method: str, url: str, pause: float = 1.0, sending: bool = False,
            **kwargs) -> dict:
    """One signed-in request: renews access when needed, and waits and retries when Google asks to slow down."""
    renew = left = False  # left: the request itself is on its way to Google
    try:
        for attempt in range(4):
            left = False
            token = _access_token(client, renew)
            left = True
            answer = client.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            if answer.status_code == 401 and not renew:
                renew = True
                continue
            renew = False
            # A POST that failed halfway may have worked, so only repeat it when Google refused it outright.
            busy = _too_fast(answer) or (answer.status_code >= 500 and method == "GET")
            if busy and attempt < 3:
                time.sleep(pause * 2 ** attempt)
                continue
            break
    except httpx.HTTPError as e:
        if sending and left and not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
            raise MaybeSent("The connection broke while sending. Check your Sent folder in Gmail.") from e
        raise GoogleUnavailable("Couldn't reach Google. Check your internet connection.") from e
    if sending and answer.status_code >= 500:
        raise MaybeSent("Google had a problem while sending. Check your Sent folder in Gmail.")
    if sending and answer.status_code == 400:
        raise RefusedEmail("Gmail doesn't accept this email. Check the address.")
    if answer.status_code == 401:
        raise SignInNeeded("Google no longer lets Coldout in. Sign in again.")
    if answer.status_code == 404:
        return {}
    if answer.status_code >= 400:
        raise GoogleUnavailable(f"Google refused the request (error {answer.status_code}). Coldout will try again.")
    return answer.json() if answer.content else {}
