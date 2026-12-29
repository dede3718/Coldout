"""Sign in with Microsoft: Outlook.com, Hotmail, and Microsoft 365 at work or university.

How it works is in oauth.py; this is what is particular to Microsoft. Many organisations only let people sign in
to apps their IT approved. Those addresses go through the classic Outlook app instead (outlook.py).
"""
from app.services import oauth

GRAPH = "https://graph.microsoft.com/v1.0/me"
LOGIN = "https://login.microsoftonline.com/common/oauth2/v2.0"  # "common": personal, work and university accounts


class MicrosoftAccount(oauth.Account):
    name, mail_name, file_name = "Microsoft", "Outlook", "microsoft_account.bin"
    auth_url, token_url = f"{LOGIN}/authorize", f"{LOGIN}/token"
    # Reading and sending only: Coldout can't change or delete emails, and doesn't see the text of meetings.
    scopes = ("offline_access", "User.Read", "Mail.Read", "Mail.Send", "Calendars.ReadBasic")
    needed, calendar_scope = ("Mail.Read", "Mail.Send"), "Calendars.ReadBasic"
    extra = {"prompt": "select_account"}
    id_key = "MICROSOFT_CLIENT_ID"  # apps on a PC have no secret at Microsoft
    redirect_host = "localhost"     # Microsoft ignores the port only for this name
    refused = ("Microsoft didn't let Coldout in. If it said an administrator has to approve it, your organisation "
               "blocks new apps: use the classic Outlook app instead, in Settings. Nothing was changed.")

    def granted(self, tokens):
        return {scope.rsplit("/", 1)[-1] for scope in super().granted(tokens)}  # sometimes given as full addresses

    def address(self, client, headers):
        person = client.get(GRAPH, headers=headers, params={"$select": "mail,userPrincipalName"})
        if person.status_code != 200:
            raise oauth.ServiceUnavailable("Signed in, but Microsoft didn't say which address this is. Try again.")
        address = person.json().get("mail") or person.json()["userPrincipalName"]
        if "@" not in address:
            raise oauth.ServiceUnavailable("This Microsoft account has no email address.")
        return address


account = MicrosoftAccount()
