"""Step 4: meetings from the Outlook calendar move contacts to "scheduled" and then "done"."""
from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app.models import Meeting, StageChange, utcnow
from app.services import calendar_sync, mail_sync, pipeline
from app.services import campaigns as camp_svc
from app.services import contacts as csvc
from app.services.outlook import CalendarMeeting, OutlookComSource
from tests.test_mail_sync import FakeOutlook, add, role

NOW = utcnow()
SINCE, UNTIL = NOW - calendar_sync.WINDOW_BACK, NOW + calendar_sync.WINDOW_AHEAD


def meeting(email="ana@coop.example", start_in=timedelta(days=2), minutes=30, gid="G1", cancelled=False,
            subject="Interview Ana / Dany"):
    start = NOW + start_in
    return CalendarMeeting(external_id=gid, start=start, end=start + timedelta(minutes=minutes), subject=subject,
                           attendees=[email], cancelled=cancelled)


def agreed(session, campaign, name="Ana", email="ana@coop.example", joined_days_ago=20):
    _, e = add(session, campaign, name, email)
    e.created_at = NOW - timedelta(days=joined_days_ago)  # in the campaign well before the meetings below
    pipeline.move_enrollments(session, [e], role(session, campaign, "agreed").id)
    session.commit()
    return e


def sync(session, meetings, now=NOW, check_removed=True):
    report = calendar_sync.sync_meetings(session, meetings, SINCE, UNTIL, now, check_removed=check_removed)
    session.expire_all()
    return report


# ---- The rules ------------------------------------------------------------------------------------

def test_booked_meeting_moves_to_scheduled_then_done(session, campaign):
    e = agreed(session, campaign)
    report = sync(session, [meeting()])
    assert e.stage_id == role(session, campaign, "meeting").id and report.found == 1
    assert session.exec(select(Meeting)).one().status == "scheduled"
    # After the meeting ends: interview pipeline -> "Interview done" (the good outcome)
    calendar_sync.apply_meetings_done(session, NOW + timedelta(days=3))
    session.expire_all()
    assert e.stage_id == role(session, campaign, "won").id
    assert session.exec(select(Meeting)).one().status == "done"


def test_sales_pipeline_goes_to_call_done(session):
    sales = camp_svc.create_campaign(session, {"name": "Sales"}, "sales")
    e = agreed(session, sales)
    sync(session, [meeting()])
    calendar_sync.apply_meetings_done(session, NOW + timedelta(days=3))
    session.expire_all()
    assert e.stage_id == role(session, sales, "meeting_done").id


def test_meeting_from_any_earlier_stage_counts(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")  # still "To contact" (agreed by phone, say)
    sync(session, [meeting()])
    assert e.stage_id == role(session, campaign, "meeting").id


def test_cancelled_meeting_goes_back_to_scheduling(session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting()])
    report = sync(session, [meeting(cancelled=True)])
    assert e.stage_id == role(session, campaign, "agreed").id and report.cancelled == 1
    assert session.exec(select(Meeting)).one().status == "cancelled"


def test_removed_meeting_goes_back_to_scheduling(session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting()])
    sync(session, [meeting(email="someone@else.example", gid="OTHER")])  # calendar read, Ana's meeting gone
    assert e.stage_id == role(session, campaign, "agreed").id
    assert session.exec(select(Meeting).where(Meeting.contact_id == e.contact_id)).one().status == "gone"


def test_failed_calendar_read_does_not_cancel_anything(session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting()])
    sync(session, [], check_removed=False)  # Outlook couldn't read the calendar
    assert e.stage_id == role(session, campaign, "meeting").id


def test_moved_meeting_keeps_the_stage_and_shows_the_new_time(session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting()])
    sync(session, [meeting(start_in=timedelta(days=5))])
    row = session.exec(select(Meeting)).one()
    assert row.start_at == NOW + timedelta(days=5) and e.stage_id == role(session, campaign, "meeting").id
    assert len(session.exec(select(Meeting)).all()) == 1


def test_meeting_put_back_after_cancelling(session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting()])
    sync(session, [meeting(cancelled=True)])
    sync(session, [meeting()])
    assert e.stage_id == role(session, campaign, "meeting").id
    assert session.exec(select(Meeting)).one().status == "scheduled"


