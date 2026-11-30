import unittest
from datetime import datetime, timedelta
from planner.scheduler import Scheduler, parse_deadline, merge

class TestScheduler(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "work": {
                "days": [0, 1, 2, 3, 4],
                "weekend_if_needed": True,
                "day_start": "09:00",
                "day_end": "19:00",
                "max_block_min": 90,
                "min_block_min": 25,
                "buffer_min": 10,
                "max_day_min": 360,
                "max_task_day_min": 180,
                "deadline_margin_hours": 12,
                "now_margin_min": 10,
                "horizon_days": 14,
            }
        }
        self.fixed_now = datetime(2026, 11, 2, 8, 0, 0) # Monday 08:00

    def test_placement_in_gaps(self):
        # Meeting 10:00 to 12:00
        busy = [(datetime(2026, 11, 2, 10, 0), datetime(2026, 11, 2, 12, 0))]
        sch = Scheduler(self.cfg, busy=busy, now=self.fixed_now)

        subtasks = [
            {"key": 1, "title": "Subtask 1", "minutes": 45},
            {"key": 2, "title": "Subtask 2", "minutes": 60}
        ]
        res = sch.place(subtasks, deadline="2026-11-03T18:00")
        self.assertEqual(res["unplaced"], 0)
        self.assertEqual(len(res["blocks"]), 2)
        
        # Block 1 should start at 09:00 (first slot)
        b1 = res["blocks"][0]
        self.assertEqual(b1["start"], "2026-11-02T09:00")
        self.assertEqual(b1["end"], "2026-11-02T09:45")

        # Block 2 cannot fit before 10:00 (due to 10m buffer before 10:00 meeting),
        # so it must land after meeting + 10m buffer -> 12:10
        b2 = res["blocks"][1]
        self.assertEqual(b2["start"], "2026-11-02T12:10")
        self.assertEqual(b2["end"], "2026-11-02T13:10")

    def test_split_long_subtask(self):
        sch = Scheduler(self.cfg, busy=[], now=self.fixed_now)
        subtasks = [{"key": 1, "title": "Long study session", "minutes": 150}]
        res = sch.place(subtasks, max_block=90)
        self.assertEqual(res["unplaced"], 0)
        # Should be split into 90m + 60m
        self.assertEqual(len(res["blocks"]), 2)
        self.assertEqual(res["blocks"][0]["minutes"], 90)
        self.assertEqual(res["blocks"][1]["minutes"], 60)

    def test_24h_early_morning_and_night_scheduling(self):
        # Early morning (00:00-07:00) preference places before 07:00
        midnight_now = datetime(2026, 11, 2, 0, 10, 0)
        sch = Scheduler(self.cfg, busy=[], now=midnight_now)
        res_early = sch.place([{"key": 1, "title": "Early session", "minutes": 60}], pref="early_morning")
        self.assertEqual(res_early["unplaced"], 0)
        self.assertTrue(res_early["blocks"][0]["start"].startswith("2026-11-02T00:"))

        # Night (20:00-24:00) preference places at >= 20:00
        res_night = sch.place([{"key": 2, "title": "Late night session", "minutes": 60}], pref="night")
        self.assertEqual(res_night["unplaced"], 0)
        night_hr = int(res_night["blocks"][0]["start"][11:13])
        self.assertGreaterEqual(night_hr, 20)

        # Full-day 24:00 work config never crashes with hour=24
        cfg_24 = {"work": dict(self.cfg["work"], day_start="00:00", day_end="24:00")}
        sch_24 = Scheduler(cfg_24, busy=[], now=midnight_now)
        gaps_24 = sch_24.gaps(midnight_now)
        self.assertGreater(len(gaps_24), 0)
        self.assertEqual(gaps_24[-1][1], datetime(2026, 11, 3, 0, 0))

    def test_whole_subtask_not_fragmented_across_tiny_gaps_and_atomic_never_split(self):
        # 09:00-09:35 is only a 35m gap (meeting 09:45-11:00 with 10m buffer -> gap ends 09:35);
        # after 11:10 the rest of the day is free. A 60m subtask must NOT be chopped into 35m + 25m.
        busy = [(datetime(2026, 11, 2, 9, 45), datetime(2026, 11, 2, 11, 0))]
        sch = Scheduler(self.cfg, busy=busy, now=self.fixed_now)
        res = sch.place([{"key": 1, "title": "Complete exercise sheet", "minutes": 60}])
        self.assertEqual(res["unplaced"], 0)
        self.assertEqual(len(res["blocks"]), 1)
        self.assertEqual(res["blocks"][0]["minutes"], 60)
        self.assertEqual(res["blocks"][0]["start"], "2026-11-02T11:10")

        # An atomic (splittable=False) 120m subtask must stay in ONE block even when max_block=90
        sch2 = Scheduler(self.cfg, busy=[], now=self.fixed_now)
        res2 = sch2.place([{"key": 2, "title": "Timed mock exam", "minutes": 120, "splittable": False}], max_block=90)
        self.assertEqual(res2["unplaced"], 0)
        self.assertEqual(len(res2["blocks"]), 1)
        self.assertEqual(res2["blocks"][0]["minutes"], 120)

if __name__ == "__main__":
    unittest.main()
