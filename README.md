# Coldout

Coldout is a small CRM for cold outreach that runs on your own PC. Import a list of people, let Claude personalise
your email for each of them, send everything with one click, and follow each conversation from the first email to a
booked meeting.

## Features

- **Campaigns.** Each campaign has its own contacts, emails and pipeline. Start from the interview, sales or custom
  stages, or save your own set as a template.
- **CSV import.** Match columns on screen (English, French and German headers are recognised), with duplicate
  detection and a warning for people already contacted in another campaign.
- **Personalised emails.** Write one email per campaign with `[brackets]` where it should be personal. Coldout fills
  in the contact's details, Claude writes the personal parts, and the rest stays word for word. Claude can also write
  the email from a short description.
- **Sending.** Send one draft or all of them, with a minute to undo. Follow-ups and replies stay in the same
  conversation. Automatic follow-ups can be switched on per campaign.
- **Mailbox sync.** Works with Gmail, Outlook and classic Outlook for Windows. Sent emails, replies and calendar
  meetings move contacts to the right stage.
- **Reply sorting.** [Jev](https://typesafe.ai) reads each reply in English, French or German and works out whether
  the person agrees, declines, asks something or refers you to a colleague. Uncertain replies wait for you.

## Try the demo

Install Coldout (below), then double-click `demo.bat`. It opens in your browser with made-up contacts and a temporary
database. The mailbox, Claude and Jev are simulated, so nothing is sent and nothing costs money.

## Installation

Coldout needs Windows and [Python 3.13](https://www.python.org/downloads/) or newer. Tick "Add python.exe to PATH" in
the Python installer.

1. Download this repository and put it in a permanent folder.
2. Double-click `setup.bat`. It installs the dependencies and adds a Coldout shortcut to the Desktop.
3. Open Coldout with the shortcut and go to **Settings**:
   - Enter the name your emails are signed with.
   - Add an [Anthropic API key](https://console.anthropic.com), used to write drafts.
   - Optionally, add a [TypeSafe API key](https://console.typesafe.ai/keys), used to sort replies.
   - Connect an email address (see below).

Coldout syncs and sends only while it is open. `run.bat` starts it in your browser with a console instead of in its
own window.

## Connecting an email address

You can connect several addresses and choose which one each campaign sends from.

### Gmail

Gmail needs a free key from Google, one per address:

1. Signed in with that address, open <https://console.cloud.google.com/auth/overview/personal>.
2. Create a project, choose **Desktop app** and download the JSON file.
3. In the same project, enable the **Gmail API** and the **Google Calendar API**.
4. In the Coldout folder, run `python tools/google_key.py "path to the JSON file"`.
5. In Coldout, choose **Settings → Sign in with Gmail**.

To use one key for several people, create an *External* app instead and put its `GOOGLE_CLIENT_ID` and
`GOOGLE_CLIENT_SECRET` in `.env`.

### Outlook

Outlook.com, Hotmail and Microsoft 365 need an app registration:

1. In <https://entra.microsoft.com>, open **App registrations → New registration**.
2. Choose **Any Entra ID Tenant + Personal Microsoft accounts**.
3. Add a redirect URI of type **Mobile and desktop applications**: `http://localhost/sync/microsoft/done`.
4. Put the application (client) ID in `.env` as `MICROSOFT_CLIENT_ID`, restart Coldout and choose
   **Settings → Sign in with Outlook**.

### Classic Outlook

If an organisation blocks the sign-in, Coldout can use the classic Outlook app where the address is already signed in.
It needs no setup. The new Outlook app doesn't support this.

## Privacy

- Contacts, emails and settings are stored in the `data` folder on your PC. API keys are in `.env`. Neither is part of
  this repository.
- Access to Gmail and Outlook is stored encrypted for your Windows user.
- Coldout only reads the text of emails from contacts in your campaigns.
- Contact details and conversations used for a draft are sent to Anthropic, and replies to sort are sent to TypeSafe.

## Development

Coldout is built with Python, FastAPI, SQLModel on SQLite, Jinja2 and HTMX.

| Folder | Contents |
|---|---|
| `app/routes` | HTTP endpoints |
| `app/services` | Application logic: drafting, sending, mailbox sync, reply sorting |
| `app/templates`, `app/static` | User interface |
| `migrations` | Database migrations (Alembic), applied when Coldout starts |
| `tests` | Test suite, with no network access or real accounts |
| `tools` | Demo, Google key setup and checks against the real APIs |

Run the tests with `python -m pytest`. After changing `app/models.py`, create a migration with
`python -m alembic revision --autogenerate -m "description"` and review the generated file.
