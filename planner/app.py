"""
app.py — the shared application object (config, DB, calendar, LLM, bus) and
helpers every module uses: busy time, day load, toasts, background jobs.
"""
from __future__ import annotations

import threading
import traceback
from collections import defaultdict
from datetime import datetime

from . import config, sources
from .bus import bus
from .calendar import Calendar, CalendarError, busy_intervals, dt, tag_of
from .db import DB
from .llm import LLM


class App:
    def __init__(self, cfg: dict = None, db_path: str = config.DB_PATH, cal=None):
        self.cfg = cfg or config.load()
        self.db = DB(db_path)
        self.db.x("DELETE FROM blocks WHERE task_id NOT IN (SELECT id FROM tasks)")
        self.cal = cal if cal is not None else Calendar(self.cfg)
        self.llm = LLM(self.cfg, self.db)
        self.bus = bus
        self.watcher = None
        self.calendar_error = ""
        self._last_cal_write_ts = 0.0
        self._llm_jobs_lock = threading.Lock()
        self._llm_jobs: dict[str, threading.Event] = {}

    def register_llm_job(self, job_id: str) -> threading.Event:
        evt = threading.Event()
        with self._llm_jobs_lock:
            self._llm_jobs[str(job_id)] = evt
        return evt

    def cancel_llm_job(self, job_id: str = None) -> int:
        with self._llm_jobs_lock:
            if job_id and job_id != "all":
                evt = self._llm_jobs.get(str(job_id))
                if evt:
                    evt.set()
                    return 1
                return 0
            count = len(self._llm_jobs)
            for evt in self._llm_jobs.values():
                evt.set()
            return count

    def clear_llm_job(self, job_id: str) -> None:
        with self._llm_jobs_lock:
            self._llm_jobs.pop(str(job_id), None)

    def note_cal_write(self) -> None:
        import time
        self._last_cal_write_ts = time.time()

    # ---- notifications ----
    def notify(self, kind: str, data=None) -> None:
        self.bus.publish(kind, data or {})

    def toast(self, message: str, level: str = "info", log_kind: str = "info") -> None:
        self.db.log(log_kind, message)
        self.bus.publish("toast", {"message": message, "level": level})

    def background(self, name: str, fn, *args, **kwargs) -> threading.Thread:
        def run():
            try:
                fn(*args, **kwargs)
            except Exception as e:
                traceback.print_exc()
                self.toast("%s failed: %s" % (name, e), "error", "error")
        t = threading.Thread(target=run, name=name, daemon=True)
        t.start()
        return t

    # ---- calendar views ----
    def events(self, max_age: float = 30.0, refresh: bool = False, strict: bool = False) -> list:
        try:
            evs = self.cal.window(max_age=max_age, refresh=refresh, strict=strict)
            self.calendar_error = self.cal.last_error
            return evs
        except CalendarError as e:
            self.calendar_error = str(e)
            if strict:
                raise
            return self.cal.cached()

    def task_event_ids(self, task_id: int) -> set:
        rows = self.db.q("SELECT event_id FROM blocks WHERE task_id=? AND event_id!=''", (task_id,))
        return {r["event_id"] for r in rows}

    def busy(self, exclude_task_id: int = None, from_dt: datetime = None,
             exclude_block_id: int = None) -> list:
        """Busy intervals: calendar (minus excluded task/block) + open draft/scheduled
        DB blocks not yet represented in the calendar event list."""
        evs = self.events()
        exclude_evs = set()
        exclude_bids = set()
        if exclude_task_id:
            exclude_evs.update(self.task_event_ids(int(exclude_task_id)))
            exclude_bids.update(
                r["id"] for r in self.db.q("SELECT id FROM blocks WHERE task_id=?", (int(exclude_task_id),))
            )
        if exclude_block_id:
            exclude_bids.add(int(exclude_block_id))
            brow = self.db.one("SELECT event_id FROM blocks WHERE id=?", (int(exclude_block_id),))
            if brow and brow.get("event_id"):
                exclude_evs.add(brow["event_id"])

        seen_cal_ev_ids = set()
        seen_cal_block_ids = set()
        for e in evs:
            if e.get("id"):
                seen_cal_ev_ids.add(e["id"])
            kind, ref = tag_of(e)
            if kind == "block":
                seen_cal_block_ids.add(ref)
                if ref in exclude_bids and e.get("id"):
                    exclude_evs.add(e["id"])

        out = busy_intervals(evs, exclude_evs)
        rows = self.db.q(
            "SELECT b.id, b.start, b.end, b.task_id, b.event_id, b.status "
            "FROM blocks b JOIN tasks t ON t.id = b.task_id "
            "WHERE b.status IN ('proposed', 'scheduled') AND t.status IN ('draft', 'scheduled')"
        )
        for r in rows:
            if r["id"] in exclude_bids:
                continue
            if exclude_task_id and r["task_id"] == int(exclude_task_id):
                continue
            if r["status"] == "scheduled" and (
                (r.get("event_id") and r["event_id"] in seen_cal_ev_ids) or r["id"] in seen_cal_block_ids
            ):
                continue
            try:
                out.append((dt(r["start"]), dt(r["end"])))
            except Exception:
                continue
        return out

    def day_load(self, exclude_task_id: int = None) -> dict:
        load = defaultdict(int)
        rows = self.db.q(
            "SELECT b.start, b.end, b.task_id FROM blocks b "
            "JOIN tasks t ON t.id = b.task_id "
            "WHERE b.status IN ('proposed','scheduled') AND t.status IN ('draft', 'scheduled')"
        )
        for r in rows:
            if exclude_task_id and r["task_id"] == int(exclude_task_id):
                continue
            try:
                load[r["start"][:10]] += int((dt(r["end"]) - dt(r["start"])).total_seconds() // 60)
            except Exception:
                continue
        return dict(load)

    # ---- categories ----
    def categories(self) -> list:
        return sources.categories(self.cfg)

    def category(self, cat_id: str):
        try:
            return sources.get_category(self.cfg, cat_id)
        except sources.SourceError:
            return None

    def calendar_for(self, cat_id: str) -> str:
        cat = self.category(cat_id) if cat_id else None
        if cat and cat.get("calendar"):
            return cat["calendar"]
        c = self.cfg["calendars"]
        if (cat_id or "").startswith("uni:"):
            return c.get("university") or c.get("thesis") or "Calendar"
        return c.get("thesis") or c.get("university") or "Calendar"

    def save_config(self) -> None:
        config.save(self.cfg)
