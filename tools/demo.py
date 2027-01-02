"""Coldout with made-up people, to try it or show it. Run: python tools/demo.py  (opens http://127.0.0.1:8431)

Nothing in here is real: the database and settings are new files in a temporary folder on every start, and the
mailbox, the sending, Claude and Jev are stand-ins. It never opens Outlook, never sends and never costs anything.
"""
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for module in ("win32com", "win32com.client", "pythoncom"):
    sys.modules[module] = None  # the demo can never reach the real Outlook
FOLDER = Path(tempfile.mkdtemp(prefix="coldout-demo-"))
PORT = 8431
for part in ("app", "migrations"):  # its own copy of the code, so changes made meanwhile don't show up half-finished
    shutil.copytree(ROOT / part, FOLDER / part, ignore=shutil.ignore_patterns("__pycache__"))
shutil.copy(ROOT / "alembic.ini", FOLDER)
sys.path.insert(0, str(FOLDER))
os.environ["COLDOUT_DB_URL"] = f"sqlite:///{(FOLDER / 'demo.db').as_posix()}"
os.environ["COLDOUT_SETTINGS_FILE"] = str(FOLDER / "settings.json")

from app import config  # noqa: E402  (it loads .env, so the pretend keys come after it)
from app.services import keys  # noqa: E402

keys.ENV_FILE = config.ENV_FILE = FOLDER / ".env"
for name in ("ANTHROPIC_API_KEY", "TYPESAFE_API_KEY"):
    os.environ[name] = "demo-key-not-a-real-one"
for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_ID"):
    os.environ[name] = "demo"

import uvicorn  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app.db import make_engine, run_migrations  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Campaign, Contact, Enrollment, Judgment, MailEvent, Meeting, Message, Referral, utcnow  # noqa: E402
from app.services import campaigns, contacts, drafting, email_texts, mail_sync, pipeline, referrals  # noqa: E402
from app.services.contacts import ContactForm  # noqa: E402
from app.services.drafting import DraftResult  # noqa: E402
from app.services.mailbox import SIGN_INS  # noqa: E402
from app.services.outlook import SentEmail  # noqa: E402