def test_past_meeting_found_later_ends_as_done(session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting(start_in=-timedelta(days=3))])
    assert e.stage_id == role(session, campaign, "won").id
    history = session.exec(select(StageChange).where(StageChange.enrollment_id == e.id)
                           .order_by(StageChange.id)).all()
    assert [session.get(type(role(session, campaign, "won")), h.to_stage_id).system_role for h in history[-2:]] == \
        ["meeting", "won"]


def test_contact_in_two_campaigns_goes_where_they_agreed(session, campaign):
    other = camp_svc.create_campaign(session, {"name": "Partnerships"})
    contact, first = add(session, campaign, "Ana", "ana@coop.example")
    second, _ = csvc.enroll(session, other.id, contact)
    pipeline.move_enrollments(session, [second], role(session, other, "agreed").id)
    session.commit()
    sync(session, [meeting()])
    assert second.stage_id == role(session, other, "meeting").id
    assert first.stage_id == role(session, campaign, "new").id


def test_campaign_without_a_meeting_stage_is_left_alone(session):
    custom = camp_svc.create_campaign(session, {"name": "Custom"}, "custom")
    _, e = add(session, custom, "Ana", "ana@coop.example")
    sync(session, [meeting()])
    assert e.stage_id == role(session, custom, "new").id
    assert session.exec(select(Meeting)).one().enrollment_id is None


def test_declined_contacts_are_not_moved(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")
    pipeline.move_enrollments(session, [e], role(session, campaign, "lost").id)
    session.commit()
    sync(session, [meeting()])
    assert e.stage_id == role(session, campaign, "lost").id


# ---- Through the Outlook sync --------------------------------------------------------------------------

class CalendarOutlook(FakeOutlook):
    def __init__(self, meetings, read_ok=True, **kw):
        super().__init__(**kw)
        self.meetings, self.last_calendar_read_ok = meetings, read_ok
        self.asked = None

    def meetings_between(self, since, until, known_senders):
        self.asked = (since, until, known_senders)
        return [m for m in self.meetings if any(a in known_senders for a in m.attendees)]


def test_outlook_sync_reads_the_calendar_and_reports_it(session, campaign):
    e = agreed(session, campaign)
    mail_sync.save_settings({"enabled": True})
    fake = CalendarOutlook([meeting()])
    report = mail_sync.run_sync(session, fake, now=NOW)
    session.expire_all()
    assert fake.asked[2] == {"ana@coop.example"} and e.stage_id == role(session, campaign, "meeting").id
    assert "1 meeting found in your calendar" in report.summary()


def test_calendar_setting_off_and_empty_read_are_safe(session, campaign):
    e = agreed(session, campaign)
    mail_sync.save_settings({"enabled": True})
    mail_sync.run_sync(session, CalendarOutlook([meeting()]), now=NOW)
    mail_sync.run_sync(session, CalendarOutlook([], read_ok=False), now=NOW)  # the calendar didn't open
    session.expire_all()
    assert e.stage_id == role(session, campaign, "meeting").id
    mail_sync.save_settings({"read_calendar": False})
    fake = CalendarOutlook([])
    mail_sync.run_sync(session, fake, now=NOW)
    assert fake.asked is None


def test_borrowed_connection_without_calendar_support_still_syncs(session, campaign):
    mail_sync.save_settings({"enabled": True})
    keeper = FakeOutlook()
    mail_sync.run_sync(session, lambda: mail_sync._Borrowed(keeper, False), now=NOW)  # no meetings_between: fine
    assert mail_sync.load_settings()["last_error"] is None


# ---- The reader never reads other people's meetings ----------------------------------------------------

class _Forbidden:
    def __get__(self, obj, objtype=None):
        raise AssertionError("the subject of a non-contact meeting was read")


class FakeRecipient:
    def __init__(self, address):
        self.Address = address

    class PropertyAccessor:
        @staticmethod
        def GetProperty(prop):
            raise Exception("fake")

    AddressEntry = None


class FakeAppointment:
    MeetingStatus = 1
    IsRecurring = False
    EntryID = "E"

    def __init__(self, start, attendees, subject="Interview", gid="G"):
        self.StartUTC, self.EndUTC = start, start + timedelta(minutes=30)
        self.Recipients = [FakeRecipient(a) for a in attendees]
        self._subject, self.GlobalAppointmentID = subject, gid

    @property
    def Subject(self):
        return self._subject


class PrivateAppointment(FakeAppointment):
    Subject = _Forbidden()


class FakeItems(list):
    def Sort(self, *_):
        self.sort(key=lambda a: a.StartUTC, reverse=True)


class FakeCalendarStore:
    def __init__(self, items):
        self.folder = type("Folder", (), {"EntryID": "cal", "Items": FakeItems(items)})()

    def GetDefaultFolder(self, kind):
        if kind != 9:
            raise Exception("calendar only")
        return self.folder


def test_calendar_reader_skips_other_meetings_without_reading_them():
    soon = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    items = [FakeAppointment(soon, ["dany@unisg.example", "ana@coop.example"], gid="A"),
             PrivateAppointment(soon + timedelta(hours=2), ["dany@unisg.example", "doctor@clinic.example"], gid="B"),
             FakeAppointment(soon - timedelta(days=60), ["ana@coop.example"], gid="OLD")]
    source = object.__new__(OutlookComSource)
    source._ns = type("NS", (), {"Stores": [FakeCalendarStore(items)]})()
    found = list(source.meetings_between(datetime.now(timezone.utc) - timedelta(days=30),
                                         datetime.now(timezone.utc) + timedelta(days=180), {"ana@coop.example"}))
    assert [(m.external_id, m.attendees, m.subject) for m in found] == [("A", ["ana@coop.example"], "Interview")]
    assert found[0].start == soon and source.last_calendar_read_ok is True


# ---- Screens --------------------------------------------------------------------------------------------

def test_campaign_list_and_panel_show_the_meeting(client, session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting(start_in=timedelta(days=2))])
    rows = client.get(f"/campaigns/{campaign.id}/rows").text
    assert 'class="meeting-chip"' in rows and "📅" in rows
    panel = client.get(f"/enrollments/{e.id}/panel").text
    assert "Meetings" in panel and "planned" in panel and "Interview Ana / Dany" in panel


