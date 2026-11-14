"""
habits_mgr.py — manager for habits lifecycle and Apple Calendar synchronization.

Guarantees:
  * Creating a habit creates a true recurring EKRecurrenceRule series in the
    "Habits" calendar.
  * Deleting a habit cleanly deletes the entire recurring series (span="all")
    and purges any orphaned events.
  * Resync heals missing series and imports external recurring events on "Habits".
  * Check-ins feed the calibration memory with actual vs planned duration.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import memory
from .calendar import CalendarError, dt, tag_of
from .db import now_iso


def _habit_notes(notes: str, habit_id: int) -> str:
    tag = f"planner:habit={habit_id}"
    clean = (notes or "").strip()
    # Strip any old occurrence of tag so we don't duplicate it
    lines = [ln for ln in clean.splitlines() if not ln.strip().startswith("planner:habit=")]
    body = "\n".join(lines).strip()
    return f"{tag}\n\n{body}" if body else tag


def _validate_start_time(start_time: str) -> str:
    s = (start_time or "").strip()
    parts = s.split(":")
    if len(parts) < 2:
        raise ValueError(f"Invalid start time {s!r} (expected HH:MM)")
    try:
        sh, sm = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValueError(f"Invalid start time {s!r} (expected HH:MM)")
    if not (0 <= sh <= 23 and 0 <= sm <= 59):
        raise ValueError(f"Start time out of range {s!r}")
    return f"{sh:02d}:{sm:02d}"


def _nearest_date_for_days(days: list[int], start_time: str, anchor: datetime = None) -> datetime:
    """Finds the nearest date matching any weekday in `days` (keeping `anchor` when valid)."""
    sh, sm = [int(x) for x in start_time.split(":")[:2]]
    if anchor is not None and anchor.weekday() in days:
        return anchor.replace(hour=sh, minute=sm, second=0, microsecond=0)
    now = datetime.now()
    best = None
    for wd in days:
        days_ahead = (wd - now.weekday()) % 7
        cand = (now + timedelta(days=days_ahead)).replace(hour=sh, minute=sm, second=0, microsecond=0)
        if cand <= now and days_ahead == 0:
            cand += timedelta(days=7)
        if best is None or cand < best:
            best = cand
    return best


def create_habit(app, name: str, days: list[int], start: str, minutes: int, notes: str = "",
                 source: str = "user") -> dict:
    name_clean = (name or "").strip()
    if not name_clean:
        raise ValueError("Habit name cannot be empty")
    parsed_days = sorted({int(d) for d in (days or []) if 0 <= int(d) <= 6})
    if not parsed_days:
        parsed_days = [0, 1, 2, 3, 4]
    start_clean = _validate_start_time(start or "08:00")
    mins_clamped = max(10, min(int(minutes or 30), 480))
    notes_clean = (notes or "").strip()

    c = app.cfg["calendars"]
    cal_name = c["habits"]
    app.cal.ensure(cal_name)

    row_id = app.db.insert("habits", {
        "name": name_clean,
        "days_json": json.dumps(parsed_days),
        "start": start_clean,
        "minutes": mins_clamped,
        "notes": notes_clean,
        "source": source,
        "status": "active",
        "series_id": "",
        "created_at": now_iso(),
        "updated_at": now_iso()
    })

    series_id = ""
    try:
        first_date = _nearest_date_for_days(parsed_days, start_clean)
        end_date = first_date + timedelta(minutes=mins_clamped)
        notes_body = _habit_notes(notes_clean, row_id)
        rec_rule = {"freq": "weekly", "days": parsed_days, "interval": 1}

        app.note_cal_write()
        ev = app.cal.create(
            calendar=cal_name,
            title=name_clean,
            start=first_date.strftime("%Y-%m-%dT%H:%M:00"),
            end=end_date.strftime("%Y-%m-%dT%H:%M:00"),
            notes=notes_body,
            recurrence=rec_rule
        )
        series_id = ev.get("id") or ""
        app.db.update("habits", row_id, {"series_id": series_id})
    except Exception as e:
        app.toast(f"Habit created in DB, but calendar event failed: {e}", "warning")

    app.db.log("habit_created", f"Created habit '{name_clean}'", {"id": row_id, "series_id": series_id})
    app.notify("habits_changed", {"action": "created", "id": row_id})
    return app.db.one("SELECT * FROM habits WHERE id=?", (row_id,))


def update_habit(app, habit_id: int, **fields) -> dict:
    h = app.db.one("SELECT * FROM habits WHERE id=?", (habit_id,))
    if not h:
        raise ValueError(f"Habit #{habit_id} not found")

    # Validate BEFORE mutating DB or calendar
    name = str(fields.get("name", h["name"]) or "").strip()
    if not name:
        raise ValueError("Habit name cannot be empty")
    start = _validate_start_time(str(fields.get("start", h["start"]) or ""))
    try:
        raw_mins = int(fields.get("minutes", h["minutes"]))
    except (TypeError, ValueError):
        raise ValueError("Invalid habit duration (minutes)")
    minutes = max(10, min(raw_mins, 480))

    if "days" in fields and fields["days"] is not None:
        days = sorted({int(d) for d in fields["days"] if 0 <= int(d) <= 6})
        if not days:
            raise ValueError("Habit requires at least one weekday (0..6)")
    else:
        days = json.loads(h["days_json"]) or [0, 1, 2, 3, 4]
    notes = str(fields.get("notes", h.get("notes", "")) or "").strip()

    # Determine original anchor date so span='all' edit keeps historical occurrences when weekday still matches
    anchor_dt = None
    series_id = h.get("series_id") or ""
    try:
        evs = app.events(max_age=30)
        cand_starts = []
        for e in evs:
            k, ref = tag_of(e)
            if (k == "habit" and ref == habit_id) or (series_id and e.get("id") == series_id):
                cand_starts.append(dt(e["start"]))
        if cand_starts:
            anchor_dt = min(cand_starts)
    except Exception:
        pass

    app.db.update("habits", habit_id, {
        "name": name,
        "days_json": json.dumps(days),
        "start": start,
        "minutes": minutes,
        "notes": notes,
        "updated_at": now_iso()
    })

    cal_name = app.cfg["calendars"]["habits"]
    rec_rule = {"freq": "weekly", "days": days, "interval": 1}
    first_date = _nearest_date_for_days(days, start, anchor=anchor_dt)
    end_date = first_date + timedelta(minutes=minutes)
    notes_body = _habit_notes(notes, habit_id)

    app.note_cal_write()
    if series_id:
        try:
            app.cal.update(
                event_id=series_id,
                span="all",
                calendar=cal_name,
                title=name,
                start=first_date.strftime("%Y-%m-%dT%H:%M:00"),
                end=end_date.strftime("%Y-%m-%dT%H:%M:00"),
                notes=notes_body,
                recurrence=rec_rule
            )
        except Exception:
            try:
                ev = app.cal.create(calendar=cal_name, title=name,
                                    start=first_date.strftime("%Y-%m-%dT%H:%M:00"),
                                    end=end_date.strftime("%Y-%m-%dT%H:%M:00"),
                                    notes=notes_body, recurrence=rec_rule)
                app.db.update("habits", habit_id, {"series_id": ev.get("id", "")})
            except Exception as e:
                app.toast(f"Calendar update failed: {e}", "warning")
    else:
        try:
            ev = app.cal.create(calendar=cal_name, title=name,
                                start=first_date.strftime("%Y-%m-%dT%H:%M:00"),
                                end=end_date.strftime("%Y-%m-%dT%H:%M:00"),
                                notes=notes_body, recurrence=rec_rule)
            app.db.update("habits", habit_id, {"series_id": ev.get("id", "")})
        except Exception as e:
            app.toast(f"Calendar create failed: {e}", "warning")

    app.db.log("habit_updated", f"Updated habit #{habit_id} '{name}'")
    app.notify("habits_changed", {"action": "updated", "id": habit_id})
    return app.db.one("SELECT * FROM habits WHERE id=?", (habit_id,))


def rename_habit(app, habit_id: int, new_name: str) -> dict:
    h = app.db.one("SELECT * FROM habits WHERE id=?", (habit_id,))
    if not h:
        raise ValueError(f"Habit #{habit_id} not found")
    new_name = new_name.strip()
    if not new_name:
        raise ValueError("Habit name cannot be empty")
    app.db.update("habits", habit_id, {"name": new_name, "updated_at": now_iso()})
    series_id = h.get("series_id") or ""
    if series_id:
        try:
            app.note_cal_write()
            app.cal.update(series_id, title=new_name, span="all")
        except Exception as e:
            app.toast(f"Calendar update warning: {e}", "warning")
    app.db.log("habit_renamed", f"Renamed habit #{habit_id} to '{new_name}'")
    app.notify("habits_changed", {"action": "renamed", "id": habit_id})
    return app.db.one("SELECT * FROM habits WHERE id=?", (habit_id,))


def delete_habit(app, habit_id: int) -> bool:
    h = app.db.one("SELECT * FROM habits WHERE id=?", (habit_id,))
    if not h:
        return False

    series_id = h.get("series_id") or ""
    cal_name = app.cfg["calendars"]["habits"]

    app.note_cal_write()
    # 1. Delete main series if known (propagate non-"not found" calendar failures)
    if series_id:
        app.cal.delete(event_id=series_id, span="all")

    # 2. Sweep the Habits calendar ONLY for tagged events of this habit_id or exact series_id
    #    (Never match untagged user events by title!)
    now = datetime.now()
    start = now - timedelta(days=14)
    end = now + timedelta(days=90)
    evs = app.cal.events(start, end, [cal_name], raise_on_error=True)
    seen_del = set()
    for e in evs:
        kind, ref = tag_of(e)
        eid = e.get("id") or ""
        if eid in seen_del:
            continue
        match_tag = (kind == "habit" and ref == habit_id)
        match_series = bool(series_id and eid == series_id)
        if match_tag or match_series:
            seen_del.add(eid)
            app.cal.delete(
                event_id=eid,
                span="all",
                item_id=e.get("item_id"),
                ext_id=e.get("ext_id"),
                start=e.get("start")
            )

    # 3. Remove from DB only after calendar cleanup succeeds
    app.db.x("DELETE FROM habit_logs WHERE habit_id=?", (habit_id,))
    app.db.x("DELETE FROM habits WHERE id=?", (habit_id,))
    app.db.log("habit_deleted", f"Deleted habit #{habit_id} '{h['name']}'")
    app.notify("habits_changed", {"action": "deleted", "id": habit_id})
    return True


def resync_habits(app) -> dict:
    """Reconciles database habits with Apple Calendar 'Habits' calendar."""
    cal_name = app.cfg["calendars"]["habits"]
    app.cal.ensure(cal_name)
    now = datetime.now()
    start_range = now - timedelta(days=7)
    end_range = now + timedelta(days=35)

    # Strict fetch: never resync from stale disk cache!
    evs = app.cal.events(start_range, end_range, [cal_name], raise_on_error=True)

    active_habits = app.db.q("SELECT * FROM habits WHERE status='active'")
    active_ids = {h["id"] for h in active_habits}
    db_series_ids = {h["series_id"]: h for h in active_habits if h.get("series_id")}
    recreated = 0
    imported = 0
    purged = 0

    app.note_cal_write()
    # 1. Ensure all active DB habits have live calendar series
    for h in active_habits:
        s_id = h.get("series_id")
        matching = [e for e in evs if e.get("id") == s_id or tag_of(e) == ("habit", h["id"])]
        if not matching:
            days = json.loads(h["days_json"]) or [0, 1, 2, 3, 4]
            first_date = _nearest_date_for_days(days, h["start"])
            end_date = first_date + timedelta(minutes=h["minutes"])
            notes_body = _habit_notes(h.get("notes", ""), h["id"])
            rec_rule = {"freq": "weekly", "days": days, "interval": 1}
            try:
                ev = app.cal.create(calendar=cal_name, title=h["name"],
                                    start=first_date.strftime("%Y-%m-%dT%H:%M:00"),
                                    end=end_date.strftime("%Y-%m-%dT%H:%M:00"),
                                    notes=notes_body, recurrence=rec_rule)
                app.db.update("habits", h["id"], {"series_id": ev.get("id", "")})
                recreated += 1
            except Exception as e:
                app.toast(f"Failed to restore habit '{h['name']}' in calendar: {e}", "error")

    # 2. Purge orphaned planner:habit=<deleted_id> events, or import genuine external recurring events
    seen_ids = set()
    for e in evs:
        e_id = e.get("id")
        if not e_id or e_id in seen_ids:
            continue
        seen_ids.add(e_id)
        kind, ref = tag_of(e)
        if kind == "habit" and ref is not None:
            if ref in active_ids:
                continue
            # Orphaned series whose habit was deleted from DB -> purge it cleanly
            try:
                app.cal.delete(e_id, span="all", item_id=e.get("item_id"), ext_id=e.get("ext_id"), start=e.get("start"))
                purged += 1
            except Exception:
                pass
            continue

        if not e.get("recurring") or e_id in db_series_ids or kind == "block":
            continue

        # Found an untagged external recurring event on Habits calendar
        title = e.get("title") or "Unnamed Habit"
        s_dt = dt(e["start"])
        e_dt = dt(e["end"])
        dur = max(10, min(480, int((e_dt - s_dt).total_seconds() // 60)))
        rule = e.get("rule") or {}
        days = rule.get("days") or [s_dt.weekday()]
        start_time = s_dt.strftime("%H:%M")

        row_id = app.db.insert("habits", {
            "name": title,
            "days_json": json.dumps(days),
            "start": start_time,
            "minutes": dur,
            "notes": e.get("notes", ""),
            "source": "calendar",
            "status": "active",
            "series_id": e_id,
            "created_at": now_iso(),
            "updated_at": now_iso()
        })
        try:
            app.cal.update(e_id, span="all", item_id=e.get("item_id"), ext_id=e.get("ext_id"),
                           notes=_habit_notes(e.get("notes", ""), row_id))
        except Exception:
            pass
        imported += 1

    app.cal.invalidate()
    app.notify("habits_changed", {"action": "resynced"})
    app.toast(f"Habits synced: {recreated} restored, {imported} imported, {purged} orphaned removed", "success")
    return {"recreated": recreated, "imported": imported, "purged": purged,
            "total_active": len(app.db.q("SELECT id FROM habits WHERE status='active'"))}


def checkin_habit(app, habit_id: int, date_str: str, status: str, actual_minutes: int = None,
                  note: str = "") -> dict:
    h = app.db.one("SELECT * FROM habits WHERE id=?", (habit_id,))
    if not h:
        raise ValueError(f"Habit #{habit_id} not found")

    planned = h["minutes"]
    reported_actual = int(actual_minutes) if (actual_minutes is not None and int(actual_minutes) > 0) else None

    # Insert log
    app.db.x("""
    INSERT INTO habit_logs (habit_id, date, planned_minutes, actual_minutes, status, source, note, created_at)
    VALUES (?, ?, ?, ?, ?, 'checkin', ?, ?)
    ON CONFLICT(habit_id, date, source) DO UPDATE SET
      actual_minutes=excluded.actual_minutes,
      status=excluded.status,
      note=excluded.note
    """, (habit_id, date_str, planned, reported_actual, status, note, now_iso()))

    # Record calibration sample ONLY when user reported an actual duration (no fabricated 1.0 samples)
    if status == "done" and reported_actual:
        memory.add_sample(app.db, "habit", f"habit:{habit_id}", planned, reported_actual,
                          label=h["name"], ref=f"habit_log:{habit_id}:{date_str}")
        app.toast(f"Logged {reported_actual}m for {h['name']} (planned {planned}m) — calibration updated", "info")

    app.notify("habits_changed", {"action": "checkin", "id": habit_id, "date": date_str})
    return {"ok": True, "habit_id": habit_id, "status": status, "actual_minutes": reported_actual}