ADDRESS = "alex.martin@studio.example"
SECOND = "alex.martin@gmail.example"
ROLES = ["new", "contacted", "follow_up", "replied", "your_turn", "their_turn", "agreed", "meeting", "won", "lost"]
# name | role | company | step (index in ROLES) | days since the last email | what they wrote
COFFEE = """
Ximena López|General manager|Kirinyaga Farmers Union|0||
Tomás Rivera|President|Alto Sierra Cooperative|0||
Hanna Lindqvist|Sustainability lead|Nordlys Roasters|0||
Wanjiru Kamau|Agronomist|Nyeri Washing Station|0||
David Aebi|Importer|Aebi & Sons Green Coffee|0||
Beatriz Nunes|Export coordinator|Porto Verde Exports|0||
Luc Perrin|Founder|Atelier Torréfaction|0||
Mila Petrović|Café owner|Kaffeehaus Copán|0||
Elias Brandt|Logistics manager|Port Rhône Storage|0||
Nadia Haddad|Certification officer|Fair Origin Label|0||
Alessandro Bianchi|Purchasing director|Engadin Grossiste|1|4|
Lena Brunner|Buyer|Säntis Kaffee|1|2|
Fernanda Santos|Member relations|Tamarindo Farmers Union|1|4|
Jonas Frei|Trader|Limmat Commodities|1|1|
Oskar Nowak|Head of quality|Bern Kaffeelager|1|3|
Amina Yusuf|Field officer|Sidama Growers|1|2|
Paul Girard|Buyer|Marché du Léman|1|1|
Grace Brown|Head roaster|Rösterei Saane|2|1|
Mariana Oliveira|Sales director|Goldleaf Green Traders|2|2|
Peter Achieng|Station manager|Nyeri Washing Station|1|7|
Yuki Tanaka|Green buyer|Hoshi Coffee|1|6|
Femke de Vries|Head of sourcing|Valais Coffee Importers|3|0|Happy to help. Before I say yes, who else are you talking to, and will the report name our company?
Samuel Keller|Founder|Rösterei Rheintal|6|1|Sounds interesting, count me in. The second week of January is quiet for us, so pick a day.
Aylin Demir|Export manager|Huila Direct|4|1|Bonjour, je suis en congé cette semaine. Pouvez-vous me réécrire en janvier ?
Marc Dubois|Category manager|Marché du Léman|9|2|I am not the right person for this. Try Léa, she runs our coffee range.
Giulia Colombo|Coffee buyer|Épicerie Gruyère|4|2|Which period are you looking at? We changed suppliers in 2024.
Clara Fontana|Owner|Bar Centrale Lugano|4|3|Can you tell me what you want to know about prices?
Henrik Olsen|Roaster|Fjord Kaffe|4|3|Thanks. Is this for a university or for a company?
Rafael Souza|Quality control lead|Tamarindo Farmers Union|6|1|Yes, I can do it after the harvest meeting. Send me some times.
Florian Meier|Barista trainer|Kaffeehaus Copán|7|3|Yes, gladly. I booked Thursday 14 January at 10:00.
Inês Duarte|Green coffee buyer|Atlântico Trading|7|6|Friday 15 January at 14:30 works for me.
Noé Rochat|Logistics lead|Port Rhône Storage|8|12|Thank you for the good conversation. I am curious to read the report.
Sofia Marin|Roaster|Atelier Torréfaction|8|15|Good questions, I enjoyed it.
Ruth Zbinden|Office manager|Säntis Kaffee|9|10|Thanks, but we do not take part in interviews.
""".strip()
BAKERIES = """
Sven Lüthi|Owner|Bäckerei Lüthi|0||
Rahel Moser|Manager|Brotkorb Wiedikon|1|3|
Dario Conti|Owner|Panificio Conti|1|2|
Ivana Kos|Head baker|Mehl & Salz|2|7|
Beat Schmid|Owner|Schmid Backstube|3|0|Could you send me two examples of what you have done before?
Laura Wyss|Manager|Kornhaus Bäckerei|5|2|Fine for me. I will ask my partner and come back to you.
Timo Graf|Owner|Graf & Töchter|8|20|It was good to meet you.
""".strip()
FIRST = """Dear [first name],

I work for a small research group, and our next report follows coffee from farm to cup. [one sentence on why their work matters here]

Would you have 30 minutes for a video interview in January? I will not ask about confidential prices, and you will receive the finished report.

Kind regards,
Alex Martin"""
FOLLOW = """Dear [first name],

I wrote to you last week about a short interview for my report on the coffee value chain. If a call is too much, I can also send you four questions by email.

Kind regards,
Alex Martin"""
# How Jev read a reply: language, what they say
READ = {"Femke de Vries": ("english", "question"), "Aylin Demir": ("french", "later"), "Samuel Keller": ("english", "agrees"),
        "Marc Dubois": ("english", "referral"), "Beat Schmid": ("english", "question")}


def slug(text):
    import unicodedata
    plain = unicodedata.normalize("NFD", text.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]+", "-", plain).strip("-")


class Claude:
    """Writes the same kind of sentences Claude does, after a short pause."""

    def available(self):
        return True

    def write(self, model, system, user):
        """A campaign's own emails (reused for all its contacts), or an answer to someone's reply."""
        time.sleep(1)
        if "Write the first email of this campaign" in user:
            return DraftResult("A short question", "Dear [first name] [last name],\n\nI am getting in touch about your work at "
                               "[company]. [one sentence on why their work matters here]\n\nWould you have 20 minutes for a call in "
                               "the next two weeks? If it isn't a good time, a short no is fine.\n\nKind regards,\nAlex Martin",
                               model, 0, 0)
        if "Write follow-up number" in user:
            return DraftResult("", "Dear [first name] [last name],\n\nI wanted to come back to my last email. Written answers work "
                               "just as well if a call is too much.\n\nKind regards,\nAlex Martin", model, 0, 0)
        if "wrote the email below" in user:  # an email written to one person, to reuse for many
            subject, body = self._parts(user)
            greeting, _, rest = body.partition("\n")
            word = re.match(r"\W*(\w+)", greeting)
            return DraftResult(subject, f"{word[1] if word else 'Dear'} [first name] [last name],\n\n"
                               f"[one sentence on why their work matters here]\n\n{rest.strip()}", model, 0, 0)
        if "Return the complete email" in user:  # "Rewrite": can't follow the instruction, so the email stays as it is
            subject, body = self._parts(user.split("\n\nTasks:\n")[0].split("\n\nReturn the complete email")[0])
            parts = self.fill(model, system, user).parts
            return DraftResult(subject, re.sub(r"\u27e6(\d+)\u27e7", lambda m: parts.get(int(m[1]), ""), body), model, 0, 0)
        return DraftResult("Re: Interview for a report on coffee",
                           "Dear reader,\n\nThank you for your answer. I am speaking with about 25 people along the chain, "
                           "and no company is named without its consent.\n\nKind regards,\nAlex Martin", model, 0, 0)

    @staticmethod
    def _parts(prompt):
        """The subject and the body of the email a prompt ends with."""
        text = prompt.rsplit("The email:\n", 1)[1].strip()
        first, _, rest = text.partition("\n")
        return (first[8:].strip(), rest.strip()) if first.startswith("Subject:") else ("", text)

    def fill(self, model, system, user):
        time.sleep(1)
        tasks = [int(n) for n in re.findall(r"^\u27e6(\d+)\u27e7 ", user.split("Tasks:\n", 1)[-1], re.M)]
        role = re.search(r"(?i)role\W+([^\"\n,]+)", user)
        role = role[1].strip().lower() if role else "part of the team"
        return DraftResult("", "", model, 0, 0, parts={n: f"As {role}, you see a part of that chain I know too little about." for n in tasks})


