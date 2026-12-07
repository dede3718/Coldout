# Coldout

A small local CRM for cold outreach: campaigns, contacts, a stage pipeline (tabs per stage, drag a
contact onto a tab to move it), AI-drafted emails (Claude) and reply sorting (TypeSafe / Jev).
For the background, design decisions and what's next, see `PROJECT_CONTEXT.md`.

## Getting started (new PC)
You need **Windows** and **Python 3.13** (from python.org; on the installer's first screen tick
"Add python.exe to PATH").

1. Unzip the Coldout folder somewhere permanent, e.g. `C:\Coldout`.
2. Double-click **`setup.bat`**. It installs the libraries Coldout uses and puts a **Coldout**
   shortcut on your Desktop. Run it again after an update.
3. Start Coldout with the shortcut. It opens in your browser and starts empty: your data stays on
   your PC, in the `data` folder.
4. In **Settings**, add your name and your keys:
   - **Anthropic API key** (Claude writes the drafts): create one at console.anthropic.com and add a
     few dollars of credit. A draft costs about half a cent.
   - **TypeSafe API key** (optional, Jev sorts replies): console.typesafe.ai/keys.
5. Optional, for automatic tracking: **classic Outlook** with your mailbox, then **Outlook sync** →
   *Connect to Outlook*. Without it everything else works; "Open in Outlook" uses your default mail
   app.

Coldout never sends email: it drafts, and you send from Outlook.

## Run
Double-click `run.bat` (or the Desktop shortcut). It opens http://127.0.0.1:8420.
Close the console window to stop the app. Data lives in `data/coldout.db`.

## Tests
```
python -m pytest
```

## Changing the database schema
1. Edit `app/models.py`.
2. `python -m alembic revision --autogenerate -m "what changed"`, then read the generated file.
3. The app applies pending migrations automatically on start. `tests/test_migrations.py` fails
   if the models and migrations drift apart.
