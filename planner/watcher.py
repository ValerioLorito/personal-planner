"""
watcher.py — live Apple Calendar watcher via native plannerkit watch.

Monitors EKEventStoreChanged events in real time. When the calendar changes:
  1. Re-fetches the active calendar window.
  2. Auto-removes blocks whose calendar events were manually deleted.
  3. Detects collisions between scheduled blocks and external events.
  4. If conflicts exist, calls watcher_agent to draft a repair proposal
     in the user's inbox.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timedelta

from . import proposals_mgr
from .agents import watcher_agent
from .calendar import dt, event_key, tag_of
from .db import now_iso


def check_missed_blocks(app) -> list[int]:
    """Detect past scheduled blocks whose subtasks are still todo and propose rescheduling."""
    now = datetime.now()
    now_str = now.strftime("%Y-%m-%dT%H:%M")
    rows = app.db.q(
        "SELECT b.id AS block_id, b.task_id, b.start, b.end, t.title AS task_title, "
        "COALESCE(s.status, 'todo') AS sub_status, COALESCE(s.minutes, 0) AS sub_minutes "
        "FROM blocks b "
        "JOIN tasks t ON t.id = b.task_id "
        "LEFT JOIN subtasks s ON s.id = b.subtask_id "
        "WHERE b.status='scheduled' AND t.status IN ('scheduled', 'draft') AND b.end < ?",
        ((now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M"),)
    )
    by_task = {}
    for r in rows:
        if r["sub_status"] == "done":
            continue
        by_task.setdefault(r["task_id"], []).append(r)

    created = []
    for tid, missed in by_task.items():
        t_title = missed[0]["task_title"] or f"Task #{tid}"
        total_min = sum(
            max(15, int((dt(m["end"]) - dt(m["start"])).total_seconds() // 60))
            for m in missed
        )
        pid = proposals_mgr.create_proposal(
            app,
            source="watcher",
            title=f"Reschedule {len(missed)} missed block(s) of '{t_title}'",
            rationale=f"{len(missed)} block(s) (~{total_min} min) ended in the past without completion. Reschedule remaining work starting {now_str}?",
            actions=[{"type": "reschedule_task", "task_id": tid, "earliest": now_str}]
        )
        if pid:
            created.append(pid)
            app.notify("proposals_changed", {"action": "new", "id": pid})
    return created


class CalendarWatcher:
    def __init__(self, app):
        self.app = app
        self.proc = None
        self.thread = None
        self._stop = False
        self.last_agent_call = None
        self._previous_events = {}  # key -> event dict
        self._previous_window = None  # (start_dt, end_dt)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self._stop = False
        self.thread = threading.Thread(target=self._run_loop, name="CalendarWatcher", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop = True
        if self.proc:
            try:
                self.proc.terminate()
            except Exception:
                pass

    def _run_loop(self):
        kit = self.app.cal.kit
        if not kit:
            return

        backoff = 5
        while not self._stop:
            started_at = time.time()
            try:
                self.proc = subprocess.Popen(
                    [kit, "watch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1
                )
                # First fetch snapshot + missed blocks check
                self._handle_change(initial=True)
                try:
                    check_missed_blocks(self.app)
                except Exception:
                    pass

                for line in self.proc.stdout:
                    if self._stop:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if data.get("type") == "changed":
                        backoff = 5
                        time.sleep(self.app.cfg["watch"].get("debounce_sec", 2))
                        self._handle_change(initial=False)

                rc = self.proc.poll()
                if rc is not None and rc != 0:
                    self.app.db.log("watcher_exit", f"plannerkit watch exited with code {rc}")
            except Exception as e:
                self.app.db.log("watcher_error", f"watcher loop error: {e}")
            finally:
                if self.proc:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                    self.proc = None

            if self._stop:
                break
            elapsed = time.time() - started_at
            if elapsed > 30:
                backoff = 5
            time.sleep(backoff)
            backoff = min(60, backoff * 2)

    def _handle_change(self, initial: bool = False):
        self.app.cal.invalidate()
        w = self.app.cfg["watch"]
        now = datetime.now()
        win_start = (now - timedelta(days=w["days_back"])).replace(hour=0, minute=0, second=0, microsecond=0)
        win_end = (now + timedelta(days=w["days_ahead"])).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            current_events = self.app.events(max_age=0, strict=True)
        except Exception:
            # Never compare against stale cache when plannerkit fails
            return

        new_map = {event_key(e): e for e in current_events if e.get("id")}
        current_ids = {e.get("id") for e in current_events if e.get("id")}
        live_block_tags = {tag_of(e)[1] for e in current_events if tag_of(e)[0] == "block"}

        if initial or not self._previous_events:
            self._previous_events = new_map
            self._previous_window = (win_start, win_end)
            return

        prev_win = self._previous_window or (win_start, win_end)
        overlap_start = max(win_start, prev_win[0])
        overlap_end = min(win_end, prev_win[1])

        # Calculate deltas
        added = [e for k, e in new_map.items() if k not in self._previous_events]
        removed = [e for k, e in self._previous_events.items() if k not in new_map]
        modified = []
        for k, e in new_map.items():
            if k in self._previous_events:
                old = self._previous_events[k]
                if (old.get("start") != e.get("start") or old.get("end") != e.get("end") or
                        old.get("title") != e.get("title")):
                    modified.append(e)

        self._previous_events = new_map
        self._previous_window = (win_start, win_end)
        deltas = {"added": added, "removed": removed, "modified": modified}

        # 1. Check for blocks whose events were deleted externally in Calendar.app
        # Compare by true event id AND ensure the event fell inside the overlapping query window (avoiding midnight rollover false positives).
        removed_ids = set()
        for e in removed:
            eid = e.get("id")
            if not eid or eid in current_ids:
                continue
            try:
                es = dt(e["start"])
                ee = dt(e["end"])
                if ee < overlap_start or es > overlap_end:
                    continue
            except Exception:
                pass
            removed_ids.add(eid)

        if removed_ids:
            orphans = self.app.db.q(
                "SELECT id, task_id, title, start, end FROM blocks WHERE status='scheduled' AND event_id IN (%s)" %
                ",".join("?" * len(removed_ids)), tuple(removed_ids)
            )
            for o in orphans:
                if o["id"] in live_block_tags:
                    continue
                self.app.db.update("blocks", o["id"], {"status": "removed", "event_id": ""})
                self.app.toast(f"Event for block '{o['title']}' was deleted in Calendar — block unscheduled", "info")
                self.app.notify("tasks_changed", {"action": "block_unscheduled", "id": o["task_id"]})

        # Skip collision-proposal generation right after the planner's own EventKit writes
        if time.time() - getattr(self.app, "_last_cal_write_ts", 0.0) < 5.0:
            return

        changed_ev_keys = {event_key(e) for e in (added + modified) if e.get("id")}
        if not changed_ev_keys:
            return

        # 2. Check collisions between scheduled future blocks and changed external events
        scheduled_blocks = self.app.db.q(
            "SELECT b.* FROM blocks b JOIN tasks t ON t.id = b.task_id "
            "WHERE b.status='scheduled' AND t.status IN ('draft', 'scheduled')"
        )
        conflicts = []

        for b in scheduled_blocks:
            bs = dt(b["start"])
            be = dt(b["end"])
            if be < now:
                continue
            b_ev_id = b.get("event_id")

            for e in current_events:
                if e.get("all_day") or not e.get("start") or not e.get("end"):
                    continue
                if e.get("id") == b_ev_id:
                    continue
                ek = event_key(e)
                # Only trigger on newly added or modified events so persistent overlaps don't respawn forever
                if ek not in changed_ev_keys:
                    continue
                k, ref = tag_of(e)
                if k == "block":
                    continue

                es = dt(e["start"])
                ee = dt(e["end"])
                if max(bs, es) < min(be, ee):
                    conflicts.append({"block": b, "event": e})

        if not conflicts:
            return

        # 3. Call watcher agent if cooldown and budget permit
        cooldown_min = self.app.cfg["watch"].get("agent_cooldown_min", 15)
        if self.last_agent_call and (datetime.now() - self.last_agent_call).total_seconds() < cooldown_min * 60:
            return

        if not self.app.llm.can_call("watch"):
            return

        self.last_agent_call = datetime.now()
        try:
            proposal = watcher_agent.run_watcher_agent(self.app, conflicts, deltas)
            actions = proposal.get("actions") or []
            if actions:
                pid = proposals_mgr.create_proposal(
                    self.app,
                    source="watcher",
                    title=proposal.get("title", "Resolve calendar conflict"),
                    rationale=proposal.get("rationale", ""),
                    actions=actions
                )
                if pid:
                    self.app.toast(f"Calendar conflict detected: repair proposal #{pid} created", "warning")
                    self.app.notify("proposals_changed", {"action": "new", "id": pid})
        except Exception as e:
            self.app.db.log("watcher_error", f"Watcher agent failed: {e}")