def test_opening_the_campaign_applies_ended_meetings(client, session, campaign):
    e = agreed(session, campaign)
    sync(session, [meeting(start_in=timedelta(minutes=-90), minutes=30)], now=NOW - timedelta(hours=2))
    client.get(f"/campaigns/{campaign.id}")
    session.expire_all()
    assert e.stage_id == role(session, campaign, "won").id


def test_sync_page_explains_and_saves_the_calendar_setting(client):
    mail_sync.save_settings({"enabled": True})
    html = client.get("/sync").text
    assert 'name="read_calendar" checked' in html and "never the subject" in html
    client.post("/sync/settings", data={"auto": "on", "read_reply_text": "on", "lookback_days": "14"})
    assert mail_sync.load_settings()["read_calendar"] is False



# ---- Regressions found by the independent review ------------------------------------------------------

def test_meeting_before_joining_the_campaign_is_ignored(session, campaign):
    _, e = add(session, campaign, "Ana", "ana@coop.example")  # joined just now
    sync(session, [meeting(start_in=-timedelta(days=10))])  # an unrelated meeting 10 days ago
    assert e.stage_id == role(session, campaign, "new").id
    assert session.exec(select(Meeting)).one().enrollment_id is None


def test_deleting_the_only_meeting_is_not_later_marked_done(session, campaign):
    e = agreed(session, campaign)
    mail_sync.save_settings({"enabled": True})
    mail_sync.run_sync(session, CalendarOutlook([meeting()]), now=NOW)
    mail_sync.run_sync(session, CalendarOutlook([], read_ok=True), now=NOW)  # calendar opened, now empty
    session.expire_all()
    assert session.exec(select(Meeting)).one().status == "gone"
    assert e.stage_id == role(session, campaign, "agreed").id
    calendar_sync.apply_meetings_done(session, NOW + timedelta(days=5))
    session.expire_all()
    assert e.stage_id == role(session, campaign, "agreed").id  # not "Interview done"


def test_empty_calendar_reader_reports_it_opened():
    source = object.__new__(OutlookComSource)
    source._ns = type("NS", (), {"Stores": [FakeCalendarStore([])]})()
    assert list(source.meetings_between(NOW - timedelta(days=30), NOW + timedelta(days=180), {"a@x"})) == []
    assert source.last_calendar_read_ok is True
