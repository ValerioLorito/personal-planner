"""In-memory FakeCalendar for hermetic unit tests (never invokes EventKit or Apple Calendar)."""
from __future__ import annotations


class FakeCalendar:
    def __init__(self, initial_events=None):
        self.store: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.last_error: str = ""
        self._seq = 0
        for ev in (initial_events or []):
            eid = str(ev.get("id") or self._next_id())
            item = dict(ev)
            item["id"] = eid
            self.store[eid] = item

    def _next_id(self) -> str:
        self._seq += 1
        return f"fake-ev-{self._seq}"

    def status(self) -> str:
        return "fullAccess"

    def request_access(self) -> dict:
        self.calls.append(("request_access",))
        return {"status": "fullAccess"}

    def calendars(self) -> list[dict]:
        return [
            {"name": "Thesis", "source": "Test"},
            {"name": "University", "source": "Test"},
            {"name": "Habits", "source": "Test"},
        ]

    def ensure(self, name: str) -> bool:
        self.calls.append(("ensure", name))
        return True

    def ensure_planner_calendars(self) -> None:
        self.calls.append(("ensure_planner_calendars",))

    def invalidate(self) -> None:
        self.calls.append(("invalidate",))

    def refresh(self) -> None:
        self.calls.append(("refresh",))

    def events(self, start=None, end=None, calendars=None, refresh: bool = False,
               raise_on_error: bool = False) -> list[dict]:
        return [dict(v) for v in self.store.values()]

    def window(self, max_age: float = 30.0, refresh: bool = False, strict: bool = False, **kwargs) -> list[dict]:
        return self.events()

    def cached(self) -> list[dict]:
        return self.events()

    def create(self, calendar: str, title: str, start: str, end: str,
               notes: str = "", recurrence=None, repeat: dict = None, location: str = "", **kwargs) -> dict:
        eid = self._next_id()
        ev = {
            "id": eid,
            "calendar": calendar,
            "title": title,
            "start": start,
            "end": end,
            "notes": notes,
            "all_day": False,
        }
        rule = recurrence or repeat
        if rule:
            ev["recurrence"] = rule
        if location:
            ev["location"] = location
        self.store[eid] = ev
        self.calls.append(("create", eid, calendar, title, start, end))
        return dict(ev)

    def update(self, event_id: str, **fields) -> dict:
        self.calls.append(("update", event_id, fields))
        ev = self.store.get(event_id, {"id": event_id})
        for k in ("title", "start", "end", "notes", "calendar", "location", "url"):
            if fields.get(k) is not None:
                ev[k] = fields[k]
        self.store[event_id] = ev
        return dict(ev)

    def delete(self, event_id: str, **kwargs) -> bool:
        self.calls.append(("delete", event_id, kwargs))
        if event_id in self.store:
            del self.store[event_id]
            return True
        return False
