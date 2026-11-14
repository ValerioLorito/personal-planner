import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta

from planner import memory, tasks_mgr
from planner.app import App
from planner.config import load
from tests.fake_cal import FakeCalendar


def _next_future_weekday(days_min: int = 2) -> str:
    d = datetime.now() + timedelta(days=days_min)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


class TestTasks(unittest.TestCase):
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

    def test_task_lifecycle_and_feedback(self):
        day = _next_future_weekday(2)
        task = tasks_mgr.submit_task_input(self.app, "Implement coreference evaluation metrics", category="thesis")
        self.assertIsNotNone(task)
        self.assertEqual(task["category"], "thesis")
        self.assertGreater(len(task["subtasks"]), 0)
        self.assertGreater(len(task["blocks"]), 0)

        b0 = task["blocks"][0]
        moved = tasks_mgr.move_block(self.app, b0["id"], f"{day}T10:00", f"{day}T11:00")
        self.assertEqual(moved["start"], f"{day}T10:00")
        self.assertEqual(moved["pinned"], 1)

        s0 = task["subtasks"][0]
        res = tasks_mgr.complete_subtask(self.app, s0["id"], actual_minutes=40)
        self.assertEqual(res["subtasks"][0]["status"], "done")

        fb = tasks_mgr.task_feedback(self.app, task["id"], actual_minutes=75, note="Prefer morning slots for heavy math")
        self.assertTrue(fb["ok"])
        r = memory.ratio(self.app.db, "task", "thesis")
        self.assertGreater(r["n"], 0)

        deleted = tasks_mgr.delete_task(self.app, task["id"])
        self.assertTrue(deleted)
        self.assertIsNone(tasks_mgr.get_task_full(self.app, task["id"]))

    def test_rename_task(self):
        task = tasks_mgr.submit_task_input(self.app, "Initial Task Name", category="thesis")
        tid = task["id"]
        renamed = tasks_mgr.rename_task(self.app, tid, "Updated Task Name")
        self.assertEqual(renamed["title"], "Updated Task Name")
        for b in self.app.db.q("SELECT * FROM blocks WHERE task_id=?", (tid,)):
            self.assertIn("Updated Task Name", b["title"])

    def test_collision_detection_and_auto_nudge(self):
        day = _next_future_weekday(2)
        self.cal.store["habit:lunch"] = {
            "id": "habit:lunch",
            "title": "Lunch Break",
            "calendar": "Habits",
            "start": f"{day}T13:00:00",
            "end": f"{day}T14:00:00",
            "all_day": False,
        }

        conflicts = tasks_mgr.find_conflicting_events(self.app, f"{day}T13:30", f"{day}T14:30")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["title"], "Lunch Break")

        task = tasks_mgr.submit_task_input(self.app, "Test Collision Task", category="thesis")
        b0 = task["blocks"][0]
        moved = tasks_mgr.move_block(self.app, b0["id"], f"{day}T13:00", f"{day}T14:00")
        self.assertNotEqual(moved["start"], f"{day}T13:00")
        self.assertEqual(moved["start"], f"{day}T14:10")

    def test_reschedule_inside_task_drawer(self):
        task_a = tasks_mgr.submit_task_input(self.app, "Exercise Sheet 3 completion", category="thesis")
        task_b = tasks_mgr.submit_task_input(self.app, "Study Hybrid Quantum Lesson 5", category="thesis")
        tid_a = task_a["id"]
        tid_b = task_b["id"]

        from planner.agents import task_agent
        ctx = task_agent.build_context(self.app, {
            "input_text": "Reschedule to Monday at 09:00",
            "target_task_id": tid_a,
            "category": "thesis"
        })
        self.assertIn(f"ACTIVE TARGET TASK (Opened in Drawer): Task #{tid_a}", ctx)
        self.assertIn("Exercise Sheet 3 completion", ctx)

        res = tasks_mgr.submit_task_input(self.app, "Reschedule to Monday at 09:00", target_task_id=tid_a)
        self.assertEqual(res["task_id"], tid_a)
        self.assertIn(f"Task #{tid_a}", res["reply"])
        self.assertIn("Exercise Sheet 3 completion", res["reply"])

        for b in self.app.db.q("SELECT * FROM blocks WHERE task_id=?", (tid_b,)):
            self.assertIn("Study Hybrid Quantum Lesson 5", b["title"])

    def test_reschedule_subtasks_set_from_calendar_inspector(self):
        task = tasks_mgr.submit_task_input(self.app, "Implement LLM pipeline and evaluate", category="thesis")
        tid = task["id"]
        self.assertGreaterEqual(len(self.app.db.q("SELECT * FROM blocks WHERE task_id=?", (tid,))), 1)

        res = tasks_mgr.submit_task_input(self.app, "Reschedule subtasks starting tomorrow morning", target_task_id=tid)
        self.assertEqual(res["task_id"], tid)
        blocks_after = self.app.db.q("SELECT * FROM blocks WHERE task_id=? ORDER BY start", (tid,))
        self.assertGreaterEqual(len(blocks_after), 1)
        for b in blocks_after:
            self.assertEqual(b["task_id"], tid)
            self.assertTrue(b["start"])
            self.assertTrue(b["end"])

    def test_weekend_scheduling_with_earliest_datetime(self):
        task = tasks_mgr.submit_task_input(self.app, "Validate audit results and write report", category="thesis")
        tid = task["id"]
        now = datetime.now()
        days_to_sat = (5 - now.weekday()) % 7
        if days_to_sat <= 0:
            days_to_sat += 7
        next_sat = (now + timedelta(days=days_to_sat)).strftime("%Y-%m-%d") + "T11:20"
        tasks_mgr.reschedule_task_blocks(self.app, tid, earliest=next_sat, preferred_time="morning")
        blocks = self.app.db.q("SELECT * FROM blocks WHERE task_id=? ORDER BY start", (tid,))
        self.assertTrue(len(blocks) >= 1)
        self.assertEqual(blocks[0]["start"], next_sat)

    def test_clean_ghost_calendar_events_on_reschedule(self):
        task = tasks_mgr.submit_task_input(self.app, "Manual validation of audits", category="thesis")
        tid = task["id"]
        day = _next_future_weekday(4)
        ghost_eid = "GHOST-EVENT-1234"
        self.cal.store[ghost_eid] = {
            "id": ghost_eid,
            "title": "Manual validation of audits",
            "start": f"{day}T09:00:00",
            "end": f"{day}T10:00:00",
            "notes": f"Planner Task #{tid}: Manual validation\nplanner:block=999",
        }
        tasks_mgr.reschedule_task_blocks(self.app, tid, earliest=f"{day}T11:20")
        self.assertNotIn(ghost_eid, self.cal.store)

    def test_subtask_completion_syncs_block_status(self):
        task = tasks_mgr.submit_task_input(self.app, "Write thesis chapter 3 and verify benchmarks", category="thesis")
        tid = task["id"]
        subs = self.app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx", (tid,))
        self.assertTrue(len(subs) >= 1)
        sid = subs[0]["id"]

        # Draft task reopen restores block to 'proposed'
        tasks_mgr.complete_subtask(self.app, sid, actual_minutes=45, done=True)
        self.assertEqual(self.app.db.one("SELECT status FROM subtasks WHERE id=?", (sid,))["status"], "done")
        b_draft = self.app.db.one("SELECT status FROM blocks WHERE subtask_id=?", (sid,))
        if b_draft:
            self.assertEqual(b_draft["status"], "done")
        tasks_mgr.complete_subtask(self.app, sid, done=False)
        b_reopen = self.app.db.one("SELECT status FROM blocks WHERE subtask_id=?", (sid,))
        if b_reopen:
            self.assertEqual(b_reopen["status"], "proposed")

        # Scheduled task reopen restores block to 'scheduled'
        tasks_mgr.schedule_task(self.app, tid)
        tasks_mgr.complete_subtask(self.app, sid, actual_minutes=45, done=True)
        tasks_mgr.complete_subtask(self.app, sid, done=False)
        b_sched = self.app.db.one("SELECT status FROM blocks WHERE subtask_id=?", (sid,))
        if b_sched:
            self.assertEqual(b_sched["status"], "scheduled")


if __name__ == "__main__":
    unittest.main()
