import json
import os
import shutil
import stat
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from planner import config, memory, proposals_mgr, sources, tasks_mgr, watcher
from planner.agents import task_agent, tools
from planner.app import App
from planner.calendar import Calendar, CalendarError
from planner.llm import save_provider_key
from planner.scheduler import Scheduler, free_capacity_before, parse_deadline
from tests.fake_cal import FakeCalendar


class TestAuditFixes(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")
        self.cal = FakeCalendar()
        cfg = config.load()
        cfg["llm"]["base_url"] = ""
        self.app = App(cfg=cfg, db_path=self.db_path, cal=self.cal)

    def tearDown(self):
        self.app.db.close()
        shutil.rmtree(self.temp_dir)

    def _future_weekday(self, days_ahead: int = 3) -> datetime:
        d = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d

    def test_c2_calendar_cache_buckets_and_strict_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = Calendar({"calendars": {"thesis": "Thesis", "university": "University", "habits": "Habits", "ignore": []}, "watch": {"days_back": 3, "days_ahead": 14}})
            with patch("planner.config.DATA_DIR", tmp), \
                 patch.object(cal, "run", side_effect=CalendarError("boom")):
                with self.assertRaises(CalendarError):
                    cal.window(max_age=0, refresh=True, strict=True)

            # Separate buckets by (from, to, calendars)
            cal2 = Calendar({"calendars": {"thesis": "Thesis", "university": "University", "habits": "Habits", "ignore": []}})
            with patch("planner.config.DATA_DIR", tmp):
                t0 = datetime(2028, 5, 1, 0, 0)
                t1 = t0 + timedelta(days=7)
                t2 = t0 + timedelta(days=14)
                ev_a = {"id": "a", "start": "2028-05-02T10:00:00", "end": "2028-05-02T11:00:00"}
                ev_b = {"id": "b", "start": "2028-05-03T10:00:00", "end": "2028-05-03T11:00:00"}
                ev_c = {"id": "c", "start": "2028-05-09T10:00:00", "end": "2028-05-09T11:00:00"}
                with patch.object(cal2, "run", return_value={"events": [ev_a]}):
                    cal2.events(t0, t1)
                with patch.object(cal2, "run", return_value={"events": [ev_b, ev_c]}):
                    cal2.events(t0, t2)
                with patch.object(cal2, "run", side_effect=CalendarError("offline")):
                    b1 = cal2.events(t0, t1, raise_on_error=False)
                    b2 = cal2.events(t0, t2, raise_on_error=False)
                self.assertEqual([e["id"] for e in b1], ["a"])
                self.assertEqual([e["id"] for e in b2], ["b", "c"])

    def test_c3_and_h4_key_permissions_and_budget_accounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("planner.llm.DATA_DIR", tmp):
                save_provider_key("openrouter", "sk-or-v1-secret999", active=True)
                keys_path = os.path.join(tmp, "llm_keys.json")
                prov_path = os.path.join(tmp, "llm_key_openrouter")
                legacy_path = os.path.join(tmp, "llm_key")
                self.assertTrue(os.path.exists(keys_path))
                self.assertFalse(os.path.exists(legacy_path))
                mode = stat.S_IMODE(os.stat(keys_path).st_mode)
                self.assertEqual(mode, 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(prov_path).st_mode), 0o600)

        # purpose='test' and failed ok=0 calls must not consume daily budget
        today = datetime.now().strftime("%Y-%m-%d")
        self.app.db.insert("llm_calls", {"ts": today + "T10:00:00", "day": today, "purpose": "test", "ok": 1, "model": "m", "error": ""})
        self.app.db.insert("llm_calls", {"ts": today + "T10:01:00", "day": today, "purpose": "task", "ok": 0, "model": "m", "error": "err"})
        self.assertEqual(self.app.llm.used_today(), 0)
        self.app.db.insert("llm_calls", {"ts": today + "T10:02:00", "day": today, "purpose": "task", "ok": 1, "model": "m", "error": ""})
        self.assertEqual(self.app.llm.used_today(), 1)

    def test_c1_h1_watcher_collision_and_missed_block_proposal(self):
        d = self._future_weekday(3)
        t = tasks_mgr.submit_task_input(self.app, "Draft methodology section", category="thesis")
        tasks_mgr.schedule_task(self.app, t["id"])
        blk = self.app.db.one("SELECT * FROM blocks WHERE task_id=?", (t["id"],))
        bs, be = blk["start"], blk["end"]

        # Initial watcher snapshot
        w = watcher.CalendarWatcher(self.app)
        w._handle_change(initial=True)

        fake_proposal = {
            "title": "Move conflicting block",
            "rationale": "Avoid conflict with external meeting",
            "actions": [{"type": "move_block", "block_id": blk["id"], "new_start": bs, "new_end": be}],
        }
        with patch.object(self.app.llm, "can_call", return_value=True), \
             patch("planner.watcher.watcher_agent.run_watcher_agent", return_value=fake_proposal) as mock_agent:
            # Self-write cooldown suppresses conflict proposal generation
            self.app.note_cal_write()
            ext_ev = {
                "id": "ext-meeting-1",
                "title": "PI Sync",
                "calendar": "Work",
                "start": bs + ":00",
                "end": be + ":00",
                "all_day": False,
            }
            self.cal.store["ext-meeting-1"] = ext_ev
            w._handle_change(initial=False)
            self.assertFalse(mock_agent.called)
            self.assertEqual(len(proposals_mgr.list_proposals(self.app)), 0)

            # After cooldown expires, another external event collision produces a watcher proposal
            self.app._last_cal_write_ts = 0.0
            ext_ev2 = {
                "id": "ext-meeting-2",
                "title": "Lab Seminar",
                "calendar": "Work",
                "start": bs + ":00",
                "end": be + ":00",
                "all_day": False,
            }
            self.cal.store["ext-meeting-2"] = ext_ev2
            w._handle_change(initial=False)
            self.assertTrue(mock_agent.called)
            props = proposals_mgr.list_proposals(self.app)
            self.assertTrue(any(p["status"] == "pending" for p in props))

        # Missed block detection (M-C)
        past_s = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
        past_e = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        t2 = tasks_mgr.submit_task_input(self.app, "Read paper notes", category="thesis")
        tid2 = t2["id"]
        self.app.db.update("tasks", tid2, {"status": "scheduled"})
        bid2 = self.app.db.one("SELECT id FROM blocks WHERE task_id=?", (tid2,))["id"]
        self.app.db.update("blocks", bid2, {"start": past_s, "end": past_e, "status": "scheduled"})
        watcher.check_missed_blocks(self.app)
        props2 = proposals_mgr.list_proposals(self.app)
        self.assertTrue(any(p["source"] == "watcher" and "missed block" in (p.get("title") or "").lower() and p["status"] == "pending" for p in props2))

    def test_m_a_non_circular_calibration_and_skip_subtask(self):
        # Record completed sample where user took 2x raw minutes
        memory.add_sample(self.app.db, "task", "thesis", 120, 240, label="Prior study", ref="task:999")
        eff = memory.effective_multiplier(self.app.db, "thesis")
        self.assertGreater(eff["ratio"], 1.3)

        t = tasks_mgr.submit_task_input(self.app, "Implement evaluation script", category="thesis")
        sub = t["subtasks"][0]
        self.assertGreater(sub["raw_minutes"], 0)
        self.assertGreaterEqual(sub["applied_mult"], 1.3)
        self.assertGreater(sub["minutes"], sub["raw_minutes"])

        # Completing without actual_minutes must NOT fabricate calibration sample
        n_before = len(self.app.db.q("SELECT * FROM samples WHERE kind='task'"))
        tasks_mgr.complete_subtask(self.app, sub["id"], actual_minutes=None, done=True)
        n_after = len(self.app.db.q("SELECT * FROM samples WHERE kind='task'"))
        self.assertEqual(n_before, n_after)

        # task_feedback must not spam "Task 'X': took..." numerical beliefs
        tasks_mgr.task_feedback(self.app, t["id"], actual_minutes=90, note="Focus in morning")
        b_texts = [b["text"] for b in self.app.db.q("SELECT text FROM beliefs")]
        self.assertFalse(any("took 90m" in txt for txt in b_texts))
        self.assertIn("Focus in morning", b_texts)

    def test_m_e_beliefs_recency_limit_and_scope_validation(self):
        valid = {"global", "habits", "general"}
        with self.assertRaises(ValueError):
            memory.remember(self.app.db, "invalid_scope", "text", valid_scopes=valid)
        for i in range(16):
            memory.remember(self.app.db, "global", f"Belief #{i}", valid_scopes=valid)
        rows = memory.beliefs(self.app.db, ["global"])
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0]["text"], "Belief #15")

    def test_m_f_delete_requires_proposal_and_invalid_bid_rejected(self):
        t = tasks_mgr.submit_task_input(self.app, "Review pull requests", category="thesis")
        res = tasks_mgr.apply_task_edits(
            self.app,
            [
                {"action": "move_block", "block_id": 999999, "new_start": "2028-01-03T10:00"},
                {"action": "delete_task", "task_id": t["id"]},
            ],
            fallback_task_id=t["id"],
        )
        # Task must still exist until Inbox proposal approved; invalid block_id must report error
        self.assertIsNotNone(tasks_mgr.get_task_full(self.app, t["id"]))
        self.assertTrue(any("999999" in err for err in res["errors"]))
        props = proposals_mgr.list_proposals(self.app)
        self.assertTrue(any(p["status"] == "pending" and "delete" in p["title"].lower() for p in props))

    def test_a9_a10_m_d_scheduler_afternoon_tz_and_capacity(self):
        fixed_now = datetime(2028, 5, 8, 8, 0) # Monday
        sch = Scheduler(self.app.cfg, busy=[], now=fixed_now)
        res = sch.place([{"key": 1, "title": "Afternoons", "minutes": 60}], pref="afternoon")
        self.assertEqual(res["blocks"][0]["start"], "2028-05-08T13:00")

        # parse_deadline handles Z / timezone offsets
        dl = parse_deadline("2028-05-10T12:00:00Z")
        self.assertIsNotNone(dl)
        self.assertIsNone(dl.tzinfo)

        cap = free_capacity_before(self.app.cfg, [], {}, fixed_now + timedelta(days=2))
        self.assertGreater(cap["free_minutes"], 0)
        self.assertGreaterEqual(cap["work_days"], 2)

    def test_t1_t4_reschedule_keeps_done_and_realign_split_subtasks(self):
        t = tasks_mgr.submit_task_input(self.app, "Implement LLM pipeline and evaluate experiments", category="thesis")
        tid = t["id"]
        subs = self.app.db.q("SELECT * FROM subtasks WHERE task_id=? ORDER BY idx", (tid,))
        self.assertGreaterEqual(len(subs), 2)
        # Complete first subtask -> keep its block done on reschedule
        tasks_mgr.complete_subtask(self.app, subs[0]["id"], actual_minutes=35, done=True)
        d = self._future_weekday(4)
        tasks_mgr.reschedule_task_blocks(self.app, tid, earliest=f"{d}T09:00")
        done_blocks = self.app.db.q("SELECT * FROM blocks WHERE task_id=? AND status='done'", (tid,))
        todo_blocks = self.app.db.q("SELECT * FROM blocks WHERE task_id=? AND status!='done'", (tid,))
        self.assertGreaterEqual(len(done_blocks), 1)
        self.assertGreaterEqual(len(todo_blocks), 1)

        # Complete remaining subtasks -> reschedule returns cleanly without phantom "Work" block
        for s in subs[1:]:
            tasks_mgr.complete_subtask(self.app, s["id"], done=True)
        tasks_mgr.reschedule_task_blocks(self.app, tid)
        phantom = self.app.db.q("SELECT * FROM blocks WHERE task_id=? AND status!='done'", (tid,))
        self.assertEqual(len(phantom), 0)

    def test_m4_tools_read_file_cap(self):
        schema_fn = {t.name: t.fn for t in tools.source_tools(self.app)}["read_file"]
        with patch.object(sources, "read_file", return_value={"ok": True, "text": "x"}) as mock_rf:
            schema_fn("thesis", "foo.md", max_chars=99999)
            mock_rf.assert_called_once()
            passed = mock_rf.call_args.kwargs.get("max_chars")
            if passed is None and len(mock_rf.call_args.args) >= 4:
                passed = mock_rf.call_args.args[3]
            self.assertLessEqual(passed, 3400)


if __name__ == "__main__":
    unittest.main()
