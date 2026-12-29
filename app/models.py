"""Database tables.

People and companies exist once. A Campaign *enrolls* contacts through Enrollment, which holds
everything campaign-specific (stage, follow-ups, priority). See the plan for the reasoning.

Every table has an integer `id` primary key plus created_at / updated_at. Rows that the user can
"delete" are soft-deleted through `archived_at` so nothing is lost by accident.
Times are timezone-aware UTC (SQLModel's UTCDateTime rejects naive datetimes).
"""
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint
from sqlmodel import JSON, Column, Field, SQLModel

from app.config import DEFAULT_MODEL

# Named constraints let Alembic alter SQLite tables reliably later on.
SQLModel.metadata.naming_convention = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

STAGE_KINDS = ("open", "won", "lost")
# Stages with a system role are used by automation (follow-up rule, reply classification).
# They can be renamed and recoloured but not deleted.
SYSTEM_ROLES = ("new", "contacted", "follow_up", "replied", "your_turn", "their_turn", "agreed", "meeting",
                "meeting_done", "won", "lost")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Timestamped(SQLModel):
    created_at: datetime = Field(default_factory=utcnow, nullable=False)
    updated_at: datetime = Field(
        default_factory=utcnow, nullable=False, sa_column_kwargs={"onupdate": utcnow}
    )


class Company(Timestamped, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=200, index=True)
    website: Optional[str] = None
    sector: Optional[str] = None
    extra: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    archived_at: Optional[datetime] = None


