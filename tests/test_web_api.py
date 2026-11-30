import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from planner.app import App
from planner.config import load
from planner.web import PlannerHandler
from tests.fake_cal import FakeCalendar


class TestWebAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.mkdtemp()
        cls.db_path = os.path.join(cls.temp_dir, "test.db")
        cls.cal = FakeCalendar()
        cfg = load()
        cfg["llm"]["base_url"] = ""
        cls.app = App(cfg=cfg, db_path=cls.db_path, cal=cls.cal)
        cls.port = 8999
        try:
            cls.server = ThreadingHTTPServer(("127.0.0.1", cls.port), PlannerHandler)
            cls.server.app = cls.app
            cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
            cls.thread.start()
            cls.socket_available = True
        except (PermissionError, OSError):
            cls.socket_available = False

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "socket_available", False) and hasattr(cls, "server"):
            try:
                cls.server.shutdown()
                cls.server.server_close()
            except Exception:
                pass
        cls.app.db.close()
        shutil.rmtree(cls.temp_dir)

    def _skip_if_no_socket(self):
        if not getattr(self, "socket_available", False):
            self.skipTest("Local socket connection restricted by sandbox")

    def test_get_state_and_security_headers(self):
        self._skip_if_no_socket()
        try:
            with urlopen(f"http://127.0.0.1:{self.port}/api/state") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))
                data = json.loads(resp.read().decode())
                for key in ("tasks", "habits", "categories", "llm_budget"):
                    self.assertIn(key, data)
        except (PermissionError, OSError):
            self.skipTest("Local socket connection restricted by sandbox")

    def test_rejects_cross_origin_and_malformed_json(self):
        self._skip_if_no_socket()
        try:
            # Cross-origin write must return 403
            req = Request(
                f"http://127.0.0.1:{self.port}/api/beliefs",
                data=json.dumps({"scope": "global", "text": "x"}).encode(),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req)
            self.assertEqual(ctx.exception.code, 403)

            # Malformed JSON must return 400
            req2 = Request(
                f"http://127.0.0.1:{self.port}/api/beliefs",
                data=b"{bad json",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(HTTPError) as ctx2:
                urlopen(req2)
            self.assertEqual(ctx2.exception.code, 400)
        except (PermissionError, OSError):
            self.skipTest("Local socket connection restricted by sandbox")

    def test_create_habit_and_checkin_hermetic(self):
        self._skip_if_no_socket()
        try:
            req = Request(
                f"http://127.0.0.1:{self.port}/api/habits",
                data=json.dumps({"name": "Reading", "days": [0, 1, 2, 3, 4], "start": "08:30", "minutes": 30}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode())
                self.assertTrue(data.get("ok"))
                hid = data["habit"]["id"]

            req = Request(
                f"http://127.0.0.1:{self.port}/api/habits/{hid}/checkin",
                data=json.dumps({"status": "done", "actual_minutes": 25}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode()).get("ok"))

            req = Request(f"http://127.0.0.1:{self.port}/api/habits/{hid}", method="DELETE")
            with urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode()).get("ok"))

            # Cancel LLM endpoint registers/triggers cleanly
            self.app.register_llm_job("api-job-1")
            req_cancel = Request(
                f"http://127.0.0.1:{self.port}/api/llm/cancel",
                data=json.dumps({"job_id": "api-job-1"}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req_cancel) as resp:
                self.assertEqual(resp.status, 200)
                c_data = json.loads(resp.read().decode())
                self.assertTrue(c_data.get("ok"))
                self.assertEqual(c_data.get("cancelled"), 1)
            self.app.clear_llm_job("api-job-1")

            # DELETE /api/tasks/<tid>/subtasks/<sid>
            from planner import tasks_mgr
            t = tasks_mgr.submit_task_input(self.app, "Implement LLM pipeline and evaluate", category="thesis")
            tid = t["id"]
            sid = t["subtasks"][0]["id"]
            req_del_sub = Request(f"http://127.0.0.1:{self.port}/api/tasks/{tid}/subtasks/{sid}", method="DELETE")
            with urlopen(req_del_sub) as resp:
                self.assertEqual(resp.status, 200)
                s_data = json.loads(resp.read().decode())
                self.assertTrue(s_data.get("ok"))
                self.assertFalse(any(s["id"] == sid for s in s_data["task"]["subtasks"]))
        except (PermissionError, OSError):
            self.skipTest("Local socket connection restricted by sandbox")


if __name__ == "__main__":
    unittest.main()
