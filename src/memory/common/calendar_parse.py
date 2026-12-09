"""Calendar events as the sync reads them from CalDAV and Google, shared by the
calendar sync worker and the api's event creation, so an event created here is
stored exactly as a later sync would store it."""

import re
from datetime import datetime, timezone
from typing import Any, NotRequired, TypedDict, cast

from memory.common.calendar import strip_rrule_prefix
from memory.common.dates import as_utc

# URI schemes are case-insensitive, and Exchange writes MAILTO:
MAILTO = re.compile(r"^mailto:", re.IGNORECASE)


UNTITLED_EVENT = "Untitled Event"


class EventData(TypedDict):
    """Structured event data for calendar sync."""

    title: str
    start_time: datetime
    end_time: NotRequired[datetime | None]
    all_day: NotRequired[bool]
    description: NotRequired[str]
    location: NotRequired[str | None]
    external_id: NotRequired[str | None]
    # The calendar this copy was read from
    calendar_id: NotRequired[str | None]
    # Every calendar of the account the event was read from (see one_per_event)
    calendar_ids: NotRequired[list[str]]
    calendar_name: NotRequired[str]
    recurrence_rule: NotRequired[str | None]
    attendees: NotRequired[list[str]]
    meeting_link: NotRequired[str | None]


def vevent_value(component: Any, attr: str, default: Any = None) -> Any:
    """A VEVENT property's value: the date or datetime of a date property."""
    value = component.get(attr)
    if value is None:
        return default
    return value.dt if hasattr(value, "dt") else value


def _serialize_event_data(event_data: EventData) -> dict[str, Any]:
    """Serialize event data for Celery task passing (datetime -> ISO string)."""
    serialized: dict[str, Any] = dict(event_data)
    if isinstance(serialized.get("start_time"), datetime):
        serialized["start_time"] = serialized["start_time"].isoformat()
    if isinstance(serialized.get("end_time"), datetime):
        serialized["end_time"] = serialized["end_time"].isoformat()
    return serialized


def _deserialize_event_data(data: dict[str, Any]) -> EventData:
    """Deserialize event data from Celery task (ISO string -> datetime)."""
    result = dict(data)
    if isinstance(result.get("start_time"), str):
        result["start_time"] = datetime.fromisoformat(result["start_time"])
    if isinstance(result.get("end_time"), str):
        result["end_time"] = datetime.fromisoformat(result["end_time"])
    return cast(EventData, result)


def parse_vevent(
    component: Any, calendar_id: str, calendar_name: str, external_id: str | None, zone: str = "UTC"
) -> EventData:
    """One VEVENT (a single event or one occurrence of a series) as EventData.

    A floating time (no TZID, no Z) means the wall clock wherever the user is,
    so it is read in their ``zone``."""
    dtstart = vevent_value(component, "dtstart")
    dtend = vevent_value(component, "dtend")

    if dtstart is None:
        raise ValueError("Calendar event missing required start time (dtstart)")

    # All-day events use date objects, timed events use datetime
    all_day = not hasattr(dtstart, "hour")

    if all_day:
        start_time = datetime.combine(dtstart, datetime.min.time()).replace(
            tzinfo=timezone.utc
        )
        end_time = (
            datetime.combine(dtend, datetime.min.time()).replace(tzinfo=timezone.utc)
            if dtend
            else None
        )
    else:
        start_time = as_utc(dtstart, zone)
        end_time = as_utc(dtend, zone) if dtend else None

    raw_attendees = component.get("attendee") or []
    attendee_list = raw_attendees if isinstance(raw_attendees, list) else [raw_attendees]

    return EventData(
        title=str(vevent_value(component, "summary", UNTITLED_EVENT)),
        start_time=start_time,
        end_time=end_time,
        all_day=all_day,
        description=str(vevent_value(component, "description", "")),
        location=vevent_value(component, "location"),
        external_id=external_id,
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        recurrence_rule=None,
        attendees=[MAILTO.sub("", str(a)).strip() for a in attendee_list],
    )


def google_rrule(recurrence: list[str]) -> str | None:
    """The first RRULE value among a Google event's recurrence lines.

    The list may also hold EXRULE, RDATE and EXDATE lines, in any order.
    """
    rules = (
        strip_rrule_prefix(line)
        for line in recurrence
        if line.upper().startswith("RRULE:")
    )
    return next(rules, None)


def _parse_google_event(
    event: dict[str, Any], calendar_name: str, calendar_id: str | None = None
) -> EventData:
    """Parse a Google Calendar event into EventData format."""
    start = event.get("start", {})
    end = event.get("end", {})
    all_day = "date" in start

    if all_day:
        start_time = datetime.fromisoformat(start["date"]).replace(tzinfo=timezone.utc)
        end_time = (
            datetime.fromisoformat(end["date"]).replace(tzinfo=timezone.utc)
            if end.get("date")
            else None
        )
    else:
        start_time = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
        end_time = (
            datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00"))
            if end.get("dateTime")
            else None
        )

    # Extract attendee emails
    attendees = [a["email"] for a in event.get("attendees", []) if a.get("email")]

    # Extract meeting link from hangoutLink or conferenceData
    meeting_link = event.get("hangoutLink")
    if not meeting_link and "conferenceData" in event:
        for ep in event["conferenceData"].get("entryPoints", []):
            if ep.get("entryPointType") == "video":
                meeting_link = ep.get("uri")
                break

    recurrence_rule = google_rrule(event.get("recurrence", []))

    return EventData(
        title=event.get("summary", UNTITLED_EVENT),
        start_time=start_time,
        end_time=end_time,
        all_day=all_day,
        description=event.get("description", ""),
        location=event.get("location"),
        external_id=event.get("id"),
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        recurrence_rule=recurrence_rule,
        attendees=attendees,
        meeting_link=meeting_link,
    )