class Contact(Timestamped, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    company_id: Optional[int] = Field(default=None, foreign_key="company.id", index=True)
    first_name: str = ""
    last_name: str = ""
    # Unique when present; several contacts may have no email (NULL).
    email: Optional[str] = Field(default=None, unique=True, index=True)
    role: Optional[str] = None
    linkedin: Optional[str] = None
    notes: str = ""
    extra: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    archived_at: Optional[datetime] = None


class Campaign(Timestamped, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=120)
    # What the campaign is about, in your words: context for Claude and Jev. Older campaigns also have about_me,
    # why_them, tone and language; the settings page moves the first two into the_ask.
    about_me: str = ""
    the_ask: str = ""
    why_them: str = ""
    tone: str = "Warm, concise and professional"
    language: str = ""  # emails follow the campaign's own email, or the description
    follow_up_days: int = 5
    max_follow_ups: int = 2
    send_from: str = ""        # the connected address its emails go out from; "" = the default one (mail_sync.py)
    auto_follow_up: bool = False  # send the follow-ups without asking when there was no reply
    model: str = DEFAULT_MODEL
    # The campaign's own emails, stored in the earlier "example emails" columns: see services/email_texts.py.
    example_emails: str = ""     # the first email ("Subject: ..." on its first line), then any style examples
    example_fidelity: int = 4    # 1-3: example_emails starts with the first email; 4-5: style examples only
    follow_up_example: str = ""  # the follow-ups, in order, separated by ---
    booking_link: str = ""    # Bookings / Calendly page offered in replies once someone agrees
    custom_fields: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    archived_at: Optional[datetime] = None


class Stage(Timestamped, table=True):
    __table_args__ = (
        # Lets Enrollment reference (stage id, campaign id) together, see below.
        UniqueConstraint("id", "campaign_id", name="uq_stage_id_campaign"),
        UniqueConstraint("campaign_id", "system_role", name="uq_stage_campaign_role"),
        CheckConstraint("kind IN ('open', 'won', 'lost')", name="kind"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    name: str = Field(max_length=60)
    position: int = 0
    kind: str = "open"
    color: str = "slate"
    system_role: Optional[str] = None
    # Deleted stages are hidden, not erased: stage history (StageChange) still points to them.
    archived_at: Optional[datetime] = None


class Enrollment(Timestamped, table=True):
    __table_args__ = (
        UniqueConstraint("campaign_id", "contact_id", name="uq_enrollment_campaign_contact"),
        # The database itself guarantees a contact's stage belongs to the same campaign.
        ForeignKeyConstraint(
            ["stage_id", "campaign_id"],
            ["stage.id", "stage.campaign_id"],
            name="fk_enrollment_stage_same_campaign",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    contact_id: int = Field(foreign_key="contact.id", index=True)
    stage_id: int = Field(index=True)
    stage_entered_at: datetime = Field(default_factory=utcnow, nullable=False)
    value_chain_role: Optional[str] = None
    priority: Optional[float] = None
    last_contacted_at: Optional[datetime] = None
    follow_up_count: int = 0
    archived_at: Optional[datetime] = None


class StageChange(Timestamped, table=True):
    __table_args__ = (
        CheckConstraint("source IN ('manual', 'rule', 'ai', 'import', 'sync')", name="source"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    enrollment_id: int = Field(foreign_key="enrollment.id", index=True)
    from_stage_id: Optional[int] = Field(default=None, foreign_key="stage.id")
    to_stage_id: int = Field(foreign_key="stage.id")
    source: str = "manual"


class Message(Timestamped, table=True):
    __table_args__ = (
        CheckConstraint("direction IN ('out', 'in')", name="direction"),
        CheckConstraint(
            "status IN ('draft', 'approved', 'sent', 'received')", name="status"
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    enrollment_id: int = Field(foreign_key="enrollment.id", index=True)
    direction: str = "out"
    status: str = "draft"
    subject: str = ""
    body: str = ""
    # Outlook message id once synced; unique so a reply is never imported twice.
    external_id: Optional[str] = Field(default=None, unique=True)
    sent_at: Optional[datetime] = None
    archived_at: Optional[datetime] = None


class Outgoing(Timestamped, table=True):
    """An email you approved in the review, and how far sending it is (see services/sending.py)."""

    __table_args__ = (
        CheckConstraint("status IN ('approved', 'scheduled', 'sending', 'sent', 'held', 'unsure')", name="status"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    message_id: int = Field(foreign_key="message.id", unique=True)  # one email, sent once at most
    enrollment_id: int = Field(foreign_key="enrollment.id", index=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    recipient: str               # the address you approved it for
    sender: str = ""             # your address when you pressed Send
    status: str = "approved"
    auto: bool = False           # a follow-up Coldout sends by itself (see services/auto_follow_ups.py)
    batch: str = ""              # emails sent with the same press of Send
    send_after: Optional[datetime] = None  # end of the undo time
    sent_at: Optional[datetime] = None
    error: str = ""              # why it was held back or stopped, in plain words


class MailEvent(Timestamped, table=True):
    """An Outlook email to (direction "out") or from (direction "in") a known contact, and what the
    sync did with it.

    Only emails involving contacts are stored. Sent emails: metadata only. Replies from contacts also
    keep their new text (body, quoted history removed) so Jev can read it. One row per
    (email, contact), so re-syncing never applies the same email twice.
    """

    __table_args__ = (
        CheckConstraint("direction IN ('out', 'in')", name="direction"),
        CheckConstraint(
            "status IN ('applied', 'needs_review', 'no_action', 'resolved', 'ignored', 'auto_reply')",
            name="status",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    external_id: str = Field(unique=True)  # "<direction>:<internet message id>|<contact id>"
    contact_id: int = Field(foreign_key="contact.id", index=True)
    enrollment_id: Optional[int] = Field(default=None, foreign_key="enrollment.id", index=True)
    direction: str = "out"
    mail_at: datetime  # when it was sent (out) or received (in)
    subject: str = ""
    status: str
    action: str = ""  # what happened, in plain words, shown on the sync page
    candidates: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    body: Optional[str] = None  # replies from contacts only: their new text
    account: str = ""  # the address it was sent from or arrived at; "" = the default one


class Meeting(Timestamped, table=True):
    """A meeting with a contact found in your Outlook calendar (one row per meeting and contact)."""

    __table_args__ = (
        CheckConstraint("status IN ('scheduled', 'done', 'cancelled', 'gone')", name="status"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    external_id: str = Field(unique=True)  # "<GlobalAppointmentID>|<contact id>"
    contact_id: int = Field(foreign_key="contact.id", index=True)
    enrollment_id: Optional[int] = Field(default=None, foreign_key="enrollment.id", index=True)
    start_at: datetime
    end_at: datetime
    subject: str = ""
    account: str = ""  # the connected address whose calendar it was last seen in
    status: str = "scheduled"  # done = it took place; cancelled = cancelled in Outlook; gone = removed from the calendar


class Referral(Timestamped, table=True):
    """Someone a contact suggested you talk to instead ("my colleague X"), waiting for your one-click OK."""

    __table_args__ = (CheckConstraint("status IN ('pending', 'added', 'dismissed')", name="status"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    enrollment_id: int = Field(foreign_key="enrollment.id", index=True)  # who referred you, in which campaign
    message_id: Optional[int] = Field(default=None, foreign_key="message.id")
    email: str
    first_name: str = ""  # guessed from the address, editable after adding
    last_name: str = ""
    status: str = "pending"
    contact_id: Optional[int] = Field(default=None, foreign_key="contact.id")  # set once added


class AiCall(Timestamped, table=True):
    """One paid AI request (e.g. drafting an email): tokens and cost, for the cost meter."""

    id: Optional[int] = Field(default=None, primary_key=True)
    campaign_id: int = Field(foreign_key="campaign.id", index=True)
    enrollment_id: Optional[int] = Field(default=None, foreign_key="enrollment.id", index=True)
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", index=True)
    purpose: str = "draft"  # draft | follow_up | reply | template (Claude) | reply_sort (Jev)
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0  # prompt caching: brief written to the cache (1.25x price)
    cache_read_tokens: int = 0   # ... or read back from it (0.1x price)
    cost_usd: float = 0.0


class PipelineTemplate(Timestamped, table=True):
    """A pipeline you saved from a campaign ("Save as template"), offered when creating campaigns."""
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=60, unique=True)
    # [{"name": ..., "kind": "open|won|lost", "color": ..., "role": system role or null}, ...] in order
    stages: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))


class Judgment(Timestamped, table=True):
    """A raw TypeSafe/Jev answer, stored so it can be reused without paying again."""

    __table_args__ = (
        CheckConstraint(
            "enrollment_id IS NOT NULL OR message_id IS NOT NULL", name="has_subject"
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    enrollment_id: Optional[int] = Field(default=None, foreign_key="enrollment.id", index=True)
    message_id: Optional[int] = Field(default=None, foreign_key="message.id", index=True)
    question_key: str
    answer: str
    probability: Optional[float] = None
    model: str = ""
