"""Google Calendar tools. Hidden from the model unless Google OAuth is configured."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.google_auth import GoogleClient, GoogleNotConnected
from app.tools.base import Tool

API = "https://www.googleapis.com/calendar/v3/calendars/primary/events"

_EVENT_PROPS = {
    "summary": {"type": "string"},
    "start": {"type": "string", "description": "Local date-time ISO 8601, e.g. 2026-10-30T15:00 (or a date for all-day)"},
    "end": {"type": "string", "description": "Local date-time ISO 8601"},
    "description": {"type": "string"},
    "location": {"type": "string"},
    "attendees": {"type": "array", "items": {"type": "string"}, "description": "Emails to invite (they get an invite)"},
}


def _when(value: str, tz: str) -> dict:
    if len(value) == 10:  # YYYY-MM-DD
        return {"date": value}
    return {"dateTime": value, "timeZone": tz}


def _event_body(tz, summary=None, start=None, end=None, description=None, location=None, attendees=None) -> dict:
    body = {}
    if summary is not None:
        body["summary"] = summary
    if start:
        body["start"] = _when(start, tz)
        if not end:
            if len(start) > 10:
                end = (datetime.fromisoformat(start) + timedelta(hours=1)).isoformat(timespec="minutes")
            else:  # all-day events need an (exclusive) end date too
                end = (datetime.fromisoformat(start) + timedelta(days=1)).isoformat()[:10]
    if end:
        body["end"] = _when(end, tz)
    if description is not None:
        body["description"] = description
    if location is not None:
        body["location"] = location
    if attendees:
        body["attendees"] = [{"email": a} for a in attendees]
    return body


class _Cal(Tool):
    timeout = 45

    def available(self, settings):
        return settings.google_configured

    async def run(self, ctx, **kw):
        try:
            return await self.call(ctx, GoogleClient(ctx), **kw)
        except GoogleNotConnected as e:
            return f"Error: {e}"

    async def risk_for(self, ctx, args):
        # Inviting other people sends them a message, so that needs approval.
        return "high" if args.get("attendees") else self.risk


class CalendarList(_Cal):
    name = "calendar_list"
    description = "List calendar events in the next N days (optionally matching text)."
    parameters = {"type": "object", "properties": {"days_ahead": {"type": "integer", "default": 7},
                                                   "query": {"type": "string"}}}
    risk = "read"
    external = True

    async def call(self, ctx, g, days_ahead=7, query=None):
        now = datetime.now(timezone.utc)
        params = {"timeMin": now.isoformat(), "timeMax": (now + timedelta(days=int(days_ahead))).isoformat(),
                  "singleEvents": "true", "orderBy": "startTime", "maxResults": 50}
        if query:
            params["q"] = query
        res = await g.request("GET", API, params=params)
        tz = ZoneInfo(ctx.timezone)
        lines = []
        for e in res.get("items", []):
            st = e.get("start", {})
            when = st.get("date") or datetime.fromisoformat(st["dateTime"]).astimezone(tz).strftime("%a %d %b %H:%M")
            lines.append(f"id={e['id']} | {when} | {e.get('summary', '(no title)')}"
                         f"{' @ ' + e['location'] if e.get('location') else ''}")
        return "\n".join(lines) or "No events."


class CalendarCreate(_Cal):
    name = "calendar_create"
    description = "Create a calendar event. Inviting attendees requires the user's approval."
    parameters = {"type": "object", "properties": _EVENT_PROPS, "required": ["summary", "start"]}
    risk = "low"

    async def call(self, ctx, g, **kw):
        params = {"sendUpdates": "all" if kw.get("attendees") else "none"}
        e = await g.request("POST", API, params=params, json=_event_body(ctx.timezone, **kw))
        return f"Event created (id {e.get('id')}): {e.get('summary')} {e.get('htmlLink', '')}"

    def notice(self, args):
        return f"Calendar event added: {args.get('summary')} at {args.get('start')}"

    def preview(self, args):
        return (f"📅 Create event '{args.get('summary')}' at {args.get('start')} and send invites to: "
                f"{', '.join(args.get('attendees') or [])}")


class CalendarUpdate(_Cal):
    name = "calendar_update"
    description = "Change a calendar event (only the fields you pass)."
    parameters = {"type": "object", "properties": {"event_id": {"type": "string"}, **_EVENT_PROPS},
                  "required": ["event_id"]}
    risk = "low"

    async def call(self, ctx, g, event_id, **kw):
        params = {"sendUpdates": "all" if kw.get("attendees") else "none"}
        e = await g.request("PATCH", f"{API}/{event_id}", params=params, json=_event_body(ctx.timezone, **kw))
        return f"Event updated: {e.get('summary')}"

    def notice(self, args):
        return f"Calendar event updated ({args.get('event_id')})"

    def preview(self, args):
        changes = {k: v for k, v in args.items() if k != "event_id"}
        return f"📅 Update event {args.get('event_id')} with {changes} and notify attendees"


class CalendarDelete(_Cal):
    name = "calendar_delete"
    description = "Delete a calendar event. The user is asked to approve it first."
    parameters = {"type": "object", "properties": {"event_id": {"type": "string"},
                                                   "summary": {"type": "string", "description": "Event title, for the approval message"}},
                  "required": ["event_id"]}
    risk = "high"

    async def call(self, ctx, g, event_id, summary=None):
        await g.request("DELETE", f"{API}/{event_id}")
        return f"Event {event_id} deleted."

    def preview(self, args):
        return f"🗑️ Delete calendar event: {args.get('summary') or args.get('event_id')}"
