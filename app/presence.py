"""Knows whether a Coldout page is still open, so the app can stop when its window is closed.

Every page holds one connection to /presence for as long as it is open. That is exact: unlike a page that
reports in on a timer, it isn't slowed down by the browser when the window is minimized.
"""
import asyncio
import time

from app.services import draft_jobs, mail_sync

FIRST_PAGE_SECONDS = 120  # the browser can be slow to open right after the PC starts
CLOSED_SECONDS = 10       # moving to another page also closes the connection for a moment

also_busy = None  # set by the app: are emails you told it to send still going out?

_pages = 0
_idle = 0          # seconds in a row without a page
_seen_page = False


async def hold():
    """The body of /presence: runs until the page goes away."""
    global _pages, _seen_page
    _pages += 1
    _seen_page = True
    told = mail_sync.news()
    try:
        yield ": open\n\n"
        while True:
            for _ in range(5):
                await asyncio.sleep(1)
                now = mail_sync.news()
                for kind in [k for k in now if now[k] != told[k]]:  # new emails, or another address
                    yield f"event: {kind}\ndata: \n\n"
                told = now
            yield ": open\n\n"
    finally:
        _pages -= 1


def expect_page() -> None:
    """A new window is about to open: allow it the full time to load."""
    global _idle, _seen_page
    _idle, _seen_page = 0, False


def busy() -> bool:
    """Work that must not be cut off: Claude writing drafts, an email sync, or emails going out."""
    return mail_sync.is_running() or any(job.running for job in list(draft_jobs._jobs.values())) \
        or bool(also_busy and also_busy())


def closed_after_one_more_second() -> bool:
    """Called once a second. Counted instead of timed, so a PC that was asleep doesn't look closed."""
    global _idle
    _idle = 0 if _pages > 0 or busy() else _idle + 1
    return _idle >= (CLOSED_SECONDS if _seen_page else FIRST_PAGE_SECONDS)


def wait_until_closed() -> None:
    while not closed_after_one_more_second():
        time.sleep(1)
