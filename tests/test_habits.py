import os
import shutil
import tempfile
import unittest

from planner import habits_mgr, memory
from planner.app import App
from planner.config import load
from tests.fake_cal import FakeCalendar


class TestHabits(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")
        self.cal = FakeCalendar()
        cfg = load()
        cfg["llm"]["base_url"] = ""
        self.app = App(cfg=cfg, db_path=self.db_path, cal=self.cal)

    def tearDown(self):
        self.app.db.close()
        shutil.rmtree(self.temp_dir)

    def test_create_and_delete_habit(self):
        h = habits_mgr.create_habit(self.app, "Gym Workout", [0, 2, 4], "19:00", 90, "evening fitness")
        self.assertIsNotNone(h)
        self.assertEqual(h["name"], "Gym Workout")
        self.assertEqual(h["minutes"], 90)
        self.assertIn(h["series_id"], self.cal.store)
        self.assertTrue(self.cal.store[h["series_id"]]["notes"].startswith(f"planner:habit={h['id']}"))

        habits = self.app.db.q("SELECT * FROM habits WHERE status='active'")
        self.assertEqual(len(habits), 1)

        ok = habits_mgr.delete_habit(self.app, h["id"])
        self.assertTrue(ok)
        self.assertNotIn(h["series_id"], self.cal.store)
        habits_after = self.app.db.q("SELECT * FROM habits WHERE status='active'")
        self.assertEqual(len(habits_after), 0)

    def test_checkin_and_calibration(self):
        h = habits_mgr.create_habit(self.app, "Spanish", [0, 1, 2, 3, 4], "08:30", 30)
        res = habits_mgr.checkin_habit(self.app, h["id"], "2026-11-02", "done", actual_minutes=20)
        self.assertTrue(res["ok"])

        r = memory.ratio(self.app.db, "habit", f"habit:{h['id']}")
        self.assertEqual(r["n"], 1)
        self.assertLess(r["ratio"], 1.0)

        # Omitting actual_minutes must NOT fabricate an actual=planned sample (H6)
        res2 = habits_mgr.checkin_habit(self.app, h["id"], "2026-11-03", "done", actual_minutes=None)
        self.assertTrue(res2["ok"])
        r2 = memory.ratio(self.app.db, "habit", f"habit:{h['id']}")
        self.assertEqual(r2["n"], 1)

    def test_rename_habit_and_validation(self):
        h = habits_mgr.create_habit(self.app, "Initial Habit", [0, 2, 4], "08:00", 30)
        renamed = habits_mgr.rename_habit(self.app, h["id"], "Renamed Morning Routine")
        self.assertEqual(renamed["name"], "Renamed Morning Routine")
        self.assertEqual(self.cal.store[h["series_id"]]["title"], "Renamed Morning Routine")

        with self.assertRaises(ValueError):
            habits_mgr.update_habit(self.app, h["id"], start="25:99")


if __name__ == "__main__":
    unittest.main()