class Jev:
    def available(self):
        return False


class Mailbox:
    """A mailbox that only knows what the demo "sent"."""
    sent = {}  # address -> emails

    def __init__(self, address=None):
        self.address = address or ADDRESS

    def __call__(self, address=None):
        return Mailbox(address)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def close(self):
        pass

    def accounts(self):
        return [self.address]

    def sent_since(self, since):
        return [e for e in self.sent.get(self.address, []) if e.sent_at >= since]

    def received_since(self, since, known_senders=None, read_text=False):
        return []


def pretend_sign_in(account, provider):
    """Signing in works without Google or Microsoft: it always connects the made-up address."""
    account.start = lambda port, path, own_key=None: f"http://127.0.0.1:{PORT}/sync/{provider}/done"
    account.finish = lambda state, code, error="": (ADDRESS, True)
    account.forget = lambda: None


def pretend_browser(url):
    """What the sign-in page would do: come back to Coldout a moment later. No other address is ever opened."""
    if url.startswith(f"http://127.0.0.1:{PORT}/sync/"):
        threading.Timer(1.5, lambda: urllib.request.urlopen(url, timeout=10).close()).start()


def pretend_to_send(email):
    box = Mailbox.sent.setdefault(email.sender or ADDRESS, [])
    box.append(SentEmail(f"demo-{len(box)}-{email.sender}-{email.to}", utcnow(), email.subject, [email.to]))


