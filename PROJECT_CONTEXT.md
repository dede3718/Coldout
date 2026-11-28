# Coldout — project context

What Coldout is, why it is built the way it is, what went wrong along the way, and what is left.
For running it, see `README.md`; for working rules when changing the code, see `CLAUDE.md`.

---

## 1. The problem and who it's for

**Who:** Dany, a master's student at HSG (University of St. Gallen), doing research interviews with people
along a company's value chain: farmers, cooperatives, traders, roasters, retailers. That means writing
to **a few hundred strangers**, following up with those who don't answer, keeping track of who replied
and getting interviews booked.

**The problem:** spreadsheets plus hand-written emails don't scale.
- Every email has to be personal or it gets ignored, and writing 200 personal emails by hand takes days.
- Keeping a spreadsheet in sync with the mailbox is tedious and error-prone: who was emailed when, who
  replied, who needs a follow-up, whose meeting is booked.
- Replies arrive in several languages and need a decision: yes, no, a question, "talk to my colleague".

**What Coldout is:** a local web app, one person on one Windows PC, that keeps the contacts, the
pipeline and the emails in one place. It is built to be reusable beyond interviews: sales prospecting,
partnerships, any outreach with a pipeline.

**Hard constraints from the start**
- **Coldout never sends email.** It drafts; Dany reviews and presses Send in Outlook.
- **A university Microsoft 365 account.** No IT approval is available, so nothing may require an Azure app
  registration or admin consent.
- **Privacy.** Only emails to and from known contacts are processed; everything else in the mailbox is
  left alone.

---

## 2. Key features

| Area | What it does |
|---|---|
| **Campaigns** | One outreach goal each, with a *brief*: who you are, what you ask, why them, tone, language, model, booking link, example emails. Pipeline templates: **Interview / Sales / Custom**, plus your own saved templates. |
| **Contacts** | Each person exists once; campaigns *enroll* them. CSV import with a column-matching screen (EN/FR/DE header synonyms, `;` or `,`, Excel encodings), duplicate detection, manual add, bulk delete with Undo. |
| **Pipeline** | Stage tabs per campaign; drag a row onto a tab to move it (works with a pen); bulk moves; Undo; per-contact history; a follow-up rule (Contacted → Follow-up due after N days, up to a maximum); "quiet conversation" flags. |
| **Outlook sync** | Reads classic Outlook's Sent Items, Inbox and Calendar. A sent email moves the contact to *Contacted*; a reply moves them to *Replied*; your answer moves them to *Waiting on them*; a booked meeting moves them to *Interview scheduled*, and to *Interview done* once it's over. Out-of-office replies are recognised. Warns when emails are stuck in the Outbox. |
| **Claude drafting** | First emails, follow-ups and replies, written from the brief and the contact's data. Bulk drafting (up to 50 at a time, in the background) and a one-at-a-time review screen (Ctrl+Enter = open in Outlook and go to the next). Example emails with a **1–5 slider** from "copy word for word, fill the [brackets]" to "rewrite freely"; a separate follow-up example. Cost per draft and per campaign is shown. |
| **Opening in Outlook** | First emails open in the *new* Outlook (a `mailto:` link). Follow-ups open as a **real reply to your earlier email** in classic Outlook, so they stay in the same thread. Replies are copied, then pasted into Outlook's own Reply. |
| **Jev (TypeSafe) reply sorting** | For each reply: which language, what they're saying (agrees, a question, "later", a referral, declines, out of office, unclear) and whether they ask not to be contacted. Confident **English** replies move automatically (undoable); everything else goes to **Needs you** with Jev's suggestion. |
| **Needs you** | One inbox for every decision: unsorted replies, emails from people in several campaigns, and referral suggestions ("talk to my colleague X", added with one click). |
| **Settings** | Sender name; Anthropic and TypeSafe keys (stored in `.env`, shown masked, with a free "Test key"); total AI spend. |

---

## 3. Tech stack and architecture

| Layer | Choice |
|---|---|
| Language / runtime | Python 3.13, global install, no virtual environment |
| Web | FastAPI + Uvicorn on `127.0.0.1:8420` |
| Data | SQLite via SQLModel; Alembic migrations, applied automatically at start |
| UI | Jinja2 templates + HTMX 2 + a small vanilla JS file; SortableJS for the stage editor; plain CSS with light and dark themes |
| Outlook | Classic Outlook through COM (`pywin32`) |
| AI | Anthropic Python SDK (`claude-sonnet-5-5` by default; Opus and Haiku selectable per campaign); TypeSafe SDK (`jev-latest`) |
| Tests | pytest + FastAPI TestClient (≈390 tests) |

