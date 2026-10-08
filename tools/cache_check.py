"""Check that prompt caching really works: real drafts for made-up contacts in a throwaway in-memory database.

Prints Anthropic's own usage figures per draft (uncached input, cache write, cache read, output, cost).
Run: python tools/cache_check.py      (4 drafts, about 2 cents)
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlmodel import Session, SQLModel  # noqa: E402

from app.db import make_engine  # noqa: E402
from app.models import Contact  # noqa: E402
from app.services import campaigns, contacts, drafting  # noqa: E402
from app.services.contacts import ContactForm  # noqa: E402

EXAMPLES = """Dear Mr Huber,

I'm a master's student at HSG looking at how specialty roasters choose their green coffee suppliers. Your \
work with direct-trade farms in Huila is exactly the kind of experience I hope to learn from.

Would you have 20 minutes for a video call in the next two weeks? I'd send the questions beforehand, and \
I'm happy to share my findings with you once the thesis is done.

Kind regards,
Dany
---
Dear Ms Okafor,

Thank you for your talk at the Zurich Coffee Forum. I'm researching traceability in the coffee value chain \
for my master's thesis at HSG, and your view from the export side would be really valuable.

Could we have a short 15-20 minute call at a time that suits you? A written answer to three questions would \
also help a lot.

Best regards,
Dany"""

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
        brief = {"name": "Cache check", "about_me": "Master's student at HSG researching the green coffee value chain",
                 "the_ask": "A 20-minute video interview", "why_them": "Their first-hand view of sourcing decisions",
                 "language": "English"}
        plain = campaigns.create_campaign(session, brief)
        styled = campaigns.create_campaign(session, {**brief, "name": "Cache check (examples)",
                                                     "example_emails": EXAMPLES})
        print(f"{'run':<26}{'uncached in':>12}{'cache write':>12}{'cache read':>11}{'out':>6}{'cost':>9}")
        for campaign, people, label in ((plain, PEOPLE[:2], "no examples"), (styled, PEOPLE[2:], "with examples")):
            for i, person in enumerate(people, 1):
                enrollment = enroll(session, campaign, person)
                system, user, _ = drafting.build_prompt(session, enrollment)
                result = writer.write(drafting.campaign_model(campaign), system, user)
                total += result.cost_usd
                print(f"{label + ' #' + str(i):<26}{result.input_tokens:>12}{result.cache_write_tokens:>12}"
                      f"{result.cache_read_tokens:>11}{result.output_tokens:>6}{result.cost_usd:>9.4f}")
                if i == 1:
                    time.sleep(1)  # the cache becomes readable once the first response has started
        print(f"\ntotal cost: ${total:.4f}")
        print("\nSample draft (with examples):\n" + result.subject + "\n\n" + result.body)


if __name__ == "__main__":
    main()
