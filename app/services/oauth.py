"""Sign in with Google or Microsoft, and signed-in requests to their APIs.

How signing in works (OAuth for installed apps, with PKCE), the same for both:
1. Coldout opens their own sign-in page in your normal browser. Coldout never sees your password.
2. They send the browser back to Coldout on this PC with a one-time code.
3. Coldout exchanges the code for a "refresh token", which it keeps encrypted for your Windows user.

What differs is in google_auth.py and microsoft_auth.py. Which app is asking is identified by the IDs in .env
(one registration for Coldout, not one per user), or by a key of the address's own: a Google "Personal mode" app only
opens the mailbox of the account that made it, so each address then has its own key, kept encrypted with its sign-in.
The key for new sign-ins is put in place by tools/google_key.py.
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

SIGN_IN_MINUTES = 15


class ServiceUnavailable(MailUnavailable):
    """Google or Microsoft can't be reached or refused; the message is shown to the user."""


class SignInNeeded(ServiceUnavailable):
    """Access was revoked or expired: only signing in again helps."""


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


class Account:
    """The sign-in with one company. Subclasses say where its pages are and how to read its answers."""
    name = ""          # "Google"
    mail_name = ""     # what they call the mailbox: "Gmail"
    file_name = ""     # where the encrypted sign-in is kept, next to settings.json
    key_file_name = ""  # where the key for new sign-ins is kept, encrypted too
    auth_url = token_url = ""
    revoke_url = ""    # empty: there is no way to cancel the access from here
    scopes: tuple[str, ...] = ()
    needed: tuple[str, ...] = ()  # Coldout can't work without these
    calendar_scope = ""
    extra: dict[str, str] = {}    # added to the sign-in address
    id_key = secret_key = ""      # names in .env; no secret_key = it isn't used
    redirect_host = "127.0.0.1"
    refused = ""       # said when the person, or their organisation, says no

    def __init__(self):
        self._lock = threading.RLock()
        self._pending: dict[str, dict] = {}   # sign-ins started but not finished: state -> verifier, redirect, time
        self._access = {"token": None, "until": 0.0}
        self._signed_in: dict[str, "Account"] = {}

    def http(self) -> httpx.Client:
        """Tests replace this with a fake."""
        return httpx.Client(timeout=30)

    def configured(self) -> bool:
        return bool(self.saved_key() or keys.get(self.id_key) and (not self.secret_key or keys.get(self.secret_key)))

    def saved_key(self) -> dict | None:
        """The key for new sign-ins, if one was put in place on this PC."""
        return self._read(settings_store.PATH.with_name(self.key_file_name)).get("app") if self.key_file_name else None

    def save_key(self, key: dict) -> None:
        self._write(settings_store.PATH.with_name(self.key_file_name), {"app": key})

    def own_key(self) -> dict | None:
        """The key this address was connected with, if it isn't the one in .env."""
        return self._saved().get("app")

    def _app(self) -> dict:
        if own := self.own_key():
            return own
        app = {"client_id": keys.get(self.id_key)}
        return {**app, "client_secret": keys.get(self.secret_key)} if self.secret_key else app

    def address(self, client: httpx.Client, headers: dict) -> str:
        """The email address that just signed in."""
        raise NotImplementedError

    def not_switched_on(self, answer: httpx.Response, url: str) -> str:
        """What to say if they refused because the app isn't allowed to use this service yet, else ""."""
        return ""

    def granted(self, tokens: dict) -> set[str]:
        return set(tokens.get("scope", "").split())

    def of(self, address: str) -> "Account":
        """The sign-in of one address: several can be signed in at the same time, each with its own file."""
        address = address.strip().lower()
        with self._lock:
            if address not in self._signed_in:
                one = type(self)()
                name = hashlib.sha256(address.encode()).hexdigest()[:16]
                one.file_name = self.file_name.replace(".bin", f"_{name}.bin")
                one.http = lambda: self.http()
                self._signed_in[address] = one
            return self._signed_in[address]

    # ---- The saved sign-in -----------------------------------------------------------------------

    def _token_file(self):
        return settings_store.PATH.with_name(self.file_name)

    def _save_refresh_token(self, token: str, own_key: dict | None = None) -> None:
        self._write(self._token_file(), {"refresh_token": token, **({"app": own_key} if own_key else {})})

    @staticmethod
    def _write(path, content: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        tmp.write_bytes(_encrypt(json.dumps(content).encode()))
        tmp.replace(path)

    def _saved(self) -> dict:
        return self._read(self._token_file())

    @staticmethod
    def _read(path) -> dict:
        try:
            return json.loads(_decrypt(path.read_bytes()))
        except Exception:  # missing, damaged, or copied from another PC
            return {}

    def _refresh_token(self) -> str | None:
        return self._saved().get("refresh_token")

    def _keep_access(self, tokens: dict) -> None:
        self._access.update(token=tokens["access_token"], until=time.monotonic() + tokens.get("expires_in", 0) - 60)

    def forget(self) -> None:
        """Sign out: delete the access here, and ask them to cancel it where that is possible.
        Not with a key of its own: Google would then sign out every app that uses the same project."""
        with self._lock:
            saved = self._saved()
            token = None if saved.get("app") else saved.get("refresh_token")
            self._access.update(token=None, until=0.0)
            self._token_file().unlink(missing_ok=True)
        if token and self.revoke_url:
            try:
                with self.http() as client:
                    client.post(self.revoke_url, data={"token": token})
            except httpx.HTTPError:
                pass  # offline: the local copy is gone, which is what matters here

    # ---- Signing in --------------------------------------------------------------------------------

    def start(self, port: int, path: str, own_key: dict | None = None) -> str:
        """The address of the sign-in page for a new sign-in, which comes back to this port and path.
        own_key: ask with this key instead of the usual one. It is kept with the sign-in."""
        own_key = own_key or self.saved_key()
        if not own_key and not self.configured():
            raise ServiceUnavailable(f"{self.mail_name} sign-in isn't set up in this copy of Coldout yet.")
        redirect_uri = f"http://{self.redirect_host}:{port}{path}"
        now = time.monotonic()
        verifier, state = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
        with self._lock:
            for old in [s for s, p in self._pending.items() if now - p["at"] > SIGN_IN_MINUTES * 60]:
                del self._pending[old]
            self._pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "at": now, "own_key": own_key}
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return self.auth_url + "?" + urlencode({
            "client_id": (own_key or self._app())["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
            "scope": " ".join(self.scopes), "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256", **self.extra})

    def finish(self, state: str, code: str, error: str = "") -> tuple[str, bool]:
        """The browser came back. Returns (the address you signed in with, may the calendar be read)."""
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None or time.monotonic() - pending["at"] > SIGN_IN_MINUTES * 60:
            raise ServiceUnavailable("This sign-in has expired. Start again from Coldout.")
        if error or not code:
            raise ServiceUnavailable(self.refused)
        try:
            with self.http() as client:
                answer = client.post(self.token_url, data={
                    **(pending["own_key"] or self._app()), "code": code, "code_verifier": pending["verifier"],
                    "redirect_uri": pending["redirect_uri"], "grant_type": "authorization_code"})
                if answer.status_code != 200:
                    raise ServiceUnavailable(f"{self.name} didn't accept the sign-in. Try again.")
                tokens = answer.json()
                granted = self.granted(tokens)
                if not set(self.needed) <= granted:  # Google lets people untick single permissions
                    raise ServiceUnavailable(f"Coldout needs both {self.mail_name} permissions to work. Sign in again "
                                             f"and leave the {self.mail_name} boxes ticked.")
                address = self.address(client, {"Authorization": f"Bearer {tokens['access_token']}"}).lower()
                refresh_token = tokens["refresh_token"]
        except httpx.HTTPError as e:
            raise ServiceUnavailable(f"Couldn't reach {self.name}. Check your internet connection.") from e
        except (KeyError, ValueError) as e:
            raise ServiceUnavailable(f"{self.name}'s answer was incomplete. Try signing in again.") from e
        one = self.of(address)
        with one._lock:
            one._save_refresh_token(refresh_token, pending["own_key"])
            one._keep_access(tokens)
        return address, self.calendar_scope in granted

    # ---- Signed-in requests --------------------------------------------------------------------------

    def _access_token(self, client: httpx.Client, renew: bool = False) -> str:
        with self._lock:
            if self._access["token"] and not renew and time.monotonic() < self._access["until"]:
                return self._access["token"]
            refresh_token = self._refresh_token()
            if refresh_token is None:
                raise SignInNeeded(f"You're signed out of {self.mail_name}. Sign in again.")
            answer = client.post(self.token_url, data={
                **self._app(), "refresh_token": refresh_token, "grant_type": "refresh_token"})
            if answer.status_code in (400, 401):
                raise SignInNeeded(f"{self.name} no longer lets Coldout in (access expired or was removed). Sign in again.")
            if answer.status_code != 200:
                raise ServiceUnavailable(f"{self.name} is having problems. Coldout will try again.")
            tokens = answer.json()
            if tokens.get("refresh_token", refresh_token) != refresh_token:  # Microsoft gives a new one each time
                self._save_refresh_token(tokens["refresh_token"], self.own_key())
            self._keep_access(tokens)
            return tokens["access_token"]

    def request(self, client: httpx.Client, method: str, url: str, pause: float = 1.0, sending: bool = False,
                headers: dict | None = None, **kwargs) -> dict:
        """One signed-in request: renews access when needed, and waits and retries when asked to slow down."""
        renew = left = False  # left: the request itself is on its way to them
        try:
            for attempt in range(4):
                left = False
                token = self._access_token(client, renew)
                left = True
                answer = client.request(method, url, headers={**(headers or {}), "Authorization": f"Bearer {token}"}, **kwargs)
                if answer.status_code == 401 and not renew:
                    renew = True
                    continue
                renew = False
                # A POST that failed halfway may have worked, so only repeat it when they refused it outright.
                busy = _too_fast(answer) or (answer.status_code >= 500 and method == "GET")
                if busy and attempt < 3:
                    time.sleep(pause * 2 ** attempt)
                    continue
                break
        except httpx.HTTPError as e:
            if sending and left and not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
                raise MaybeSent(f"The connection broke while sending. Check your Sent folder in {self.mail_name}.") from e
            raise ServiceUnavailable(f"Couldn't reach {self.name}. Check your internet connection.") from e
        if sending and answer.status_code >= 500:
            raise MaybeSent(f"{self.name} had a problem while sending. Check your Sent folder in {self.mail_name}.")
        if sending and answer.status_code == 400:
            raise RefusedEmail(f"{self.mail_name} doesn't accept this email. Check the address.")
        if answer.status_code == 401:
            raise SignInNeeded(f"{self.name} no longer lets Coldout in. Sign in again.")
        if answer.status_code == 404:
            return {}
        if answer.status_code == 403 and (problem := self.not_switched_on(answer, url)):
            raise ServiceUnavailable(problem)
        if answer.status_code >= 400:
            raise ServiceUnavailable(f"{self.name} refused the request (error {answer.status_code}). Coldout will try again.")
        return answer.json() if answer.content else {}


def _too_fast(answer: httpx.Response) -> bool:
    return answer.status_code == 429 or (answer.status_code == 403 and "ratelimit" in answer.text.lower())