**Layout**
```
app/
  main.py            app factory: wiring, background sync thread, security middleware
  models.py          all tables
  routes/            HTTP endpoints, thin: campaigns, contacts, drafts, review, inbox, sync, imports
  services/          the logic, testable without HTTP:
    pipeline.py        stage moves, undo, follow-up rule, history
    campaigns.py       campaigns, stages, templates
    contacts.py, importer.py
    outlook.py         COM reader: sent, inbox (contacts only), calendar, compose, reply
    mail_sync.py       turns emails into stage moves; background keeper thread
    calendar_sync.py   turns meetings into stage moves
    drafting.py        prompts (cached brief), Claude call, costs
    draft_jobs.py      bulk drafting in the background
    reply_sorting.py   the Jev questions and the plain-code decision rules
    referrals.py, inbox.py, keys.py, jev.py, settings_store.py, undo.py
  templates/, static/
migrations/          Alembic
tests/               one file per feature
tools/               jev_eval.py, cache_check.py (real-API checks on made-up data), make_logo_png.py
data/  .env          local only, never committed
```

**Data model (normalised).** A `Contact` exists once (unique email) and belongs to a `Company`. A
`Campaign` has `Stage`s. An `Enrollment` links a contact to a campaign and holds where they are in
that campaign. Every move is a `StageChange` (manual, rule, ai, import or sync), which gives history and
Undo. `Message` holds emails (drafts, sent, received). `MailEvent` holds what the sync did with each
email. Then `Meeting`, `Referral`, `Judgment` (Jev's raw answers), `AiCall` (cost log) and
`PipelineTemplate`.

**Stage "jobs".** Built-in stages carry a fixed role (`new`, `contacted`, `follow_up`, `replied`,
`your_turn`, `their_turn`, `agreed`, `meeting`, `meeting_done`, `won`, `lost`). All automation targets
roles, never names, so every template (and every renamed stage) works with the same automation. Stages
you add yourself have no role and only move by hand.

**Dependency injection for anything external.** `create_app(draft_writer=, compose=, compose_reply=,
reply_sorter=, mail_source_factory=)` lets tests and preview servers use fakes for Claude, Jev and
Outlook. No test ever spends money, opens Outlook or reads the real `.env`.

---

## 4. Major decisions and why

| Decision | Why |
|---|---|
| **Local web app, not a desktop or cloud app** | Python is Dany's language; a browser UI is the quickest way to a polished UI; local means the data stays on the PC and no hosting or login is needed. |
| **Classic Outlook via COM, not Microsoft Graph** | Graph needs an Entra app registration with university admin consent, which wasn't available. COM uses the Outlook that's already signed in. The new Outlook has no COM interface, so syncing needs classic Outlook installed. |
| **Exact address matching in plain code, not AI, for sync** | Deterministic, free and explainable. Ambiguous cases (a contact in several campaigns) go to the user instead of a guess. |
| **Drafts only, never send** | Trust and safety: cold emails go out under Dany's name. Every email is reviewed and sent by hand. |
| **New Outlook for first emails, classic Outlook for follow-ups** | Dany uses the new Outlook day to day, and `mailto:` is the only way to hand it a ready-made email. But `mailto:` can't thread, so follow-ups use classic Outlook's real Reply to stay in the same conversation (Dany's choice). Replies use copy + paste into Outlook's own Reply. |
| **Claude for writing, Jev for judging** | Jev returns typed answers with probabilities, fast and very cheap (about $0.00003 a reply), which suits classification. Claude suits writing. |
| **Jev acts only on confident English replies** | Jev is trained mainly on English. Every other language, uncertainty under 80%, or a possible "stop contacting me" waits for Dany. Thresholds live in plain code (`reply_sorting.decide`). |
| **Reply text read for contacts only** | The minimum needed for Jev. Other people's emails are never opened (not even their subject); quoted history is cut off before storing. TypeSafe processes in the US and doesn't train on inputs. |
| **Prompt caching, no Batch API** | The brief and instructions form a cached prefix (~900 tokens, verified: about 35% cheaper per draft in a bulk run). Batch would halve the cost again but delays drafts by minutes to hours; 200 drafts cost about $0.70 either way, so speed won. |
| **Pipeline templates with shared roles** | Coldout shouldn't be interview-only; templates change names and stages while the automation stays the same. |
| **Meetings come from the calendar, not from reading emails** | Calendar data is exact (time, attendee); Jev is weak with dates. Works with any booking tool (Bookings with me, Calendly) because the booking lands in the calendar. |
| **One milestone at a time, then stop for testing** | Dany's rule: test every feature himself before the next one. Decisions are made one question at a time. |
| **Undo instead of confirmations for frequent actions** | Stage moves, removals and bulk deletes are undoable for 10 minutes, which keeps the UI fast without making mistakes permanent. Destructive one-offs still ask first. |

---

## 5. Challenges and how we solved them

**Outlook / Windows**
- **Sent times off by two hours.** Outlook's `SentOn` and `ReceivedTime` are local time labelled UTC, so
  they are reinterpreted as local time. The calendar uses `StartUTC`/`EndUTC`, which are correct.
- **Date filters depend on the Windows language.** `Items.Restrict()` with dates breaks on a fr-CH
  system, so items are sorted newest-first and read until the cutoff. Looking an email up by message ID
  with DASL is language-independent and is used for "reply to my last email".
- **University (Exchange) addresses aren't real emails.** Recipients are resolved to SMTP addresses
  through `PR_SMTP_ADDRESS` / `GetExchangeUser`.
- **Classic Outlook started by Coldout quits, or never sends.** Without a main window it closes when COM
  lets go, and doesn't send its Outbox. Fixed with a background thread that keeps one connection open,
  plus a minimized main window whenever Coldout opens an email. A banner warns about stuck Outbox emails.
- **Deleting your only meeting looked like a failed read.** "Removed from the calendar" is now decided by
  whether the calendar opened, not by whether it contained anything.

**Web app / UI**
- **An outdated running copy caused crashes after updates.** Templates no longer reload live; an
  "updated, please restart" banner appears instead, and `run.py` checks `/healthz` and replaces an
  outdated copy automatically.
- **HTMX inherits `hx-swap` from parent elements**, which silently destroyed the side panel. Containers
  now use `hx-disinherit`, and drawer links set their swap explicitly.
- **Native drag and drop ignored the pen.** Replaced by a custom pointer-based drag; SortableJS uses
  `forceFallback`.
- **Two forms with the same ID** on the review screen could put one contact's text in another contact's
  email. Each button now names its own form.
- **DNS rebinding.** A website could have reached the local app; Coldout now only answers requests
  addressed to `127.0.0.1` / `localhost`.

**Data / logic**
- **Contact counts included deleted people**, and deleting a stage with history crashed. Fixed with
  soft-deleted stages and counts that skip deleted contacts.
- **Alembic autogenerate misses CHECK-constraint changes**; those migrations are written by hand and
  rehearsed on a copy of the real database before every release.
- **A bulk run could overwrite a draft made in the meantime.** Each contact is re-checked right before
  Claude writes.
- **Meetings from before someone joined a campaign** moved them to "done". They're ignored now, the same
  rule as emails.

**AI**
- **Structured output and refusals.** The SDK's `parse()` validates JSON before you can check
  `stop_reason`, so `create()` is used with a JSON schema and refusals and cut-offs are checked first.
- **Was caching really working?** Verified with real calls and Anthropic's own usage figures
  (`tools/cache_check.py`), not assumed.
- **How good is Jev on this task?** Checked on 25 made-up replies plus 4 referral cases
  (`tools/jev_eval.py`): all correct, every non-English reply sent to Dany.

**Testing**
- **An independent review by four parallel reviewers** found bugs the 357 existing tests had missed,
  mostly ordering and race cases (an edit during a bulk run, Undo after a stage deletion). Each fix came
  with a test reproducing it.
- **A flaky test from shared in-memory SQLite and threads.** Tests run bulk jobs one at a time, and a
  separate test runs the real 3-thread version against a database file.

---

## 6. Unfinished and next

**Known bugs not yet fixed (batch 2 of the review)**
- Adding a referral whose email belongs to a deleted contact crashes; a deleted contact's email stays
  blocked when editing another contact.
- An old first email or follow-up draft is still offered as a "Reply draft" after the contact replies,
  and "Draft reply" is offered when Dany has already answered.
- With two planned meetings, the first one ending marks the contact done.
- An older email resolved late (from "Needs you") can move a contact backwards.
- Panel edits can be lost when changing the stage, after a failed save, or during an automatic refresh.
- CSV import merges two people with the same name and company but different emails; Undo restores
  outdated states (later moves are overwritten).
- Smaller ones: rewriting an already-used draft puts it back in the queue; the French "RE :" subject
  prefix isn't recognised; the cost estimate mixes models.

**Known, accepted**
- `test_background_keeps_outlook_open_and_auto_syncs` uses 3-second deadlines and can fail when the PC is
  busy. Test-only; left as is by decision.

**Not yet verified for real**
- A real classic-Outlook reply window for follow-ups (the lookup of the original email is verified,
  read-only).
- A real Claude draft at slider level 1 (template filling) and a real Draft reply.

**Sharing with others**
- `requirements.txt` is missing `pywin32`, which Outlook sync needs on a fresh PC.
- No one-click setup yet: a planned `setup.bat` would install the dependencies and create the Desktop
  shortcut, plus a "Getting started" section in the README.

**Ideas**
- A "do not contact" flag that applies across all campaigns.
- Record when Dany overrules Jev, to tune its thresholds on real replies.
- Separate sliders for the first-email and follow-up examples, if one shared slider proves limiting.