def fill(session, name, ask, about, people, subject, first, follow, language="English"):
    campaign = campaigns.create_campaign(session, {"name": name, "the_ask": ask, "about_me": about, "language": language}, "interview")
    form = campaigns.CampaignForm.from_campaign(campaign)
    form.subject, form.first_email, form.follow_ups = subject, first, follow
    campaigns.update_campaign(session, campaign, form.validate())
    now = utcnow()
    for line in people.splitlines():
        who, role, company, step, days, says = line.split("|")
        given, _, family = who.partition(" ")
        clean = ContactForm.from_mapping({"first_name": given, "last_name": family, "company": company, "role": role,
                                          "email": f"{slug(given)}.{slug(family)}@{slug(company)}.example"}).validate()
        contact = contacts.apply_to_contact(session, Contact(), clean, "overwrite")
        enrollment, _new = contacts.enroll(session, campaign.id, contact)
        session.commit()
        if not int(step):
            continue
        at = now - timedelta(days=int(days or 0), hours=3)
        wrote = at - timedelta(days=4 if says else 6 if step == "2" else 0)
        enrollment.created_at = wrote - timedelta(days=2)
        session.add(Message(enrollment_id=enrollment.id, direction="out", status="sent", subject=subject,
                            body=first.replace("[first name]", given).split("[one")[0].strip(), sent_at=wrote,
                            external_id=f"out:{enrollment.id}|e{enrollment.id}"))
        pipeline.move_enrollments(session, [enrollment], pipeline.role_stage(session, campaign.id, "contacted").id,
                                  source="sync", now=wrote)
        if says:
            reply = Message(enrollment_id=enrollment.id, direction="in", status="received", subject=f"Re: {subject}",
                            body=says, sent_at=at, external_id=f"in:{enrollment.id}|e{enrollment.id}")
            session.add(reply)
            session.flush()
            if who in READ:
                for key, answer, p in (("reply_language", READ[who][0], .97), ("reply_outcome", READ[who][1], .71 if step == "3" else .95),
                                       ("reply_stop", "no", .02)):
                    session.add(Judgment(message_id=reply.id, question_key=key, answer=answer, probability=p, model="jev"))
            if who == "Marc Dubois":
                referral = Referral(enrollment_id=enrollment.id, message_id=reply.id, first_name="L\u00e9a", email="")
                session.add(referral)
                session.flush()
                referrals.add_contact(session, referral, source="ai", commit=False)
        if step == "2":
            session.add(Message(enrollment_id=enrollment.id, direction="out", status="sent", subject=f"Re: {subject}",
                                body=follow.replace("[first name]", given), sent_at=at, external_id=f"out:f{enrollment.id}|e{enrollment.id}"))
        if int(step) > 1:
            target = pipeline.role_stage(session, campaign.id, ROLES[int(step)])
            if target is not None:
                pipeline.move_enrollments(session, [enrollment], target.id, source="sync", now=at)
        if ROLES[int(step)] == "meeting":
            start = (now + timedelta(days=9 + int(days))).replace(hour=9, minute=0, second=0, microsecond=0)
            session.add(Meeting(external_id=f"m{enrollment.id}|{contact.id}", contact_id=contact.id, enrollment_id=enrollment.id,
                                start_at=start, end_at=start + timedelta(minutes=30), subject="Interview"))
        session.commit()
    return campaign


def main():
    engine = make_engine(config.DB_URL)
    run_migrations(config.DB_URL)
    with Session(engine) as session:
        drafting.save_profile({"sender_name": "Alex Martin"})
        fill(session, "Bakery websites", "A 15-minute call about a simple website with online orders.", "Web designer in Z\u00fcrich.",
             BAKERIES, "A website for your bakery", FIRST, FOLLOW, "German")
        coffee = fill(session, "Coffee value chain", "A 30-minute video interview about how you buy, move or roast coffee. "
                      "Your experience is central to the report, and you receive a copy.",
                      "Researcher at a small research group, writing a report on the coffee value chain.",
                      COFFEE, "Interview for a report on coffee", FIRST, FOLLOW)
        writer = Claude()
        writer_sleep, time.sleep = time.sleep, lambda _s: None
        new = pipeline.role_stage(session, coffee.id, "new").id
        for enrollment in session.exec(select(Enrollment).where(Enrollment.stage_id == new).order_by(Enrollment.id).limit(5)).all():
            drafting.generate_draft(session, enrollment, writer)
        time.sleep = writer_sleep
    mail_sync.save_settings({"enabled": True, "provider": "outlook", "address": ADDRESS, "accounts": [ADDRESS],
                             "last_sync": utcnow().isoformat()})
    with Session(engine) as session:
        mail_sync.use_account(session, "google", SECOND)
        session.get(Campaign, 1).send_from = SECOND
        for message in session.exec(select(Message).where(Message.external_id.is_not(None))).all():
            enrollment = session.get(Enrollment, message.enrollment_id)  # each conversation is on its campaign's address
            session.add(MailEvent(external_id=f"{message.external_id.split('|')[0]}|{enrollment.contact_id}",
                                  contact_id=enrollment.contact_id, enrollment_id=enrollment.id, direction=message.direction,
                                  mail_at=message.sent_at, subject=message.subject, status="applied",
                                  account=SECOND if enrollment.campaign_id == 1 else ADDRESS))
        session.commit()
    for provider, account in SIGN_INS.items():
        pretend_sign_in(account, provider)
    app = create_app(engine, migrate=False, background=True, mail_source_factory=Mailbox(), draft_writer=Claude(),
                     reply_sorter=Jev(), compose=lambda *a: None, compose_reply=lambda *a: True,
                     open_link=pretend_browser, send_email=pretend_to_send)
    if "--no-browser" not in sys.argv:
        threading.Timer(1.5, webbrowser.open, [f"http://127.0.0.1:{PORT}"]).start()
    print(f"Coldout with made-up people: http://127.0.0.1:{PORT}   (close this window to stop it)")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
