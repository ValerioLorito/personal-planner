"""
test_llm.py — unit tests for LLM client configuration, presets, and repair logic.
"""
import os
import tempfile
import unittest
from unittest.mock import patch
from planner.config import LLM_PRESETS, apply_preset, DEFAULTS
from planner.db import DB
from planner.llm import LLM, extract_json, _try_repair_truncated_json, mask_api_key, load_provider_keys, save_provider_key


class TestLLM(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")

    def test_presets_exist(self):
        self.assertIn("gemini", LLM_PRESETS)
        self.assertIn("gemini-3.5", LLM_PRESETS)
        self.assertIn("gemini-3.8", LLM_PRESETS)
        self.assertIn("openrouter", LLM_PRESETS)

        gemini = LLM_PRESETS["gemini"]
        self.assertEqual(gemini["model"], "gemini-3.5-flash")
        self.assertIn("generativelanguage.googleapis.com", gemini["base_url"])
        self.assertEqual(gemini["daily_budget"], 1500)

    def test_apply_preset(self):
        cfg = {"llm": {"model": "old-model"}}
        apply_preset(cfg, "gemini")
        self.assertEqual(cfg["llm"]["model"], "gemini-3.5-flash")
        self.assertEqual(cfg["llm"]["provider"], "gemini")
        self.assertEqual(cfg["llm"]["daily_budget"], 1500)

        apply_preset(cfg, "openrouter")
        self.assertEqual(cfg["llm"]["model"], "openrouter/free")
        self.assertEqual(cfg["llm"]["daily_budget"], 50)

    def test_llm_budget_and_provider_detection(self):
        cfg = {"llm": {
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "model": "gemini-3.5-flash",
            "daily_budget": 1500,
            "watch_budget": 300,
            "key_file": "/tmp/non_existent_key_file_test"
        }}
        llm = LLM(cfg, self.db)
        b = llm.budget()
        self.assertEqual(b["provider"], "gemini")
        self.assertEqual(b["limit"], 1500)
        self.assertEqual(b["watch_limit"], 300)

    def test_api_key_fallbacks(self):
        cfg = {"llm": {
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "model": "gemini-2.5-flash",
            "api_key_env": "CUSTOM_ENV_KEY",
            "key_file": "/tmp/non_existent_test_key"
        }}
        llm = LLM(cfg, self.db)

        # Set GEMINI_API_KEY in environment
        os.environ["GEMINI_API_KEY"] = "AIzaSyTestGeminiKey123"
        try:
            self.assertEqual(llm.api_key(), "AIzaSyTestGeminiKey123")
        finally:
            del os.environ["GEMINI_API_KEY"]

    def test_json_extraction_and_repair(self):
        truncated = '{"title": "Test Task", "summary": "Cut off mid'
        repaired = _try_repair_truncated_json(truncated)
        self.assertIsNotNone(repaired)
        self.assertEqual(repaired.get("title"), "Test Task")

        text = 'Here is the plan:\n```json\n{"category": "thesis", "subtasks": []}\n```'
        extracted = extract_json(text)
        self.assertEqual(extracted.get("category"), "thesis")

    def test_mask_api_key(self):
        self.assertEqual(mask_api_key(""), "")
        self.assertEqual(mask_api_key(None), "")
        self.assertEqual(mask_api_key("12345"), "••••••••")
        self.assertEqual(mask_api_key("sk-or-v1-abcdef123456"), "sk-or-••••3456")

    def test_multi_provider_keys_save_load(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("planner.llm.DATA_DIR", tmpdir):
                # Initially empty
                self.assertEqual(load_provider_keys(), {})

                # Save Gemini key
                save_provider_key("gemini", "AIzaSyTestGemini123", active=True)
                keys = load_provider_keys()
                self.assertEqual(keys.get("gemini"), "AIzaSyTestGemini123")

                # Save OpenRouter key
                save_provider_key("openrouter", "sk-or-v1-testkey456")
                keys = load_provider_keys()
                self.assertEqual(keys.get("gemini"), "AIzaSyTestGemini123")
                self.assertEqual(keys.get("openrouter"), "sk-or-v1-testkey456")

                # Check LLM client retrieves correct key per provider
                cfg = {"llm": {"provider": "openrouter", "model": "test", "base_url": "https://openrouter.ai/api/v1"}}
                llm = LLM(cfg, self.db)
                self.assertEqual(llm.api_key("openrouter"), "sk-or-v1-testkey456")
                self.assertEqual(llm.api_key("gemini"), "AIzaSyTestGemini123")

                # Clear openrouter key
                save_provider_key("openrouter", "")
                keys = load_provider_keys()
                self.assertNotIn("openrouter", keys)
                self.assertEqual(keys.get("gemini"), "AIzaSyTestGemini123")

    def test_gemini_json_mode_and_503_fallback(self):
        import io
        import json
        import urllib.error
        cfg = {
            "llm": {
                "provider": "gemini",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                "model": "gemini-3.8-flash",
                "api_key_env": "GEMINI_API_KEY",
                "daily_budget": 1500,
                "watch_budget": 300,
            }
        }
        llm = LLM(cfg, self.db)
        seen_bodies = []

        class _FakeResp:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode()
            def read(self):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=120):
            body = json.loads(req.data.decode())
            seen_bodies.append(body)
            if body["model"] == "gemini-3.8-flash":
                raise urllib.error.HTTPError(
                    req.full_url, 503, "Service Unavailable", {},
                    io.BytesIO(b'{"error": {"message": "high demand"}}')
                )
            return _FakeResp({
                "model": body["model"],
                "choices": [{"message": {"content": '{"thought": "ok", "final": {"ok": true}}'}, "finish_reason": "stop"}]
            })

        with patch.object(llm, "api_key", return_value="AIzaSyFakeKey"), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch("time.sleep", return_value=None):
            out = llm.chat([{"role": "user", "content": "plan"}], purpose="task")

        self.assertIn('"final"', out)
        # Every Gemini agent request must send response_format=json_object to prevent MALFORMED_FUNCTION_CALL
        self.assertTrue(all(b.get("response_format") == {"type": "json_object"} for b in seen_bodies))
        # Must have tried primary gemini-3.8-flash then fallen back to gemini-3.5-flash
        self.assertEqual(seen_bodies[0]["model"], "gemini-3.8-flash")
        self.assertEqual(seen_bodies[-1]["model"], "gemini-3.5-flash")


if __name__ == "__main__":
    unittest.main()
