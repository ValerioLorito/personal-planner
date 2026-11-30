"""
scheduler.py — deterministic placement of work blocks into free time.

The agent decides *what* (subtasks, minutes, deadline, preferred time of day,
deep work); this module decides *exactly when*, so placements never collide
with the calendar and always respect the deadline when that is possible.

Rules:
  * work days / hours from config (weekends only if a deadline needs them)
  * never before now + margin, never overlapping busy time (+ buffer)
  * blocks ≤ max_block_min and ≥ min_block_min; subtasks stay in order
  * per-day caps: all planned work (max_day_min) and per task (max_task_day_min)
  * finish `deadline_margin_hours` before the deadline when possible;
    otherwise place anyway and warn
"""
from __future__ import annotations

from datetime import datetime, timedelta


def hm(s: str) -> tuple:
    h, m = s.split(":")[:2]
    return int(h), int(m)


def at(day: datetime, s: str) -> datetime:
    h, m = hm(s)
    base = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return base + timedelta(hours=h, minutes=m)


def round_up(d: datetime, step: int = 5) -> datetime:
    d = d.replace(second=0, microsecond=0)
    extra = (-d.minute) % step
    return d + timedelta(minutes=extra)


def parse_deadline(s: str):
    if not s:
        return None
    raw = str(s).strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            d = datetime.strptime(raw, "%Y-%m-%d")
            return d.replace(hour=23, minute=59)
        except ValueError:
            return None
    iso_s = raw.replace(" ", "T")
    if iso_s.endswith("Z") or iso_s.endswith("z"):
        iso_s = iso_s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(iso_s)
        if d.tzinfo is not None:
            d = d.astimezone().replace(tzinfo=None)
        return d.replace(second=0, microsecond=0)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            d = datetime.strptime(iso_s[:19], fmt)
            if fmt == "%Y-%m-%d":
                d = d.replace(hour=23, minute=59)
            return d
        except ValueError:
            continue
    return None


def merge(intervals: list) -> list:
    out = []
    for s, e in sorted(intervals):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


