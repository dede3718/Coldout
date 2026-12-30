"""Sign in with Google. How it works is in oauth.py; this is what is particular to Google."""
import json

from app.services import oauth

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
READ_MAIL = "https://www.googleapis.com/auth/gmail.readonly"
# Drafts, and sending the emails you approved. It can't change or delete other emails.
WRITE_DRAFTS = "https://www.googleapis.com/auth/gmail.compose"
READ_CALENDAR = "https://www.googleapis.com/auth/calendar.events.readonly"


def read_key_file(content: bytes) -> dict:
    """The key in the file from Google's "Download JSON" button."""
    try:
        data = json.loads(content.decode("utf-8-sig"))
        if "web" in data:
            raise oauth.ServiceUnavailable("This key was made for a website. Make a new one and choose “Desktop app”.")
        key = {name: data["installed"][name] for name in ("client_id", "client_secret")}
        if not all(isinstance(value, str) and value for value in key.values()):
            raise ValueError
        return key
    except (ValueError, KeyError, TypeError, AttributeError):
        raise oauth.ServiceUnavailable("This isn't Google's key file. It is the .json file from the “Download JSON” "
                                       "button, and its name starts with client_secret.") from None


class GoogleAccount(oauth.Account):
    name, mail_name, file_name = "Google", "Gmail", "google_account.bin"
    key_file_name = "google_key.bin"
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url = "https://oauth2.googleapis.com/token"
    revoke_url = "https://oauth2.googleapis.com/revoke"
    scopes = (READ_MAIL, WRITE_DRAFTS, READ_CALENDAR)
    needed, calendar_scope = (READ_MAIL, WRITE_DRAFTS), READ_CALENDAR
    extra = {"access_type": "offline", "prompt": "consent select_account"}
    id_key, secret_key = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"
    refused = "Gmail sign-in was cancelled. Nothing was changed."

    def not_switched_on(self, answer, url):
        if answer.status_code != 403 or not any(w in answer.text for w in ("accessNotConfigured", "SERVICE_DISABLED")):
            return ""
        api = "Gmail API" if url.startswith(GMAIL) else "Google Calendar API"
        return (f"The {api} isn't switched on for this key yet. Switch it on in the key's project at "
                "console.cloud.google.com, wait a minute and try again.")

    def address(self, client, headers):
        profile = client.get(f"{GMAIL}/profile", headers=headers)
        if problem := self.not_switched_on(profile, GMAIL):
            raise oauth.ServiceUnavailable(problem)
        if profile.status_code != 200:
            raise oauth.ServiceUnavailable("Signed in, but Gmail couldn't be opened with this account.")
        return profile.json()["emailAddress"]


account = GoogleAccount()
