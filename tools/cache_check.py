"""Check that prompt caching really works: real drafts for made-up contacts in a throwaway in-memory database.

Prints Anthropic's own usage figures per draft (uncached input, cache write, cache read, output, cost).
Run: python tools/cache_check.py      (4 drafts, a few cents)
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlmodel import Session, SQLModel, select  # noqa: E402

from app.db import make_engine  # noqa: E402
from app.models import AiCall, Contact  # noqa: E402
from app.services import campaigns, contacts, drafting  # noqa: E402
from app.services.contacts import ContactForm  # noqa: E402

EMAIL = """Dear [first name],

I'm a researcher looking at how specialty roasters choose their green coffee suppliers. [one sentence \
on why their work matters for this research]

Would you have 20 minutes for a video call in the next two weeks? I'm happy to share my findings with you once the \
report is done.

Kind regards,
Sam"""

PEOPLE = [
    {"first_name": "Lena", "last_name": "Brunner", "email": "lena@example.org", "role": "Head of green coffee buying",
     "company": "Alpine Roasters", "notes": "Buys mostly from Ethiopia and Honduras"},
    {"first_name": "Tomás", "last_name": "Rivera", "email": "tomas@example.org", "role": "Export manager",
     "company": "Cooperativa La Esperanza", "notes": "Cooperative of 400 smallholders"},
    {"first_name": "Aiko", "last_name": "Tanaka", "email": "aiko@example.org", "role": "Quality lead",
     "company": "Kyoto Specialty Imports", "notes": "Cupping and quality control"},
    {"first_name": "Samuel", "last_name": "Mensah", "email": "samuel@example.org", "role": "Sustainability officer",
     "company": "GreenBean Traders", "notes": "Works on EUDR compliance"},
]


def enroll(session, campaign, person):
    clean = ContactForm.from_mapping(person).validate()
    contact = contacts.apply_to_contact(session, Contact(), clean, "overwrite")
    enrollment, _ = contacts.enroll(session, campaign.id, contact)
    session.commit()
    return enrollment


def main():
    load_dotenv(ROOT / ".env")
    writer = drafting.ClaudeWriter()
    if not writer.available():
        sys.exit("No ANTHROPIC_API_KEY in .env")
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    total = 0.0
    with Session(engine) as session:
        brief = {"name": "Cache check", "about_me": "Researcher researching the green coffee value chain",
                 "the_ask": "A 20-minute video interview. Their first-hand view of sourcing matters to us.",
                 "language": "English"}
        plain = campaigns.create_campaign(session, brief)
        own = campaigns.create_campaign(session, {**brief, "name": "Cache check (own email)",
                                                  "subject": "Interview on coffee sourcing", "first_email": EMAIL})
        print(f"{'run':<32}{'uncached in':>12}{'cache write':>12}{'cache read':>11}{'out':>6}{'cost':>9}")
        for campaign, people, label in ((plain, PEOPLE[:2], "email by Claude"), (own, PEOPLE[2:], "own email")):
            for i, person in enumerate(people, 1):
                enrollment = enroll(session, campaign, person)
                draft = drafting.generate_draft(session, enrollment, writer)
                for call in session.exec(select(AiCall).where(AiCall.message_id == draft.id).order_by(AiCall.id)):
                    total += call.cost_usd
                    print(f"{label + ' #' + str(i) + ' ' + call.purpose:<32}{call.input_tokens:>12}"
                          f"{call.cache_write_tokens:>12}{call.cache_read_tokens:>11}{call.output_tokens:>6}"
                          f"{call.cost_usd:>9.4f}")
                if i == 1:
                    time.sleep(1)  # the cache becomes readable once the first response has started
        print(f"\ntotal cost: ${total:.4f}")
        print("\nSample draft (own email):\n" + draft.subject + "\n\n" + draft.body)


if __name__ == "__main__":
    main()