class Scheduler:
    def __init__(self, cfg: dict, busy: list, load: dict = None, now: datetime = None):
        """busy: [(start, end)] datetimes. load: {'YYYY-MM-DD': planned minutes}."""
        self.w = cfg["work"]
        self.now = now or datetime.now()
        buf = timedelta(minutes=self.w["buffer_min"])
        self.busy = merge([(s - buf, e + buf) for s, e in busy])
        self.load = dict(load or {})
        self.task_load = {}

    # ---- free gaps of one day ----
    def gaps(self, day: datetime, busy_list: list = None, allow_off_hours: bool = False) -> list:
        if allow_off_hours:
            start = day.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
        else:
            start = at(day, self.w["day_start"])
            end = at(day, self.w["day_end"])
            if end <= start:
                end = start.replace(hour=0, minute=0) + timedelta(days=1)
        earliest = round_up(self.now + timedelta(minutes=self.w["now_margin_min"]))
        if end <= earliest:
            return []
        start = max(start, earliest)
        free = [(start, end)]
        src_busy = busy_list if busy_list is not None else self.busy
        for bs, be in src_busy:
            if be <= start or bs >= end:
                continue
            nxt = []
            for fs, fe in free:
                if be <= fs or bs >= fe:
                    nxt.append((fs, fe))
                    continue
                if bs > fs:
                    nxt.append((fs, bs))
                if be < fe:
                    nxt.append((be, fe))
            free = nxt
        return [(s, e) for s, e in free if (e - s).total_seconds() >= self.w["min_block_min"] * 60]

    def _days(self, first: datetime, last: datetime, weekends: bool):
        d = first.replace(hour=0, minute=0, second=0, microsecond=0)
        while d <= last:
            if d.weekday() in self.w["days"] or weekends:
                yield d
            d += timedelta(days=1)

    def _split_at(self, gaps: list, boundary: datetime) -> tuple[list, list]:
        before, after = [], []
        min_sec = self.w["min_block_min"] * 60
        for gs, ge in gaps:
            if ge <= boundary:
                before.append((gs, ge))
            elif gs >= boundary:
                after.append((gs, ge))
            else:
                if (boundary - gs).total_seconds() >= min_sec:
                    before.append((gs, boundary))
                if (ge - boundary).total_seconds() >= min_sec:
                    after.append((boundary, ge))
        return before, after

    def _order(self, gaps: list, pref: str, day: datetime = None) -> list:
        ref_day = day or (gaps[0][0] if gaps else None)
        if pref == "afternoon":
            # Split wide morning-to-evening gaps at 13:00 so afternoon slices come first
            noon_break = at(ref_day, "13:00") if ref_day else None
            if noon_break:
                morn, aft = self._split_at(gaps, noon_break)
                return aft + morn
            return sorted(gaps, key=lambda g: (g[0].hour < 13, g[0]))
        if pref in ("night", "late") and ref_day:
            night_start = at(ref_day, "20:00")
            earlier, night = self._split_at(gaps, night_start)
            return night + list(reversed(earlier))
        if pref == "early_morning" and ref_day:
            morning_cutoff = at(ref_day, "07:00")
            early, later = self._split_at(gaps, morning_cutoff)
            return early + later
        if pref == "evening":
            return sorted(gaps, key=lambda g: g[0], reverse=True)
        return gaps  # morning / any: earliest first

    # ---- placement ----
    def place(self, subtasks: list, deadline=None, earliest=None, pref: str = "any",
              max_block: int = None, spread: bool = True) -> dict:
        """subtasks: [{'key', 'title', 'minutes'}] in order.
        Returns {'blocks': [{'key','title','start','end','minutes'}], 'warnings': [...],
                 'unplaced': minutes}."""
        w = self.w
        max_block = max(w["min_block_min"], min(int(max_block or w["max_block_min"]), 240))
        deadline_dt = parse_deadline(deadline) if isinstance(deadline, str) else deadline
        margin = timedelta(hours=w["deadline_margin_hours"])
        horizon = self.now + timedelta(days=w["horizon_days"])
        start_day = self.now
        earliest_str = str(earliest or "").strip()
        earliest_has_time = False
        if earliest_str:
            if ":" in earliest_str:
                e0 = parse_deadline(earliest_str)
                if e0:
                    start_day = max(self.now, e0)
                    earliest_has_time = True
            else:
                e0 = parse_deadline(earliest_str[:10])
                if e0:
                    start_day = max(self.now, e0.replace(hour=0, minute=0, second=0, microsecond=0))
        warnings = []

        def attempt(limit, weekends, task_cap, off_hours=False):
            # returns blocks or None; works strictly on local copies without mutating self.busy
            busy, load, tload = list(self.busy), dict(self.load), {}
            blocks, cursor = [], start_day

            def _try_place_chunk(st_obj, chunk_min, part_num, cur_dt):
                """Try to place an uninterrupted block of exact length chunk_min >= cur_dt."""
                for day in self._days(cur_dt, limit, weekends):
                    dkey = day.strftime("%Y-%m-%d")
                    room_day = w["max_day_min"] - load.get(dkey, 0)
                    room_task = task_cap - tload.get(dkey, 0)
                    room = min(room_day, room_task)
                    if room < chunk_min:
                        continue
                    for gs, ge in self._order(self.gaps(day, busy_list=busy, allow_off_hours=off_hours), pref, day=day):
                        if gs < cur_dt:
                            gs = round_up(cur_dt)
                            if ge - gs < timedelta(minutes=chunk_min):
                                continue
                        gap_min = int((ge - gs).total_seconds() // 60)
                        if gap_min < chunk_min:
                            continue
                        s, e = gs, gs + timedelta(minutes=chunk_min)
                        if pref == "evening" and gap_min > chunk_min:
                            s, e = ge - timedelta(minutes=chunk_min), ge
                            if s < cur_dt:
                                s, e = gs, gs + timedelta(minutes=chunk_min)
                        if e > limit:
                            continue
                        return dkey, s, e
                return None

            for st in subtasks:
                remaining = int(st["minutes"])
                splittable = (st.get("splittable", True) is not False) and not bool(st.get("atomic", False))
                single_limit = 240 if not splittable else max_block
                part = 0

                # 1. Prefer keeping the entire subtask in ONE uninterrupted block whenever it fits single_limit
                if remaining <= single_limit:
                    whole = _try_place_chunk(st, remaining, 1, cursor)
                    if whole is not None:
                        dkey, s, e = whole
                        blocks.append({"key": st["key"], "title": st["title"], "part": 1,
                                       "start": s.strftime("%Y-%m-%dT%H:%M"),
                                       "end": e.strftime("%Y-%m-%dT%H:%M"), "minutes": remaining})
                        buf = timedelta(minutes=w["buffer_min"])
                        busy = merge(busy + [(s - buf, e + buf)])
                        load[dkey] = load.get(dkey, 0) + remaining
                        tload[dkey] = tload.get(dkey, 0) + remaining
                        cursor = e
                        continue
                    if not splittable:
                        return None, busy, load

                # 2. Subtask exceeds max_block or could not fit whole: place in full target chunks before fragmenting
                while remaining > 0:
                    target_chunk = min(remaining, max_block)
                    if 0 < remaining - target_chunk < w["min_block_min"]:
                        target_chunk = max(w["min_block_min"], target_chunk - w["min_block_min"])
                    if not splittable:
                        return None, busy, load
                    whole_chunk = _try_place_chunk(st, target_chunk, part + 1, cursor)
                    if whole_chunk is not None:
                        dkey, s, e = whole_chunk
                        part += 1
                        blocks.append({"key": st["key"], "title": st["title"], "part": part,
                                       "start": s.strftime("%Y-%m-%dT%H:%M"),
                                       "end": e.strftime("%Y-%m-%dT%H:%M"), "minutes": target_chunk})
                        buf = timedelta(minutes=w["buffer_min"])
                        busy = merge(busy + [(s - buf, e + buf)])
                        load[dkey] = load.get(dkey, 0) + target_chunk
                        tload[dkey] = tload.get(dkey, 0) + target_chunk
                        remaining -= target_chunk
                        cursor = e
                        continue

                    placed = False
                    for day in self._days(cursor, limit, weekends):
                        dkey = day.strftime("%Y-%m-%d")
                        room_day = w["max_day_min"] - load.get(dkey, 0)
                        room_task = task_cap - tload.get(dkey, 0)
                        room = min(room_day, room_task)
                        if room < min(w["min_block_min"], remaining):
                            continue
                        for gs, ge in self._order(self.gaps(day, busy_list=busy, allow_off_hours=off_hours), pref, day=day):
                            if gs < cursor:
                                gs = round_up(cursor)
                                if ge - gs < timedelta(minutes=min(w["min_block_min"], remaining)):
                                    continue
                            gap_min = int((ge - gs).total_seconds() // 60)
                            take = min(remaining, max_block, gap_min, room)
                            # avoid leaving a useless sliver for the next block
                            if 0 < remaining - take < w["min_block_min"]:
                                if remaining <= min(max_block, gap_min, room):
                                    take = remaining
                                else:
                                    take = max(w["min_block_min"], take - w["min_block_min"])
                            if take < min(w["min_block_min"], remaining):
                                continue
                            s, e = gs, gs + timedelta(minutes=take)
                            if pref == "evening" and gap_min > take:
                                s, e = ge - timedelta(minutes=take), ge
                                if s < cursor:
                                    s, e = gs, gs + timedelta(minutes=take)
                            if e > limit:
                                continue
                            part += 1
                            blocks.append({"key": st["key"], "title": st["title"], "part": part,
                                           "start": s.strftime("%Y-%m-%dT%H:%M"),
                                           "end": e.strftime("%Y-%m-%dT%H:%M"), "minutes": take})
                            buf = timedelta(minutes=w["buffer_min"])
                            busy = merge(busy + [(s - buf, e + buf)])
                            load[dkey] = load.get(dkey, 0) + take
                            tload[dkey] = tload.get(dkey, 0) + take
                            remaining -= take
                            cursor = e
                            placed = True
                            break
                        if placed:
                            break
                    if not placed:
                        return None, busy, load
            return blocks, busy, load

        earliest_outside_work = False
        if earliest_has_time:
            ws0 = at(start_day, self.w["day_start"])
            we0 = at(start_day, self.w["day_end"])
            if we0 <= ws0:
                we0 = ws0.replace(hour=0, minute=0) + timedelta(days=1)
            earliest_outside_work = start_day < ws0 or start_day >= we0

        req_off_hours = pref in ("early_morning", "night", "late") or earliest_outside_work
        earliest_is_weekend = bool(earliest_str and start_day.weekday() not in self.w["days"])
        base_cap = w["max_task_day_min"] if spread else w["max_day_min"]
        tries = []
        if deadline_dt:
            hard = deadline_dt - margin if deadline_dt - margin > self.now else deadline_dt
            horizon = max(horizon, deadline_dt + timedelta(days=14))
            if req_off_hours:
                tries.append((hard, earliest_is_weekend, base_cap, True, None))
                if not earliest_is_weekend and w.get("weekend_if_needed", True):
                    tries.append((hard, True, w["max_day_min"], True, "uses weekends / extended 24h hours to meet preference"))
            if earliest_is_weekend:
                tries.append((hard, True, base_cap, False, None))
            tries.append((hard, False, base_cap, False, None))
            if w.get("weekend_if_needed", True) and not earliest_is_weekend:
                tries.append((hard, True, w["max_task_day_min"], False, "uses the weekend to meet the deadline"))
            tries.append((hard, True, w["max_day_min"], True, "extends beyond configured working hours to fit before deadline"))
            tries.append((deadline_dt, True, w["max_day_min"], False,
                          "packed tightly (less than %dh margin before the deadline)" % w["deadline_margin_hours"]))
            tries.append((deadline_dt, True, w["max_day_min"], True,
                          "extends beyond configured working hours (tight deadline margin)"))
            tries.append((horizon, True, w["max_day_min"], False, "DOES NOT FIT before the deadline — some work lands after it"))
            tries.append((horizon, True, w["max_day_min"], True, "DOES NOT FIT before deadline — extended into 24h hours after it"))
        else:
            if req_off_hours:
                tries.append((horizon, earliest_is_weekend, base_cap, True, None))
                if not earliest_is_weekend:
                    tries.append((horizon, True, w["max_day_min"], True, "uses weekends / extended 24h hours"))
            if earliest_is_weekend:
                tries.append((horizon, True, base_cap, False, None))
            tries.append((horizon, False, base_cap, False, None))
            if not earliest_is_weekend:
                tries.append((horizon, True, w["max_day_min"], False, "uses weekends (weekdays are full)"))
            tries.append((horizon, True, w["max_day_min"], True, "extends beyond configured working hours (workdays are full)"))
        for limit, weekends, cap, off_hrs, note in tries:
            blocks, busy, load = attempt(limit, weekends, cap, off_hours=off_hrs)
            if blocks is not None:
                self.busy, self.load = busy, load
                if note:
                    warnings.append(note)
                return {"blocks": blocks, "warnings": warnings, "unplaced": 0}
        total = sum(int(s["minutes"]) for s in subtasks)
        searched_days = max(w["horizon_days"], (horizon - self.now).days)
        return {"blocks": [], "warnings": ["no free time found in the next %d days" % searched_days],
                "unplaced": total}


def free_minutes_by_day(cfg: dict, busy: list, days: int = 14, now: datetime = None) -> list:
    """[(date, weekday, free_minutes, is_workday)] — workload summary for prompts."""
    sch = Scheduler(cfg, busy, now=now)
    now = sch.now
    out = []
    for i in range(days):
        d = (now + timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        free = sum(int((e - s).total_seconds() // 60) for s, e in sch.gaps(d))
        out.append((d.strftime("%Y-%m-%d"), d.strftime("%a"), free,
                    d.weekday() in cfg["work"]["days"]))
    return out


def free_capacity_before(cfg: dict, busy: list, load: dict, deadline_dt: datetime,
                         now: datetime = None, include_weekends: bool = False) -> dict:
    """Computes effective schedulable minutes (respecting max_day_min) before deadline_dt."""
    sch = Scheduler(cfg, busy, load=load, now=now)
    now_dt = sch.now
    if not deadline_dt or deadline_dt <= now_dt:
        return {"free_minutes": 0, "work_days": 0}
    w = cfg["work"]
    total = 0
    work_days = 0
    day = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end_day = deadline_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= end_day:
        if include_weekends or day.weekday() in w["days"]:
            dkey = day.strftime("%Y-%m-%d")
            day_free = 0
            for gs, ge in sch.gaps(day):
                eff_end = min(ge, deadline_dt)
                if eff_end > gs:
                    mins = int((eff_end - gs).total_seconds() // 60)
                    if mins >= w["min_block_min"]:
                        day_free += mins
            room_day = max(0, w["max_day_min"] - (load or {}).get(dkey, 0))
            eff_day = min(day_free, room_day)
            if eff_day > 0:
                work_days += 1
                total += eff_day
        day += timedelta(days=1)
    return {"free_minutes": total, "work_days": work_days}
