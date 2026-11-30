"""
tasks_mgr.py — service layer for planning, scheduling, modifying, and calibrating tasks.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import memory, proposals_mgr
from .agents import task_agent
from .calendar import dt, tag_of
from .db import now_iso
from .scheduler import Scheduler, parse_deadline, hm, free_capacity_before


def find_conflicting_events(app, start, end, exclude_task_id: int = None, exclude_block_id: int = None) -> list:
    """Finds all calendar events and active other task blocks that overlap with [start, end]."""
    s_dt = dt(str(start)[:16]) if isinstance(start, str) else start
    e_dt = dt(str(end)[:16]) if isinstance(end, str) else end
    conflicts = []
    seen = set()

    # 1. Calendar events
    try:
        evs = app.events(max_age=30)
    except Exception:
        evs = []

    ex_block_ids = set()
    ex_event_ids = set()
    if exclude_block_id:
        ex_block_ids.add(int(exclude_block_id))
        brow = app.db.one("SELECT event_id FROM blocks WHERE id=?", (int(exclude_block_id),))
        if brow and brow.get("event_id"):
            ex_event_ids.add(brow["event_id"])
    if exclude_task_id:
        t_b_rows = app.db.q("SELECT id, event_id FROM blocks WHERE task_id=?", (int(exclude_task_id),))
        for r in t_b_rows:
            ex_block_ids.add(r["id"])
            if r.get("event_id"):
                ex_event_ids.add(r["event_id"])

    # Ignore calendar events belonging to done/cancelled tasks whose DB blocks were cleaned up
    inactive_brows = app.db.q(
        "SELECT b.id, b.event_id FROM blocks b JOIN tasks t ON t.id = b.task_id "
        "WHERE t.status IN ('done', 'cancelled') OR b.status IN ('done', 'removed')"
    )
    for r in inactive_brows:
        ex_block_ids.add(r["id"])
        if r.get("event_id"):
            ex_event_ids.add(r["event_id"])

    for e in evs:
        if e.get("all_day") or not e.get("start") or not e.get("end"):
            continue
        eid = e.get("id") or ""
        if eid and eid in ex_event_ids:
            continue
        kind, ref = tag_of(e)
        if kind == "block" and ref in ex_block_ids:
            continue
        try:
            ev_s = dt(e["start"])
            ev_e = dt(e["end"])
        except Exception:
            continue
        if ev_s < e_dt and ev_e > s_dt:
            key = (e.get("title"), ev_s.isoformat(), ev_e.isoformat())
            if key not in seen:
                seen.add(key)
                conflicts.append({
                    "title": e.get("title") or "Event",
                    "calendar": e.get("calendar") or "",
                    "start": ev_s,
                    "end": ev_e,
                    "source": "calendar",
                    "event_id": eid
                })

    # 2. Database blocks (active proposed or scheduled blocks on open tasks)
    rows = app.db.q(
        "SELECT b.*, t.title as task_title FROM blocks b JOIN tasks t ON t.id = b.task_id "
        "WHERE b.status IN ('proposed', 'scheduled') AND t.status IN ('draft', 'scheduled')"
    )
    for b in rows:
        if b["id"] in ex_block_ids:
            continue
        if exclude_task_id and b["task_id"] == int(exclude_task_id):
            continue
        if b.get("event_id") and (b["event_id"] in ex_event_ids or any(c.get("event_id") == b["event_id"] for c in conflicts)):
            continue
        try:
            bs = dt(b["start"])
            be = dt(b["end"])
        except Exception:
            continue
        if bs < e_dt and be > s_dt:
            b_title = b.get("title") or b.get("task_title") or "Planned Task"
            key = (b_title, bs.isoformat(), be.isoformat())
            if key not in seen:
                seen.add(key)
                conflicts.append({
                    "title": b_title,
                    "calendar": b.get("calendar") or "",
                    "start": bs,
                    "end": be,
                    "source": "block"
                })
    return conflicts


def find_nearest_free_slot(app, target_start, duration_minutes: int, exclude_task_id: int = None,
                           exclude_block_id: int = None, allow_off_hours: bool = False) -> tuple[datetime, datetime]:
    """Finds the closest non-overlapping free slot fitting duration_minutes (respecting work hours unless an off-hours slot is requested)."""
    from .scheduler import at
    s_dt = dt(str(target_start)[:16]) if isinstance(target_start, str) else target_start
    dur = max(15, int(duration_minutes or 30))
    e_dt = s_dt + timedelta(minutes=dur)
    now_dt = datetime.now()

    busy = app.busy(exclude_task_id=exclude_task_id, exclude_block_id=exclude_block_id)
    conflicts = find_conflicting_events(app, s_dt, e_dt, exclude_task_id=exclude_task_id, exclude_block_id=exclude_block_id)
    busy_overlap = any(bs < e_dt and be > s_dt for bs, be in busy)

    w = app.cfg.get("work", {})
    work_days = w.get("days", [0, 1, 2, 3, 4])
    ws = at(s_dt, w.get("day_start", "09:00"))
    we = at(s_dt, w.get("day_end", "19:00"))
    if we <= ws:
        we = ws.replace(hour=0, minute=0) + timedelta(days=1)
    is_target_workday = s_dt.weekday() in work_days or bool(w.get("weekend_if_needed", True))
    requested_off_hours = allow_off_hours or s_dt < ws or e_dt > we

    if (not conflicts and not busy_overlap and (requested_off_hours or is_target_workday)
            and s_dt >= now_dt - timedelta(minutes=5)):
        return s_dt, e_dt

    sch = Scheduler(app.cfg, busy=busy, now=now_dt)
    search_origin = max(s_dt, now_dt)
    candidates = []

    for day_offset in range(28):
        d_day = (search_origin + timedelta(days=day_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        is_work_day = d_day.weekday() in work_days
        if not requested_off_hours and not is_work_day and not w.get("weekend_if_needed", True):
            continue
        gaps = sch.gaps(d_day, allow_off_hours=requested_off_hours)
        for gs, ge in gaps:
            gap_dur = (ge - gs).total_seconds() / 60
            if gap_dur < dur:
                continue
            if gs <= s_dt and (s_dt + timedelta(minutes=dur)) <= ge and s_dt >= now_dt - timedelta(minutes=5):
                return s_dt, s_dt + timedelta(minutes=dur)
            elif gs >= s_dt:
                cand_s = gs
                cand_e = cand_s + timedelta(minutes=dur)
                dist = (cand_s - s_dt).total_seconds()
                candidates.append((dist, cand_s, cand_e))
            elif ge <= s_dt:
                cand_s = ge - timedelta(minutes=dur)
                cand_e = ge
                dist = (s_dt - cand_s).total_seconds() * 1.5
                candidates.append((dist, cand_s, cand_e))
            else:
                cand_s = ge - timedelta(minutes=dur)
                cand_e = ge
                dist = abs((cand_s - s_dt).total_seconds()) * 1.2
                candidates.append((dist, cand_s, cand_e))

        if candidates:
            break

    if candidates:
        candidates.sort(key=lambda x: x[0])
        return candidates[0][1], candidates[0][2]

    raise ValueError(f"No free working slot of {dur}m available near {s_dt.strftime('%Y-%m-%d %H:%M')}")


def _place_llm_planned_blocks(app, task_id: int, task_title: str, target_cal: str,
                              sub_keys: list, planned_blocks: list, busy: list,
                              load: dict, warnings: list, pinned: int = 0) -> set:
    """Validates and inserts LLM-chosen planned_blocks directly, nudging only colliding or past slots."""
    covered_sub_ids = set()
    if not isinstance(planned_blocks, list) or not planned_blocks:
        return covered_sub_ids

    now_dt = datetime.now()
    sub_by_key = {sk["key"]: sk for sk in sub_keys if sk.get("key") is not None}

    for i, pb in enumerate(planned_blocks):
        if not isinstance(pb, dict) or not pb.get("start"):
            continue
        sub_obj = None
        if pb.get("subtask_id") is not None and int(pb["subtask_id"]) in sub_by_key:
            sub_obj = sub_by_key[int(pb["subtask_id"])]
        elif pb.get("subtask_index") is not None:
            idx_1 = int(pb["subtask_index"])
            if 1 <= idx_1 <= len(sub_keys):
                sub_obj = sub_keys[idx_1 - 1]
        if sub_obj is None and sub_keys:
            sub_obj = sub_keys[min(i, len(sub_keys) - 1)]

        sub_ref = sub_obj["key"] if sub_obj else None
        default_dur = int(sub_obj["minutes"]) if sub_obj else 60

        try:
            s_dt = dt(str(pb["start"]).strip()[:16])
            if pb.get("end"):
                e_dt = dt(str(pb["end"]).strip()[:16])
                dur_m = max(15, int((e_dt - s_dt).total_seconds() // 60))
            else:
                dur_m = max(15, default_dur)
                e_dt = s_dt + timedelta(minutes=dur_m)
        except Exception as exc:
            warnings.append(f"Skipped invalid LLM slot ({pb.get('start')}): {exc}")
            continue

        # Accept the LLM's exact slot verbatim if it is not in the past and does not collide with calendar/local busy
        conflicts = find_conflicting_events(app, s_dt, e_dt, exclude_task_id=task_id)
        local_overlap = any(bs < e_dt and be > s_dt for bs, be in busy)
        if s_dt >= now_dt - timedelta(minutes=5) and not conflicts and not local_overlap:
            free_s, free_e = s_dt, e_dt
        else:
            try:
                # Pass allow_off_hours=True when nudging so LLM's chosen time-of-day stays respected
                free_s, free_e = find_nearest_free_slot(
                    app, max(s_dt, now_dt), dur_m, exclude_task_id=task_id, allow_off_hours=True
                )
                # Ensure nudged slot doesn't overlap previously placed LLM blocks of this same task
                while any(bs < free_e and be > free_s for bs, be in busy):
                    free_s, free_e = find_nearest_free_slot(
                        app, free_e + timedelta(minutes=10), dur_m, exclude_task_id=task_id, allow_off_hours=True
                    )
                reason = "conflict with existing event" if (conflicts or local_overlap) else "slot was in the past"
                warnings.append(
                    f"Adjusted LLM slot {s_dt.strftime('%Y-%m-%d %H:%M')} to "
                    f"{free_s.strftime('%Y-%m-%d %H:%M')}–{free_e.strftime('%H:%M')} ({reason})."
                )
            except Exception as exc:
                warnings.append(f"Could not place LLM slot ({pb.get('start')}): {exc}")
                continue

        if sub_ref is not None:
            covered_sub_ids.add(sub_ref)
        b_title = (pb.get("title") or "").strip() or (
            f"{task_title} ({sub_obj['title']})" if (sub_obj and len(sub_keys) > 1) else task_title
        )
        app.db.insert("blocks", {
            "task_id": task_id,
            "subtask_id": sub_ref,
            "start": free_s.strftime("%Y-%m-%dT%H:%M"),
            "end": free_e.strftime("%Y-%m-%dT%H:%M"),
            "status": "proposed",
            "calendar": target_cal,
            "event_id": "",
            "title": b_title,
            "pinned": pinned
        })
        busy.append((free_s, free_e))
        dk = free_s.strftime("%Y-%m-%d")
        load[dk] = load.get(dk, 0) + int((free_e - free_s).total_seconds() // 60)

    return covered_sub_ids


def submit_task_input(app, input_text: str, category: str = "", target_task_id: int = None,
                      on_trace=None, cancel_event=None) -> dict:
    """Runs the task agent to either edit/reschedule existing tasks or create & plan a new task."""
    from .llm import LLMCancelled
    app.notify("tasks_changed", {"action": "planning_started", "id": target_task_id or 0})

    stub = {
        "id": int(target_task_id) if target_task_id else 0,
        "target_task_id": int(target_task_id) if target_task_id else None,
        "input_text": input_text.strip(),
        "category": category.strip(),
    }
    plan, trace = task_agent.run(app, stub, on_trace=on_trace, cancel_event=cancel_event)
    if cancel_event and cancel_event.is_set():
        raise LLMCancelled("Stopped by user")

    # Mode A: Modify / reschedule existing task(s)
    if plan.get("mode") == "edit_existing":
        res = apply_task_edits(app, plan.get("edits") or [], reply=plan.get("reply") or "",
                               trace=trace, fallback_task_id=target_task_id)
        if on_trace:
            on_trace({"type": "final", "thought": res["reply"]})
        return res

    # Mode B: Create and plan a new task
    cal = memory.effective_multiplier(app.db, plan["category"])
    mult = float(cal["ratio"])
    scaled_subs = []
    for s in plan["subtasks"]:
        raw_m = max(15, int(s["minutes"]))
        scaled_m = max(15, int(round(raw_m * mult / 5.0) * 5))
        scaled_subs.append({
            "title": s["title"],
            "raw_minutes": raw_m,
            "minutes": scaled_m,
            "applied_mult": mult,
            "splittable": 0 if s.get("splittable") is False else 1,
            "notes": s.get("notes", ""),
        })
    total_est = sum(s["minutes"] for s in scaled_subs)

    task_id = app.db.insert("tasks", {
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "input_text": input_text.strip(),
        "title": plan["title"],
        "category": plan["category"],
        "summary": plan["summary"],
        "complexity": plan["complexity"],
        "estimate_minutes": total_est,
        "confidence": plan["confidence"],
        "deadline": plan["deadline"],
        "deadline_source": plan["deadline_source"],
        "priority": plan["priority"],
        "deep_work": 1 if plan["deep_work"] else 0,
        "prefs_json": plan["prefs"],
        "rationale": plan["rationale"],
        "files_json": plan["files"],
        "trace_json": trace,
        "status": "draft",
    })

    sub_keys = []
    for i, s in enumerate(scaled_subs):
        sid = app.db.insert("subtasks", {
            "task_id": task_id,
            "idx": i,
            "title": s["title"],
            "raw_minutes": s["raw_minutes"],
            "applied_mult": s["applied_mult"],
            "minutes": s["minutes"],
            "splittable": s.get("splittable", 1),
            "notes": s.get("notes", ""),
            "status": "todo"
        })
        sub_keys.append({
            "key": sid,
            "title": s["title"],
            "minutes": s["minutes"],
            "splittable": bool(s.get("splittable", 1)),
        })

    warnings = list(plan.get("warnings") or [])
    prefs = plan.get("prefs") or {}
    llm_blocks = prefs.get("planned_blocks") or prefs.get("fixed_blocks")
    target_cal = app.calendar_for(plan["category"])
    busy = app.busy(exclude_task_id=task_id)
    load = app.day_load(exclude_task_id=task_id)

    if plan.get("deadline"):
        dl_dt = parse_deadline(plan["deadline"])
        if dl_dt:
            cap = free_capacity_before(app.cfg, busy, load, dl_dt,
                                       include_weekends=bool(app.cfg.get("work", {}).get("weekend_if_needed", True)))
            if total_est > cap["free_minutes"]:
                warnings.append(
                    f"Deadline tightness: {total_est}m needed before {dl_dt.strftime('%Y-%m-%d %H:%M')}, "
                    f"~{cap['free_minutes']}m free across {cap['work_days']} day(s)."
                )

    covered_sub_ids = _place_llm_planned_blocks(
        app, task_id, plan["title"], target_cal, sub_keys, llm_blocks,
        busy, load, warnings, pinned=0
    )

    rem_subs = [sk for sk in sub_keys if sk["key"] not in covered_sub_ids]
    if rem_subs:
        sch = Scheduler(app.cfg, busy=busy, load=load)
        placement = sch.place(
            subtasks=rem_subs,
            deadline=plan["deadline"],
            earliest=prefs.get("earliest"),
            pref=prefs.get("preferred_time", "any"),
            max_block=prefs.get("max_block_minutes"),
            spread=prefs.get("spread", True)
        )
        for b in placement["blocks"]:
            app.db.insert("blocks", {
                "task_id": task_id,
                "subtask_id": b["key"],
                "start": b["start"],
                "end": b["end"],
                "status": "proposed",
                "calendar": target_cal,
                "event_id": "",
                "title": f"{plan['title']} ({b['title']})" if len(sub_keys) > 1 else plan["title"],
                "pinned": 0
            })
        warnings.extend(placement.get("warnings") or [])

    if warnings:
        app.db.update("tasks", task_id, {"warnings_json": warnings})

    app.notify("tasks_changed", {"action": "draft_ready", "id": task_id})
    return get_task_full(app, task_id)


def _clean_task_calendar_events(app, task_id: int, known_event_ids: list = None,
                                only_block_ids: set = None, preserve_block_ids: set = None) -> int:
    """Deletes Apple Calendar events associated with task_id (preserving kept blocks if specified)."""
    deleted = 0
    to_delete = set(known_event_ids or [])
    preserved_b = {int(bid) for bid in (preserve_block_ids or ())}
    preserved_e = set()

    block_rows = app.db.q("SELECT id, event_id FROM blocks WHERE task_id=?", (task_id,))
    for b in block_rows:
        if int(b["id"]) in preserved_b and b.get("event_id"):
            preserved_e.add(str(b["event_id"]).strip())

    if only_block_ids is not None:
        target_block_ids = {int(bid) for bid in only_block_ids} - preserved_b
        target_rows = [b for b in block_rows if int(b["id"]) in target_block_ids]
    else:
        target_block_ids = {int(b["id"]) for b in block_rows if b.get("id")} - preserved_b
        target_rows = [b for b in block_rows if int(b["id"]) not in preserved_b]

    for b in target_rows:
        if b.get("event_id"):
            to_delete.add(str(b["event_id"]).strip())

    try:
        events = app.events(max_age=10, refresh=True)
    except Exception:
        events = []

    for ev in events:
        eid = str(ev.get("id") or ev.get("item_id") or "").strip()
        if eid and eid in preserved_e:
            continue
        notes = str(ev.get("notes") or "")
        k, ref = tag_of(ev)
        if k == "block" and ref in preserved_b:
            continue

        matches = False
        if eid and eid in to_delete:
            matches = True
        elif f"Planner Task #{task_id}" in notes or f"planner:task={task_id}" in notes:
            matches = True
        elif k == "block" and ref in target_block_ids:
            matches = True

        if matches and eid:
            to_delete.add(eid)

    to_delete -= preserved_e
    for eid in to_delete:
        if not eid:
            continue
        try:
            if app.cal.delete(eid):
                deleted += 1
        except Exception:
            pass

    if deleted:
        app.note_cal_write()
    return deleted


def reschedule_task_blocks(app, task_id: int, earliest: str = None, preferred_time: str = None,
                           deadline: str = None, planned_blocks: list = None) -> dict:
    """Re-places remaining unfinished blocks of an existing task using LLM planned_blocks first, with deterministic fallback."""
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        raise ValueError(f"Task #{task_id} not found")

    prefs = json.loads(t.get("prefs_json") or "{}")
    if earliest is not None:
        if earliest:
            prefs["earliest"] = str(earliest).strip()
        else:
            prefs.pop("earliest", None)
    if preferred_time == "late":
        preferred_time = "night"
    if preferred_time in ("early_morning", "morning", "afternoon", "evening", "night", "any"):
        prefs["preferred_time"] = preferred_time
    new_dl = t.get("deadline") or ""
    if deadline is not None:
        raw_dl = str(deadline or "").strip()
        if not raw_dl:
            new_dl = ""
        else:
            parsed = parse_deadline(raw_dl)
            if not parsed:
                raise ValueError(f"Could not parse deadline: {raw_dl!r}")
            new_dl = parsed.strftime("%Y-%m-%dT%H:%M")

    app.db.update("tasks", task_id, {
        "prefs_json": prefs,
        "deadline": new_dl,
        "updated_at": now_iso()
    })

    subs = app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx, id", (task_id,))
    if subs and all(s.get("status") == "done" for s in subs):
        app.notify("tasks_changed", {"action": "rescheduled", "id": task_id})
        return get_task_full(app, task_id)

    all_blocks = app.db.q("SELECT * FROM blocks WHERE task_id=?", (task_id,))
    kept_done_blocks = [b for b in all_blocks if b.get("status") == "done"]
    del_block_ids = [b["id"] for b in all_blocks if b.get("status") != "done"]

    if del_block_ids:
        kept_bids = {int(kb["id"]) for kb in kept_done_blocks}
        _clean_task_calendar_events(app, task_id, only_block_ids=set(del_block_ids), preserve_block_ids=kept_bids)
        placeholders = ",".join("?" for _ in del_block_ids)
        app.db.x(f"DELETE FROM blocks WHERE id IN ({placeholders})", tuple(del_block_ids))

    if subs:
        sub_keys = [{"key": s["id"], "title": s["title"], "minutes": s["minutes"],
                     "splittable": bool(s.get("splittable", 1))}
                    for s in subs if s.get("status") != "done"]
    else:
        sub_keys = [{"key": None, "title": t["title"] or "Work", "minutes": max(30, int(t.get("estimate_minutes") or 60))}]

    busy = app.busy(exclude_task_id=task_id)
    load = app.day_load(exclude_task_id=task_id)
    for kb in kept_done_blocks:
        try:
            ks, ke = dt(kb["start"]), dt(kb["end"])
            busy.append((ks, ke))
            dk = ks.strftime("%Y-%m-%d")
            load[dk] = load.get(dk, 0) + int((ke - ks).total_seconds() // 60)
        except Exception:
            pass

    warnings = []
    target_cal = app.calendar_for(t["category"])
    covered_sub_ids = _place_llm_planned_blocks(
        app, task_id, t["title"], target_cal, sub_keys, planned_blocks,
        busy, load, warnings, pinned=0
    )

    rem_subs = [sk for sk in sub_keys if sk["key"] not in covered_sub_ids]
    if rem_subs:
        sch = Scheduler(app.cfg, busy=busy, load=load)
        placement = sch.place(
            subtasks=rem_subs,
            deadline=new_dl,
            earliest=prefs.get("earliest"),
            pref=prefs.get("preferred_time", "any"),
            max_block=prefs.get("max_block_minutes"),
            spread=prefs.get("spread", True)
        )
        warnings.extend(placement.get("warnings") or [])
        for b in placement["blocks"]:
            app.db.insert("blocks", {
                "task_id": task_id,
                "subtask_id": b["key"],
                "start": b["start"],
                "end": b["end"],
                "status": "proposed",
                "calendar": target_cal,
                "event_id": "",
                "title": f"{t['title']} ({b['title']})" if len(sub_keys) > 1 else t["title"],
                "pinned": 0
            })

    if new_dl:
        dl_dt = parse_deadline(new_dl)
        if dl_dt:
            needed = sum(s["minutes"] for s in sub_keys)
            cap = free_capacity_before(app.cfg, busy, load, dl_dt,
                                       include_weekends=bool(app.cfg.get("work", {}).get("weekend_if_needed", True)))
            if needed > cap["free_minutes"]:
                warnings.append(
                    f"Deadline tightness: {needed}m left before {dl_dt.strftime('%Y-%m-%d %H:%M')}, "
                    f"~{cap['free_minutes']}m free."
                )

    app.db.update("tasks", task_id, {"warnings_json": warnings})

    if t.get("status") == "scheduled":
        return schedule_task(app, task_id)

    app.notify("tasks_changed", {"action": "rescheduled", "id": task_id})
    return get_task_full(app, task_id)


def update_task_deadline(app, task_id: int, deadline: str, replan: bool = False) -> dict:
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        raise ValueError(f"Task #{task_id} not found")
    raw = str(deadline or "").strip()
    if not raw:
        dl_str = ""
    else:
        parsed = parse_deadline(raw)
        if not parsed:
            raise ValueError(f"Could not parse deadline: {raw!r}")
        dl_str = parsed.strftime("%Y-%m-%dT%H:%M")
    app.db.update("tasks", task_id, {
        "deadline": dl_str,
        "deadline_source": "user" if dl_str else "",
        "updated_at": now_iso()
    })
    if replan and dl_str:
        return reschedule_task_blocks(app, task_id, deadline=dl_str)
    app.notify("tasks_changed", {"action": "deadline_updated", "id": task_id})
    return get_task_full(app, task_id)


def apply_task_edits(app, edits: list, reply: str = "", trace: list = None,
                     fallback_task_id: int = None) -> dict:
    """Executes one or more agent-requested edits on existing tasks/blocks."""
    last_tid = int(fallback_task_id) if fallback_task_id else None
    applied = []
    errors = []

    def _to_int(val):
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    for e in edits:
        if not isinstance(e, dict):
            continue
        action = str(e.get("action") or "move_block").strip().lower()
        tid = int(fallback_task_id) if fallback_task_id else _to_int(e.get("task_id"))
        bid = _to_int(e.get("block_id"))

        if e.get("block_id") is not None and bid is None:
            errors.append(f"Invalid block_id: {e.get('block_id')!r}")
            continue

        if bid is not None:
            b_row = app.db.one("SELECT id, task_id FROM blocks WHERE id=?", (bid,))
            if not b_row:
                errors.append(f"Block #{bid} not found")
                continue
            if fallback_task_id and b_row["task_id"] != int(fallback_task_id):
                errors.append(f"Block #{bid} belongs to Task #{b_row['task_id']}, not Task #{fallback_task_id}")
                continue
            if tid is None:
                tid = b_row["task_id"]
            elif b_row["task_id"] != tid and action != "swap_blocks":
                errors.append(f"Block #{bid} belongs to Task #{b_row['task_id']}, not Task #{tid}")
                continue

        if tid is not None:
            last_tid = tid

        try:
            if action == "move_block":
                b = None
                if bid is not None:
                    b = app.db.one("SELECT * FROM blocks WHERE id=?", (bid,))
                elif tid is not None:
                    b_list = app.db.q("SELECT * FROM blocks WHERE task_id=? ORDER BY start", (tid,))
                    if len(b_list) == 1:
                        b = b_list[0]
                    elif b_list:
                        errors.append(f"move_block requires a valid block_id when Task #{tid} has {len(b_list)} blocks")
                        continue
                if b and e.get("new_start"):
                    ns = str(e["new_start"]).strip()[:16]
                    if len(ns) == 10:
                        ns += "T09:00"
                    if e.get("new_end"):
                        ne = str(e["new_end"]).strip()[:16]
                    else:
                        dur = dt(b["end"]) - dt(b["start"])
                        ne = (dt(ns) + dur).strftime("%Y-%m-%dT%H:%M")
                    moved = move_block(app, b["id"], ns, ne)
                    if e.get("deadline") and tid:
                        update_task_deadline(app, tid, e["deadline"])
                    final_s = moved.get("start") if moved else ns
                    final_e = moved.get("end") if moved else ne
                    note = " (adjusted to nearest free slot)" if final_s != ns else ""
                    applied.append(f"Moved block #{b['id']} to {final_s}–{final_e}{note}")
                else:
                    errors.append("move_block missing target block or new_start")

            elif action == "reschedule_task":
                if not tid:
                    errors.append("reschedule_task requires a valid task_id")
                    continue
                reschedule_task_blocks(
                    app, tid,
                    earliest=e.get("earliest"),
                    preferred_time=e.get("preferred_time"),
                    deadline=e.get("deadline"),
                    planned_blocks=e.get("planned_blocks")
                )
                applied.append(f"Rescheduled task #{tid}")

            elif action == "update_deadline":
                if not tid:
                    errors.append("update_deadline requires a valid task_id")
                    continue
                update_task_deadline(app, tid, e.get("deadline") or "")
                applied.append(f"Updated deadline of task #{tid}")

            elif action == "rename_task":
                if not tid or not e.get("title"):
                    errors.append("rename_task requires valid task_id and title")
                    continue
                rename_task(app, tid, str(e["title"]))
                applied.append(f"Renamed task #{tid}")

            elif action == "delete_task":
                if not tid:
                    errors.append("delete_task requires a valid task_id")
                    continue
                t_del = app.db.one("SELECT id, title FROM tasks WHERE id=?", (tid,))
                if not t_del:
                    errors.append(f"Task #{tid} not found")
                    continue
                pid = proposals_mgr.create_proposal(
                    app, "task_agent",
                    f"Confirm delete: Task #{tid} ({t_del['title']})",
                    reply or "Deletion requested via chat.",
                    [{"type": "delete_task", "task_id": tid}]
                )
                applied.append(
                    f"Created Inbox confirmation proposal #{pid} to delete Task #{tid}"
                    if pid else f"Pending confirmation already exists to delete Task #{tid}"
                )

            elif action == "remove_block":
                if bid is None:
                    errors.append("remove_block requires a valid block_id")
                    continue
                pid = proposals_mgr.create_proposal(
                    app, "task_agent",
                    f"Confirm remove: Block #{bid}",
                    reply or "Block removal requested via chat.",
                    [{"type": "remove_block", "block_id": bid}]
                )
                applied.append(
                    f"Created Inbox confirmation proposal #{pid} to remove Block #{bid}"
                    if pid else f"Pending confirmation already exists to remove Block #{bid}"
                )

            elif action in ("remove_subtask", "delete_subtask"):
                if not tid:
                    errors.append("remove_subtask requires a valid task_id")
                    continue
                sid = _to_int(e.get("subtask_id"))
                sidx = _to_int(e.get("subtask_index") or e.get("index"))
                stitle = e.get("title") or e.get("subtask_title") or ""
                if sid is None and sidx is None and not str(stitle).strip():
                    errors.append("remove_subtask requires subtask_id, subtask_index, or title")
                    continue
                rem_res = remove_subtask(app, tid, subtask_id=sid, index=sidx, title_query=stitle)
                applied.append(f"Removed subtask '{rem_res.get('removed_title', '')}' from task #{tid}")

            elif action == "add_block" and tid and e.get("new_start"):
                t_row = app.db.one("SELECT * FROM tasks WHERE id=?", (tid,))
                if not t_row:
                    errors.append(f"Task #{tid} not found")
                    continue
                ns = str(e["new_start"]).strip()[:16]
                if len(ns) == 10:
                    ns += "T09:00"
                ne = str(e.get("new_end") or "").strip()[:16]
                if not ne:
                    ne = (dt(ns) + timedelta(minutes=60)).strftime("%Y-%m-%dT%H:%M")
                s_dt, e_dt = dt(ns), dt(ne)
                dur_m = max(15, int((e_dt - s_dt).total_seconds() // 60))
                free_s, free_e = find_nearest_free_slot(app, s_dt, dur_m, exclude_task_id=tid)
                if free_s != s_dt:
                    app.toast(
                        f"Adjusted new block to {free_s.strftime('%H:%M')}–{free_e.strftime('%H:%M')} "
                        "to fit working hours/free time",
                        "info"
                    )
                ns = free_s.strftime("%Y-%m-%dT%H:%M")
                ne = free_e.strftime("%Y-%m-%dT%H:%M")
                b_title = str(e.get("title") or t_row["title"] or "Work block").strip()
                target_cal = app.calendar_for(t_row["category"])
                app.db.insert("blocks", {
                    "task_id": tid,
                    "subtask_id": None,
                    "start": ns,
                    "end": ne,
                    "status": "proposed",
                    "calendar": target_cal,
                    "event_id": "",
                    "title": b_title,
                    "pinned": 1
                })
                if t_row.get("status") == "scheduled":
                    schedule_task(app, tid)
                realign_task_subtask_order(app, tid)
                applied.append(f"Added block to task #{tid} ({ns}–{ne})")

            elif action == "swap_blocks":
                other_bid = _to_int(e.get("other_block_id"))
                if bid is None or other_bid is None:
                    errors.append("swap_blocks requires numeric block_id and other_block_id")
                    continue
                swap_res = swap_blocks(app, bid, other_bid)
                applied.append(swap_res.get("summary") or f"Swapped block #{bid} with block #{other_bid}")

            elif action in ("cascade_subtasks", "cascade_from_block"):
                if not tid:
                    errors.append("cascade requires a valid task_id")
                    continue
                reschedule_task_blocks(app, tid, earliest=e.get("new_start") or e.get("earliest"))
                applied.append(f"Rescheduled subtasks in sequential order for task #{tid}")

            elif action in ("realign_subtasks", "reorder_subtasks"):
                if not tid:
                    errors.append("realign_subtasks requires a valid task_id")
                    continue
                changed = realign_task_subtask_order(app, tid)
                applied.append(f"Realigned {len(changed)} subtask block(s) in sequential order for task #{tid}")

            else:
                errors.append(f"Unsupported or incomplete edit action: {action}")
        except Exception as exc:
            errors.append(f"{action} failed: {exc}")

    t_row = app.db.one("SELECT id, title FROM tasks WHERE id=?", (last_tid,)) if last_tid else None
    if last_tid and trace and t_row:
        app.db.update("tasks", last_tid, {"trace_json": trace, "updated_at": now_iso()})

    if t_row and reply:
        import re
        real_title = t_row["title"]
        if fallback_task_id:
            reply = re.sub(r"Task #\d+\s*(\([^)]+\))?", f"Task #{last_tid} ({real_title})", reply)
        else:
            def _fix_task_mention(m):
                claimed = m.group(1).strip()
                if claimed.lower() != real_title.lower() and not real_title.lower().startswith(claimed.lower()[:15]):
                    return f"Task #{last_tid} ({real_title})"
                return m.group(0)
            reply = re.sub(rf"Task #{last_tid}\s*\(([^)]+)\)", _fix_task_mention, reply, flags=re.IGNORECASE)

    if not applied and errors:
        msg = "; ".join(errors)
        app.toast(msg, "warning")
    else:
        msg = (reply or "; ".join(applied)) if applied else "No edits executed"
        if errors:
            msg = f"{msg} (warnings: {'; '.join(errors)})"
        app.toast(msg, "warning" if errors else ("success" if applied else "info"))
    app.notify("tasks_changed", {"action": "edited", "id": last_tid, "reply": msg})
    app.notify("events_changed", {"action": "edited", "id": last_tid})
    return {
        "mode": "edit_existing",
        "reply": msg,
        "applied": applied,
        "errors": errors,
        "task_id": last_tid,
        "task": get_task_full(app, last_tid) if last_tid else None
    }


def get_task_full(app, task_id: int) -> dict:
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        return None
    subs = app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx", (task_id,))
    blocks = app.db.q("SELECT * FROM blocks WHERE task_id=? ORDER BY start", (task_id,))
    sample = app.db.one("SELECT actual FROM samples WHERE kind='task' AND ref=? ORDER BY id DESC LIMIT 1",
                        (f"task:{task_id}",))
    d = dict(t)
    d["prefs"] = json.loads(t.get("prefs_json") or "{}")
    d["files"] = json.loads(t.get("files_json") or "[]")
    d["warnings"] = json.loads(t.get("warnings_json") or "[]")
    d["trace"] = json.loads(t.get("trace_json") or "[]")
    d["subtasks"] = subs
    d["blocks"] = blocks
    d["logged_actual_minutes"] = sample["actual"] if sample else None
    return d


def schedule_task(app, task_id: int) -> dict:
    """Approves proposed blocks and writes them as events to Apple Calendar."""
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        raise ValueError(f"Task #{task_id} not found")

    target_cal = app.calendar_for(t["category"])
    app.cal.ensure(target_cal)

    blocks = app.db.q(
        "SELECT * FROM blocks WHERE task_id=? AND status IN ('proposed', 'scheduled') ORDER BY start",
        (task_id,)
    )
    if not blocks:
        raise ValueError("No blocks to schedule")

    written_events = 0
    failed_events = 0
    for b in blocks:
        notes = f"Planner Task #{task_id}: {t['title']}\n"
        if t.get("deadline"):
            notes += f"Deadline: {t['deadline']}\n"
        notes += f"\nplanner:block={b['id']}"

        event_id = b.get("event_id") or ""
        try:
            if event_id:
                app.cal.update(event_id, title=b["title"], start=b["start"], end=b["end"],
                               calendar=target_cal, notes=notes)
            else:
                ev = app.cal.create(calendar=target_cal, title=b["title"],
                                    start=b["start"], end=b["end"], notes=notes)
                event_id = ev.get("id") or ""
            app.db.update("blocks", b["id"], {"event_id": event_id, "status": "scheduled"})
            written_events += 1
        except Exception as e:
            failed_events += 1
            app.toast(f"Error creating event for block #{b['id']}: {e}", "warning")

    if written_events:
        app.note_cal_write()
    has_sched = bool(app.db.one("SELECT id FROM blocks WHERE task_id=? AND status='scheduled'", (task_id,)))
    if has_sched:
        app.db.update("tasks", task_id, {"status": "scheduled", "updated_at": now_iso()})
    if failed_events and not written_events:
        app.toast(f"Could not write calendar events for #{task_id} '{t['title']}'", "error")
    elif failed_events:
        app.toast(f"Partially scheduled #{task_id}: {written_events} ok, {failed_events} failed", "warning")
    else:
        app.toast(f"Scheduled #{task_id} '{t['title']}' ({written_events} calendar events written)", "success")
    app.notify("tasks_changed", {"action": "scheduled", "id": task_id})
    app.notify("events_changed", {"action": "scheduled", "id": task_id})
    return get_task_full(app, task_id)


def _find_live_event_for_block(app, block_id: int, event_id: str = "") -> dict | None:
    try:
        evs = app.events(max_age=30)
    except Exception:
        evs = []
    for e in evs:
        k, ref = tag_of(e)
        if k == "block" and ref == int(block_id):
            return e
    if event_id:
        for e in evs:
            if e.get("id") == event_id or e.get("item_id") == event_id or e.get("ext_id") == event_id:
                return e
    return None


def _sync_block_event(app, block_row: dict, old_start: str = None) -> dict | None:
    """Reliably updates (or creates if missing on a scheduled task) the Apple Calendar event for a block."""
    if not block_row:
        return None
    bid = int(block_row["id"])
    tid = int(block_row["task_id"])
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (tid,))
    event_id = (block_row.get("event_id") or "").strip()
    live_ev = _find_live_event_for_block(app, bid, event_id)

    notes = f"Planner Task #{tid}: {t['title'] if t else block_row['title']}\n"
    if t and t.get("deadline"):
        notes += f"Deadline: {t['deadline']}\n"
    notes += f"\nplanner:block={bid}"
    target_cal = block_row.get("calendar") or (app.calendar_for(t["category"]) if t else "Calendar")

    if live_ev or event_id:
        eid = (live_ev.get("id") if live_ev else None) or event_id
        occ = (live_ev.get("occurrence") or live_ev.get("start")) if live_ev else (old_start or block_row.get("start"))
        item_id = live_ev.get("item_id") if live_ev else None
        ext_id = live_ev.get("ext_id") if live_ev else None
        try:
            ev = app.cal.update(
                eid,
                occurrence=occ,
                item_id=item_id,
                ext_id=ext_id,
                title=block_row["title"],
                start=block_row["start"],
                end=block_row["end"],
                notes=notes
            )
            new_eid = (ev or {}).get("id") or eid
            if new_eid and new_eid != event_id:
                app.db.update("blocks", bid, {"event_id": new_eid})
            app.note_cal_write()
            return ev
        except Exception:
            pass

    if block_row.get("status") == "scheduled" or (t and t.get("status") == "scheduled"):
        try:
            app.cal.ensure(target_cal)
            ev = app.cal.create(
                calendar=target_cal,
                title=block_row["title"],
                start=block_row["start"],
                end=block_row["end"],
                notes=notes
            )
            new_eid = (ev or {}).get("id") or ""
            app.db.update("blocks", bid, {"event_id": new_eid, "status": "scheduled"})
            app.note_cal_write()
            return ev
        except Exception as e:
            app.toast(f"Failed to sync calendar event for block #{bid}: {e}", "warning")
    return None


def realign_task_subtask_order(app, task_id: int) -> list:
    """Ensures that all unfinished subtask blocks of a task follow strict sequential subtask order (idx 0, 1, 2...) chronologically."""
    if not task_id:
        return []
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (int(task_id),))
    if not t:
        return []
    subs = app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx, id", (int(task_id),))
    if len(subs) <= 1:
        return []

    sub_by_id = {s["id"]: s for s in subs}
    blocks = app.db.q(
        "SELECT * FROM blocks WHERE task_id=? AND status NOT IN ('done', 'removed') ORDER BY start, end, id",
        (int(task_id),)
    )
    if not blocks:
        return []

    todo_subs = [s for s in subs if s.get("status") != "done"]
    if not todo_subs:
        return []

    active_blocks = []
    for b in blocks:
        sid = b.get("subtask_id")
        sub = sub_by_id.get(sid) if sid else None
        active_blocks.append((b, sub))

    # Map chronological blocks to sequential todo subtasks by cumulative planned minutes
    # so split subtasks keep N consecutive blocks attached to the same subtask.
    ordered_subs = []
    sub_idx = 0
    rem_in_sub = int(todo_subs[0].get("minutes") or 60)
    for idx_b, (b, _) in enumerate(active_blocks):
        ordered_subs.append(todo_subs[sub_idx])
        try:
            b_dur = max(15, int((dt(b["end"]) - dt(b["start"])).total_seconds() // 60))
        except Exception:
            b_dur = rem_in_sub
        rem_in_sub -= b_dur
        blocks_left_after = len(active_blocks) - idx_b - 1
        subs_left_after = len(todo_subs) - sub_idx - 1
        if subs_left_after > 0 and (rem_in_sub <= 10 or blocks_left_after <= subs_left_after):
            sub_idx += 1
            rem_in_sub = int(todo_subs[sub_idx].get("minutes") or 60)

    task_title = (t.get("title") or t.get("input_text") or "Task").strip()

    updated = []
    for (b, old_sub), new_sub in zip(active_blocks, ordered_subs):
        new_title = f"{task_title} ({new_sub['title']})"
        if b.get("subtask_id") != new_sub["id"] or b.get("title") != new_title:
            app.db.update("blocks", b["id"], {
                "subtask_id": new_sub["id"],
                "title": new_title
            })
            updated_b = app.db.one("SELECT * FROM blocks WHERE id=?", (b["id"],))
            _sync_block_event(app, updated_b, old_start=b["start"])
            updated.append({
                "block_id": b["id"],
                "start": b["start"],
                "end": b["end"],
                "old_subtask": old_sub["title"] if old_sub else "",
                "new_subtask": new_sub["title"],
                "title": new_title
            })
    return updated


def move_block(app, block_id: int, new_start: str, new_end: str, preserve_subtask_order: bool = True,
               auto_nudge: bool = True) -> dict:
    b = app.db.one("SELECT * FROM blocks WHERE id=?", (block_id,))
    if not b:
        raise ValueError(f"Block #{block_id} not found")

    old_start = b["start"]
    try:
        s_dt = datetime.fromisoformat(str(new_start)[:16])
        e_dt = datetime.fromisoformat(str(new_end)[:16])
    except ValueError:
        raise ValueError("Invalid start/end timestamp (expected YYYY-MM-DDTHH:MM)")
    if e_dt <= s_dt:
        raise ValueError("A block must end after it starts")

    dur_mins = max(15, int((e_dt - s_dt).total_seconds() // 60))
    if auto_nudge:
        conflicts = find_conflicting_events(app, s_dt, e_dt, exclude_block_id=block_id)
        if conflicts:
            free_s, free_e = find_nearest_free_slot(app, s_dt, dur_mins, exclude_block_id=block_id)
            if free_s != s_dt:
                c_names = ", ".join(c["title"] for c in conflicts[:2])
                s_dt, e_dt = free_s, free_e
                app.toast(f"Shifted block to {s_dt.strftime('%H:%M')}–{e_dt.strftime('%H:%M')} to avoid conflict with '{c_names}'", "info")

    ns_clean = s_dt.strftime("%Y-%m-%dT%H:%M")
    ne_clean = e_dt.strftime("%Y-%m-%dT%H:%M")

    app.db.update("blocks", block_id, {
        "start": ns_clean,
        "end": ne_clean,
        "pinned": 1
    })

    updated_b = app.db.one("SELECT * FROM blocks WHERE id=?", (block_id,))
    _sync_block_event(app, updated_b, old_start=old_start)

    realigned = []
    if preserve_subtask_order and b.get("task_id"):
        realigned = realign_task_subtask_order(app, b["task_id"])

    app.notify("tasks_changed", {"action": "block_moved", "id": b["task_id"], "realigned": len(realigned)})
    app.notify("events_changed", {"action": "block_moved", "id": b["task_id"]})
    out = app.db.one("SELECT * FROM blocks WHERE id=?", (block_id,))
    if out is not None:
        out = dict(out)
        out["realigned"] = realigned
    return out


def swap_blocks(app, block_a_id, block_b_id) -> dict:
    """Swaps the scheduled time slots of two blocks (across different tasks or within the same task) and preserves sequential subtask order."""
    def _resolve_block(val):
        if val is None:
            return None
        try:
            b = app.db.one("SELECT * FROM blocks WHERE id=?", (int(val),))
            if b:
                return b
        except (ValueError, TypeError):
            pass
        s_val = str(val).strip()
        if s_val:
            return app.db.one("SELECT * FROM blocks WHERE event_id=?", (s_val,))
        return None

    ba = _resolve_block(block_a_id)
    bb = _resolve_block(block_b_id)
    if not ba or not bb:
        raise ValueError("Both blocks must exist to swap their slots")
    if ba["id"] == bb["id"]:
        raise ValueError("Cannot swap a block with itself")

    old_a_start = ba["start"]
    old_b_start = bb["start"]
    sa_dt, ea_dt = dt(ba["start"]), dt(ba["end"])
    sb_dt, eb_dt = dt(bb["start"]), dt(bb["end"])
    dur_a = ea_dt - sa_dt
    dur_b = eb_dt - sb_dt

    # Order the two blocks chronologically as (first, second) so adjacent/same-day blocks of different durations never overlap after swapping
    if sa_dt <= sb_dt:
        first_is_a = True
        s1, e1, d1 = sa_dt, ea_dt, dur_a
        s2, e2, d2 = sb_dt, eb_dt, dur_b
    else:
        first_is_a = False
        s1, e1, d1 = sb_dt, eb_dt, dur_b
        s2, e2, d2 = sa_dt, ea_dt, dur_a

    # The later block (2) moves to the earlier block's start (s1)
    new_2_start_dt = s1
    new_2_end_dt = s1 + d2

    # The earlier block (1) moves to the later block's slot; if they are adjacent or would overlap, place block 1 right after block 2's new end
    gap = s2 - e1
    if s1.date() == s2.date() and (abs(gap.total_seconds()) <= 900 or new_2_end_dt > s2):
        preserved_gap = gap if gap.total_seconds() > 0 else timedelta(0)
        new_1_start_dt = new_2_end_dt + preserved_gap
    else:
        new_1_start_dt = s2
    new_1_end_dt = new_1_start_dt + d1

    if first_is_a:
        new_a_start, new_a_end = new_1_start_dt.strftime("%Y-%m-%dT%H:%M"), new_1_end_dt.strftime("%Y-%m-%dT%H:%M")
        new_b_start, new_b_end = new_2_start_dt.strftime("%Y-%m-%dT%H:%M"), new_2_end_dt.strftime("%Y-%m-%dT%H:%M")
    else:
        new_b_start, new_b_end = new_1_start_dt.strftime("%Y-%m-%dT%H:%M"), new_1_end_dt.strftime("%Y-%m-%dT%H:%M")
        new_a_start, new_a_end = new_2_start_dt.strftime("%Y-%m-%dT%H:%M"), new_2_end_dt.strftime("%Y-%m-%dT%H:%M")

    app.db.update("blocks", ba["id"], {"start": new_a_start, "end": new_a_end, "pinned": 1})
    app.db.update("blocks", bb["id"], {"start": new_b_start, "end": new_b_end, "pinned": 1})

    # If swapping two blocks of the SAME task, also swap their subtask order (idx) so realign does not undo the user's explicit swap
    realigned_a, realigned_b = [], []
    if ba.get("task_id") and ba.get("task_id") == bb.get("task_id"):
        if ba.get("subtask_id") and bb.get("subtask_id") and ba["subtask_id"] != bb["subtask_id"]:
            sub_a = app.db.one("SELECT * FROM subtasks WHERE id=?", (int(ba["subtask_id"]),))
            sub_b = app.db.one("SELECT * FROM subtasks WHERE id=?", (int(bb["subtask_id"]),))
            if sub_a and sub_b:
                app.db.update("subtasks", sub_a["id"], {"idx": sub_b.get("idx", 0)})
                app.db.update("subtasks", sub_b["id"], {"idx": sub_a.get("idx", 0)})
        _sync_block_event(app, app.db.one("SELECT * FROM blocks WHERE id=?", (ba["id"],)), old_start=old_a_start)
        _sync_block_event(app, app.db.one("SELECT * FROM blocks WHERE id=?", (bb["id"],)), old_start=old_b_start)
    else:
        _sync_block_event(app, app.db.one("SELECT * FROM blocks WHERE id=?", (ba["id"],)), old_start=old_a_start)
        _sync_block_event(app, app.db.one("SELECT * FROM blocks WHERE id=?", (bb["id"],)), old_start=old_b_start)
        if ba.get("task_id"):
            realigned_a = realign_task_subtask_order(app, ba["task_id"])
        if bb.get("task_id"):
            realigned_b = realign_task_subtask_order(app, bb["task_id"])

    ba_final = app.db.one("SELECT * FROM blocks WHERE id=?", (ba["id"],))
    bb_final = app.db.one("SELECT * FROM blocks WHERE id=?", (bb["id"],))
    summary = f"Swapped '{ba_final['title']}' ({new_a_start.replace('T', ' ')}) ⇄ '{bb_final['title']}' ({new_b_start.replace('T', ' ')})"
    app.toast(summary, "success")
    app.notify("tasks_changed", {"action": "blocks_swapped", "a": ba["id"], "b": bb["id"]})
    app.notify("events_changed", {"action": "blocks_swapped", "a": ba["id"], "b": bb["id"]})
    return {
        "ok": True,
        "summary": summary,
        "block_a": ba_final,
        "block_b": bb_final,
        "realigned": realigned_a + realigned_b
    }


def cascade_task_from_block(app, task_id: int = None, block_id=None, earliest_start: str = None, event_id: str = None) -> dict:
    """Pushes a subtask block (e.g. when the previous subtask overran its slot) and cascades all subsequent subtasks forward in strict sequential order."""
    target_block = None
    if block_id is not None:
        try:
            target_block = app.db.one("SELECT * FROM blocks WHERE id=?", (int(block_id),))
        except (ValueError, TypeError):
            target_block = app.db.one("SELECT * FROM blocks WHERE event_id=?", (str(block_id).strip(),))
        if target_block and not task_id:
            task_id = target_block["task_id"]

    if not target_block and event_id:
        target_block = app.db.one("SELECT * FROM blocks WHERE event_id=?", (str(event_id).strip(),))
        if target_block and not task_id:
            task_id = target_block["task_id"]

    if not task_id:
        raise ValueError("task_id or block_id is required")

    t = app.db.one("SELECT * FROM tasks WHERE id=?", (int(task_id),))
    if not t:
        raise ValueError(f"Task #{task_id} not found")

    # First ensure all existing blocks of this task have sequential subtask assignments
    realign_task_subtask_order(app, int(task_id))

    all_blocks = app.db.q("SELECT * FROM blocks WHERE task_id=? AND status!='removed' ORDER BY start, end, id", (int(task_id),))
    if not all_blocks:
        raise ValueError(f"Task #{task_id} has no blocks to cascade")

    if not target_block:
        target_block = all_blocks[0]
    else:
        target_block = app.db.one("SELECT * FROM blocks WHERE id=?", (target_block["id"],)) or all_blocks[0]

    old_target_start = target_block["start"]
    dur_mins = max(15, int((dt(target_block["end"]) - dt(target_block["start"])).total_seconds() // 60))
    last_block_end = max(dt(b["end"]) for b in all_blocks)

    # Determine where the newly added replacement slot at the end of the chain should start searching:
    # By shifting target_block's slot to the next free slot after the chain (or after earliest_start) and realigning,
    # Subtask k moves into Block k+1's slot, Subtask k+1 moves into Block k+2's slot, and the last subtask lands in the new slot!
    if earliest_start:
        es_str = str(earliest_start).strip()[:16]
        if len(es_str) == 10:
            es_str += "T09:00"
        search_from_dt = max(dt(es_str), datetime.now())
    else:
        search_from_dt = max(last_block_end, dt(target_block["end"]), datetime.now())

    # Build busy intervals from all calendar events + all other blocks (including the other blocks of this task!)
    busy = app.busy(exclude_task_id=int(task_id))
    load = app.day_load(exclude_task_id=int(task_id))
    for ob in all_blocks:
        if ob["id"] == target_block["id"]:
            continue
        s_ob, e_ob = dt(ob["start"]), dt(ob["end"])
        busy.append((s_ob, e_ob))
        day_k = s_ob.strftime("%Y-%m-%d")
        load[day_k] = load.get(day_k, 0) + int((e_ob - s_ob).total_seconds() // 60)

    # Also block target_block's old slot so we don't place right back into the overrun slot
    busy.append((dt(target_block["start"]), dt(target_block["end"])))

    # Block time before search_from_dt on its starting day
    day_floor = search_from_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if search_from_dt > day_floor:
        busy.append((day_floor, search_from_dt))

    prefs = json.loads(t.get("prefs_json") or "{}")
    sch = Scheduler(app.cfg, busy=busy, load=load)
    placement = sch.place(
        subtasks=[{"key": target_block.get("subtask_id"), "title": target_block["title"], "minutes": dur_mins}],
        deadline=t.get("deadline"),
        earliest=search_from_dt.strftime("%Y-%m-%d"),
        pref=prefs.get("preferred_time", "any"),
        max_block=max(dur_mins, int(prefs.get("max_block_minutes") or 120)),
        spread=False
    )

    if not placement["blocks"]:
        raise ValueError("No free slot found on the calendar to cascade into")

    new_slot = placement["blocks"][0]
    app.db.update("blocks", target_block["id"], {
        "start": new_slot["start"],
        "end": new_slot["end"],
        "pinned": 1
    })
    updated_target = app.db.one("SELECT * FROM blocks WHERE id=?", (target_block["id"],))
    _sync_block_event(app, updated_target, old_start=old_target_start)

    # Now realign all blocks of the task chronologically so Subtask k -> Slot k+1, Subtask k+1 -> Slot k+2, ..., Last Subtask -> New Slot!
    realigned = realign_task_subtask_order(app, int(task_id))

    summary = (
        f"Cascaded subtasks in sequential order · added slot {new_slot['start'].replace('T', ' ')}–{new_slot['end'][11:16]} "
        f"and shifted {len(realigned)} block(s)"
    )
    app.toast(summary, "success")
    app.notify("tasks_changed", {"action": "cascaded", "id": int(task_id)})
    app.notify("events_changed", {"action": "cascaded", "id": int(task_id)})
    return {
        "ok": True,
        "summary": summary,
        "realigned": realigned,
        "task": get_task_full(app, int(task_id))
    }


def remove_block(app, block_id: int) -> bool:
    b = app.db.one("SELECT * FROM blocks WHERE id=?", (block_id,))
    if not b:
        return False

    if b.get("event_id"):
        try:
            app.cal.delete(b["event_id"])
            app.note_cal_write()
        except Exception:
            pass

    app.db.x("DELETE FROM blocks WHERE id=?", (block_id,))
    app.notify("tasks_changed", {"action": "block_removed", "id": b["task_id"]})
    return True


def remove_subtask(app, task_id: int, subtask_id: int = None, index: int = None, title_query: str = None) -> dict:
    """Removes a subtask and any linked calendar blocks from a task, updating indices and total estimate."""
    tid = int(task_id)
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        raise ValueError(f"Task #{tid} not found")

    subs = app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx, id", (tid,))
    target = None
    if subtask_id is not None:
        sid = int(subtask_id)
        target = next((s for s in subs if int(s["id"]) == sid), None)
    elif index is not None:
        idx_1 = int(index)
        if 1 <= idx_1 <= len(subs):
            target = subs[idx_1 - 1]
    if target is None and title_query:
        q = str(title_query).strip().lower()
        target = next((s for s in subs if q and q in (s.get("title") or "").lower()), None)

    if not target:
        raise ValueError(f"Matching subtask not found on Task #{tid}")

    sid = int(target["id"])
    removed_title = target.get("title") or f"Subtask #{sid}"

    linked_blocks = app.db.q("SELECT * FROM blocks WHERE task_id=? AND subtask_id=?", (tid, sid))
    for b in linked_blocks:
        if b.get("event_id"):
            try:
                app.cal.delete(b["event_id"])
                app.note_cal_write()
            except Exception:
                pass
        app.db.x("DELETE FROM blocks WHERE id=?", (b["id"],))

    app.db.x("DELETE FROM subtasks WHERE id=?", (sid,))
    rem_subs = app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx, id", (tid,))
    for new_i, rs in enumerate(rem_subs):
        if rs.get("idx") != new_i:
            app.db.update("subtasks", rs["id"], {"idx": new_i})

    new_est = sum(int(rs.get("minutes") or 0) for rs in rem_subs)
    updates = {"estimate_minutes": new_est, "updated_at": now_iso()}
    if rem_subs and all(rs.get("status") == "done" for rs in rem_subs):
        updates["status"] = "done"
    elif not rem_subs and not app.db.q("SELECT id FROM blocks WHERE task_id=? AND status='scheduled'", (tid,)):
        if t.get("status") == "scheduled":
            updates["status"] = "draft"
    app.db.update("tasks", tid, updates)

    app.db.log("subtask_removed", f"Removed subtask '{removed_title}' from task #{tid}")
    app.notify("tasks_changed", {"action": "subtask_removed", "id": tid, "subtask_id": sid})
    app.notify("events_changed", {"action": "subtask_removed", "id": tid})
    full = get_task_full(app, tid) or {}
    full["removed_title"] = removed_title
    return full


def complete_subtask(app, subtask_id: int, actual_minutes: int = None, done: bool = True) -> dict:
    s = app.db.one("SELECT * FROM subtasks WHERE id=?", (subtask_id,))
    if not s:
        raise ValueError(f"Subtask #{subtask_id} not found")

    task = app.db.one("SELECT * FROM tasks WHERE id=?", (s["task_id"],))
    now = now_iso()
    if not done:
        app.db.update("subtasks", subtask_id, {
            "status": "todo",
            "actual_minutes": None,
            "done_at": ""
        })
        sub_blocks = app.db.q("SELECT * FROM blocks WHERE subtask_id=? AND status='done'", (subtask_id,))
        is_task_sched = bool(task and task.get("status") == "scheduled")
        for sb in sub_blocks:
            target_b_status = "scheduled" if (sb.get("event_id") or is_task_sched) else "proposed"
            app.db.update("blocks", sb["id"], {"status": target_b_status})
            if target_b_status == "scheduled" and not sb.get("event_id"):
                _sync_block_event(app, app.db.one("SELECT * FROM blocks WHERE id=?", (sb["id"],)))

        # Remove the calibration sample for this subtask when unchecked/reopened
        memory.remove_sample_by_ref(app.db, "task", f"subtask:{subtask_id}")
        if task and task.get("status") == "done":
            has_sched = bool(app.db.q("SELECT id FROM blocks WHERE task_id=? AND status='scheduled'", (s["task_id"],)))
            app.db.update("tasks", s["task_id"], {"status": "scheduled" if has_sched else "draft", "updated_at": now})
        app.notify("tasks_changed", {"action": "subtask_reopened", "id": s["task_id"]})
        app.notify("events_changed", {"action": "subtask_reopened", "id": s["task_id"]})
        return get_task_full(app, s["task_id"])

    reported_mins = None
    if actual_minutes is not None:
        try:
            m_val = int(actual_minutes)
            if m_val > 0:
                reported_mins = m_val
        except (TypeError, ValueError):
            reported_mins = None

    app.db.update("subtasks", subtask_id, {
        "status": "done",
        "actual_minutes": reported_mins,
        "done_at": now
    })
    # Mark linked blocks done while preserving their Calendar events so ticked tasks stay visible on the calendar
    app.db.x("UPDATE blocks SET status='done' WHERE subtask_id=?", (subtask_id,))

    # Check if all subtasks are done
    all_subs = app.db.q("SELECT status FROM subtasks WHERE task_id=?", (s["task_id"],))
    if all(r["status"] == "done" for r in all_subs):
        app.db.update("tasks", s["task_id"], {"status": "done", "updated_at": now})
        app.db.x("UPDATE blocks SET status='done' WHERE task_id=? AND status='scheduled'", (s["task_id"],))

    # Record calibration sample only when the user actually reported duration > 0
    if task and reported_mins is not None:
        raw_est = int(s.get("raw_minutes") or s.get("minutes") or 30)
        cat = task.get("category") or "general"
        memory.add_sample(app.db, "task", cat, raw_est, reported_mins,
                          label=s["title"], ref=f"subtask:{subtask_id}")
        app.toast(f"Subtask '{s['title']}' logged ({reported_mins}m) — calibration updated", "info")

    app.notify("tasks_changed", {"action": "subtask_done", "id": s["task_id"]})
    app.notify("events_changed", {"action": "subtask_done", "id": s["task_id"]})
    return get_task_full(app, s["task_id"])


def task_feedback(app, task_id: int, actual_minutes: int, note: str = "") -> dict:
    """User reports (or updates) how long the entire task took, recalibrating future estimates in place."""
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        raise ValueError(f"Task #{task_id} not found")
    try:
        actual_val = int(actual_minutes)
    except (TypeError, ValueError):
        raise ValueError("actual_minutes must be a positive integer")
    if actual_val <= 0:
        raise ValueError("actual_minutes must be greater than 0")

    subs = app.db.q("SELECT raw_minutes, minutes FROM subtasks WHERE task_id=?", (task_id,))
    raw_est = sum(int(r.get("raw_minutes") or r.get("minutes") or 0) for r in subs) if subs else int(t.get("estimate_minutes") or 0)
    if raw_est <= 0:
        raise ValueError("Task has no positive estimate to calibrate against")

    category = t["category"] or "general"
    memory.add_sample(app.db, "task", category, raw_est, actual_val, label=t["title"], ref=f"task:{task_id}")

    # Store qualitative reflection note only if user wrote one; never spam numerical per-task facts into beliefs
    clean_note = (note or "").strip()
    if clean_note:
        memory.remember(app.db, category, clean_note, source="user")

    r = memory.effective_multiplier(app.db, category)
    app.toast(f"Recalibrated {category}: new multiplier is {r['ratio']}× ({r['n']} samples)", "success")
    app.notify("tasks_changed", {"action": "feedback", "id": task_id})
    return {"ok": True, "task_id": task_id, "new_ratio": r}


def rename_task(app, task_id: int, new_title: str) -> dict:
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        raise ValueError(f"Task #{task_id} not found")
    new_title = new_title.strip()
    if not new_title:
        raise ValueError("Task title cannot be empty")
    old_title = t.get("title") or t.get("input_text") or ""
    app.db.update("tasks", task_id, {"title": new_title, "updated_at": now_iso()})

    # Update blocks in DB and Apple Calendar
    blocks = app.db.q("SELECT * FROM blocks WHERE task_id=?", (task_id,))
    for b in blocks:
        b_title = b.get("title", "")
        if old_title and old_title in b_title:
            new_b_title = b_title.replace(old_title, new_title)
        else:
            new_b_title = f"{new_title} ({b_title})" if b_title else new_title
        app.db.update("blocks", b["id"], {"title": new_b_title})
        if b.get("event_id"):
            try:
                app.cal.update(b["event_id"], title=new_b_title)
                app.note_cal_write()
            except Exception:
                pass

    app.db.log("task_renamed", f"Renamed task #{task_id} to '{new_title}'")
    app.notify("tasks_changed", {"action": "renamed", "id": task_id})
    return get_task_full(app, task_id)


def delete_task(app, task_id: int) -> bool:
    t = app.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if not t:
        return False

    _clean_task_calendar_events(app, task_id)

    app.db.x("DELETE FROM blocks WHERE task_id=?", (task_id,))
    app.db.x("DELETE FROM subtasks WHERE task_id=?", (task_id,))
    app.db.x("DELETE FROM tasks WHERE id=?", (task_id,))
    app.db.log("task_deleted", f"Deleted task #{task_id} '{t['title']}'")
    app.notify("tasks_changed", {"action": "deleted", "id": task_id})
    return True
