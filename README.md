# Coldout

A small local CRM for cold outreach: campaigns, contacts, a stage pipeline (tabs per stage, drag a
contact onto a tab to move it), AI-drafted emails (Claude) and reply sorting (TypeSafe / Jev).
For the background, design decisions and what's next, see `PROJECT_CONTEXT.md`.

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
