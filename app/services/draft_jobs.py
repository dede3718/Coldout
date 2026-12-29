"""Bulk drafting: Claude writes many drafts in the background while you keep working.

The first draft is written alone so the campaign brief lands in Anthropic's prompt cache; the others then
run a few at a time and read it back at a tenth of the price. Errors that would repeat for every draft
(rejected key, no credit) stop the run at once instead of failing 100 times.
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

from sqlmodel import Session, select

from app.models import Contact, Enrollment, Message, Stage
from app.services import drafting, pipeline
from app.services.contacts import display_name
from app.services.drafting import DraftError, FatalDraftError

MAX_PER_RUN = 100
CONCURRENCY = 3

_jobs: dict[int, "DraftJob"] = {}  # campaign id -> latest run (memory only; a restart forgets progress, not drafts)
_lock = threading.Lock()


@dataclass
class DraftJob:
    campaign_id: int
    enrollment_ids: list[int]
    done: int = 0
    failed: int = 0
    skipped: int = 0  # changed since the run started (got a draft, replied, declined...): left alone
    errors: list[str] = field(default_factory=list)
    stopped: str | None = None  # why the run stopped early
    finished: bool = False
    announced: bool = False     # the "drafts ready" message was shown once

    @property
    def total(self) -> int:
        return len(self.enrollment_ids)

    @property
    def running(self) -> bool:
        return not self.finished


def current(campaign_id: int) -> DraftJob | None:
    return _jobs.get(campaign_id)


def snapshot(campaign_id: int) -> DraftJob | None:
    """The run as it is right now. A page must read it from one copy: if the run ended halfway through building the
    page, it would show the old number of drafts and stop asking for the new one."""
    job = _jobs.get(campaign_id)
    return replace(job) if job is not None else None


def eligible(session: Session, enrollments: list[Enrollment]) -> tuple[list[Enrollment], dict[str, int]]:
    """Who can get a draft now. Skipped: already has a draft, already in a conversation, no email address."""
    keep, skipped = [], {"has a draft": 0, "already replied": 0, "no email address": 0}
    for enrollment in enrollments:
        contact = session.get(Contact, enrollment.contact_id)
        stage = session.get(Stage, enrollment.stage_id)
        if not contact.email:
            skipped["no email address"] += 1
        elif stage.system_role in pipeline.CONVERSATION_ROLES:
            skipped["already replied"] += 1
        elif drafting.current_draft(session, enrollment) is not None:
            skipped["has a draft"] += 1
        else:
            keep.append(enrollment)
    return keep, {k: v for k, v in skipped.items() if v}


def start(engine, campaign_id: int, enrollment_ids: list[int], writer, inline: bool = False,
          concurrency: int = CONCURRENCY) -> DraftJob:
    """inline (tests): run now, one draft after the other. Tests share a single in-memory database
    connection, which can't take writes from several threads; the real file database can."""
    with _lock:
        running = _jobs.get(campaign_id)
        if running is not None and running.running:
            raise DraftError("Claude is still writing the previous batch for this campaign.")
        job = DraftJob(campaign_id, list(enrollment_ids))
        _jobs[campaign_id] = job
    if inline:
        _run(engine, job, writer, 1)
    else:
        threading.Thread(target=_run, args=(engine, job, writer, concurrency), name=f"drafts-{campaign_id}",
                         daemon=True).start()
    return job


def _run(engine, job: DraftJob, writer, concurrency: int) -> None:
    try:
        ids = job.enrollment_ids
        if ids:
            _one(engine, job, writer, ids[0])  # warms the cache for the rest
        if len(ids) > 1 and not job.stopped:
            if concurrency <= 1:
                for i in ids[1:]:
                    _one(engine, job, writer, i)
            else:
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    list(pool.map(lambda i: _one(engine, job, writer, i), ids[1:]))
    finally:
        job.finished = True


def _one(engine, job: DraftJob, writer, enrollment_id: int) -> None:
    if job.stopped:
        return
    with Session(engine) as session:
        enrollment = session.get(Enrollment, enrollment_id)
        name = display_name(session.get(Contact, enrollment.contact_id)) if enrollment else "?"
        try:
            if enrollment is None or enrollment.archived_at is not None:
                raise DraftError("no longer in the campaign")
            # Things change during a long run: you may have written or sent a draft for them, or they replied.
            if not eligible(session, [enrollment])[0]:
                with _lock:
                    job.skipped += 1
                return
            drafting.generate_draft(session, enrollment, writer)
            with _lock:
                job.done += 1
        except FatalDraftError as e:
            with _lock:
                job.failed += 1
                job.stopped = str(e)
        except Exception as e:  # one bad draft must not stop the others
            session.rollback()
            with _lock:
                job.failed += 1
                job.errors.append(f"{name}: {e}")


def drafts_to_review(session: Session, campaign_id: int) -> list[Message]:
    """Unreviewed drafts in this campaign that still fit, oldest first (the review queue)."""
    rows = session.exec(
        select(Message, Enrollment).join(Enrollment, Enrollment.id == Message.enrollment_id)
        .join(Contact, Contact.id == Enrollment.contact_id)
        .where(Enrollment.campaign_id == campaign_id, Enrollment.archived_at.is_(None),
               Contact.archived_at.is_(None), Message.direction == "out", Message.status == "draft",
               Message.archived_at.is_(None))
        .order_by(Message.id)
    ).all()
    return [m for m, enrollment in rows if drafting.draft_fits(session, enrollment, m)]
