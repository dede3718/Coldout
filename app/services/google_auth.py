"""Sign in with Google. How it works is in oauth.py; this is what is particular to Google."""
from app.services import oauth

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
READ_MAIL = "https://www.googleapis.com/auth/gmail.readonly"
# Drafts, and sending the emails you approved. It can't change or delete other emails.
WRITE_DRAFTS = "https://www.googleapis.com/auth/gmail.compose"
READ_CALENDAR = "https://www.googleapis.com/auth/calendar.events.readonly"


class GoogleAccount(oauth.Account):
    name, mail_name, file_name = "Google", "Gmail", "google_account.bin"
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url = "https://oauth2.googleapis.com/token"
    revoke_url = "https://oauth2.googleapis.com/revoke"
    scopes = (READ_MAIL, WRITE_DRAFTS, READ_CALENDAR)
    needed, calendar_scope = (READ_MAIL, WRITE_DRAFTS), READ_CALENDAR
    extra = {"access_type": "offline", "prompt": "consent select_account"}
    id_key, secret_key = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"
    refused = "Google sign-in was cancelled. Nothing was changed."

    def address(self, client, headers):
        profile = client.get(f"{GMAIL}/profile", headers=headers)
        if profile.status_code != 200:
            raise oauth.ServiceUnavailable("Signed in, but Gmail couldn't be opened with this account.")
        return profile.json()["emailAddress"]


account = GoogleAccount()
