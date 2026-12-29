"""A pretend Google (sign-in, Gmail, Calendar) that answers Coldout's requests without any network."""
import base64
import email
import hashlib
import json
import re
from urllib.parse import parse_qs, urlparse

import httpx

from app.services import google_auth


def b64(text: str | bytes) -> str:
    raw = text.encode() if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def gmail_message(id, at, sender="", to="", subject="", text=None, html=None, labels=("INBOX",), extra=None):
    headers = {"From": sender, "To": to, "Subject": subject, "Message-ID": f"<{id}@mail>", **(extra or {})}
    parts = [{"mimeType": f"text/{kind}", "headers": [{"name": "Content-Type", "value": f"text/{kind}; charset=UTF-8"}],
              "body": {"data": b64(content)}} for kind, content in (("plain", text), ("html", html)) if content]
    return {"id": id, "threadId": f"t-{id}", "labelIds": list(labels), "internalDate": str(int(at.timestamp() * 1000)),
            "payload": {"mimeType": "multipart/alternative", "parts": parts,
                        "headers": [{"name": k, "value": v} for k, v in headers.items() if v]}}


class FakeGoogle:
    def __init__(self, address="sam@gmail.example"):
        self.address = address
        self.messages, self.events, self.drafts = [], [], []
        self.scopes = " ".join(google_auth.account.scopes)
        self.revoked = False          # access removed in the Google account
        self.answers = []             # status codes to give first, e.g. [429, 500]
        self.requests: list[httpx.Request] = []
        self.challenge = None
        self.valid_access = None
        self.issued = 0

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def sign_in(self, url: str) -> dict:
        """The person agrees on Google's page. Returns what Google passes back to Coldout."""
        asked = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        self.challenge, self.asked = asked["code_challenge"], asked
        return {"state": asked["state"], "code": "one-time-code"}

    def _new_access(self) -> str:
        self.issued += 1
        self.valid_access = f"access-{self.issued}"
        return self.valid_access

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, path = request.url, request.url.path
        if str(url).startswith(google_auth.account.revoke_url):
            self.revoked = True
            return httpx.Response(200)
        if str(url) == google_auth.account.token_url:
            return self._token({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        if self.answers:
            return httpx.Response(self.answers.pop(0), json={"error": {}})
        if self.revoked or request.headers.get("authorization") != f"Bearer {self.valid_access}":
            return httpx.Response(401, json={})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": self.address})
        if path.endswith("/drafts") and request.method == "POST":
            self.drafts.append(json.loads(request.content)["message"])
            return httpx.Response(200, json={"id": "draft1"})
        if path.endswith("/messages"):
            found = [m for m in self.messages if self._matches(m, url.params["q"])]
            start = int(url.params.get("pageToken", 0))  # two per page, to exercise paging
            page = {"messages": [{"id": m["id"], "threadId": m["threadId"]} for m in found[start:start + 2]]}
            if start + 2 < len(found):
                page["nextPageToken"] = str(start + 2)
            return httpx.Response(200, json=page if page["messages"] else {})
        if "/messages/" in path:
            message = next((m for m in self.messages if m["id"] == path.rsplit("/", 1)[1]), None)
            return httpx.Response(200, json=message) if message else httpx.Response(404, json={})
        if path.endswith("/events"):
            return httpx.Response(200, json={"items": [{k: v for k, v in e.items() if k != "summary"} for e in self.events]})
        if "/events/" in path:
            event = next(e for e in self.events if e["id"] == path.rsplit("/", 1)[1])
            return httpx.Response(200, json={"summary": event["summary"]})
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    def _token(self, form: dict) -> httpx.Response:
        if form["grant_type"] == "authorization_code":
            digest = b64(hashlib.sha256(form["code_verifier"].encode()).digest())
            if form["code"] != "one-time-code" or digest != self.challenge:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": self._new_access(), "refresh_token": "refresh-secret",
                                             "expires_in": 3600, "scope": self.scopes})
        if self.revoked or form["refresh_token"] != "refresh-secret":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": self._new_access(), "expires_in": 3600})

    @staticmethod
    def _matches(message: dict, query: str) -> bool:
        headers = {h["name"]: h["value"] for h in message["payload"]["headers"]}
        if wanted := re.search(r"rfc822msgid:(\S+)", query):
            return headers["Message-ID"].strip("<>") == wanted.group(1)
        if int(message["internalDate"]) / 1000 < int(re.search(r"after:(\d+)", query).group(1)):
            return False
        if query.startswith("in:sent"):
            return "SENT" in message["labelIds"]
        if "SENT" in message["labelIds"] or "SPAM" in message["labelIds"]:
            return False
        # Like Gmail, looser than an exact match: part of the address is enough.
        return any(a.split("@")[1] in headers.get("From", "") for a in re.findall(r"from:([^\s)]+)", query))


def draft_email(message: dict):
    return email.message_from_bytes(base64.urlsafe_b64decode(message["raw"]))
