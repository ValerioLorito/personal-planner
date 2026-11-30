"""
llm.py — OpenAI-compatible chat client with a daily request budget.

OpenRouter's free tier allows ~50 requests/day, so every call is counted in
`llm_calls` and refused (LLMUnavailable) once the day's budget is spent. The
calendar watcher has its own, smaller sub-budget so background reactions can
never starve the user's own requests.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date

from .config import DATA_DIR, LLM_PRESETS, expand
from .db import now_iso


class LLMUnavailable(Exception):
    """Not configured, out of budget, or the endpoint failed."""


class LLMCancelled(Exception):
    """Generation explicitly stopped by user."""


_SECRET_WRITE_LOCK = threading.Lock()


def _write_secret_file(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def mask_api_key(k: str) -> str:
    if not k:
        return ""
    k = str(k).strip()
    if len(k) <= 8:
        return "••••••••"
    return k[:6] + "••••" + k[-4:]


def load_provider_keys() -> dict:
    keys_json_path = os.path.join(DATA_DIR, "llm_keys.json")
    keys_dict = {}
    json_exists = os.path.exists(keys_json_path)
    if json_exists:
        try:
            with open(keys_json_path, encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    keys_dict = data
        except Exception:
            keys_dict = {}
    else:
        # One-time migration from legacy data/llm_key when llm_keys.json does not exist yet
        legacy_path = os.path.join(DATA_DIR, "llm_key")
        if os.path.exists(legacy_path):
            try:
                with open(legacy_path, encoding="utf-8") as f:
                    old_k = f.read().strip()
                    if old_k:
                        keys_dict["gemini"] = old_k
            except Exception:
                pass

    return keys_dict


def save_provider_key(provider: str, key: str, active: bool = False):
    prov = (provider or "gemini").strip().lower()
    with _SECRET_WRITE_LOCK:
        keys_dict = load_provider_keys()
        clean_k = str(key or "").strip()
        if clean_k:
            keys_dict[prov] = clean_k
        else:
            keys_dict.pop(prov, None)

        keys_json_path = os.path.join(DATA_DIR, "llm_keys.json")
        _write_secret_file(keys_json_path, json.dumps(keys_dict, indent=2))

        prov_file = os.path.join(DATA_DIR, f"llm_key_{prov}")
        if clean_k:
            _write_secret_file(prov_file, clean_k)
        else:
            if os.path.exists(prov_file):
                try:
                    os.remove(prov_file)
                except OSError:
                    pass


class LLM:
    def __init__(self, cfg: dict, db):
        self.cfg = cfg
        self.db = db
        self._budget_lock = threading.Lock()
        self._inflight = 0
        self._inflight_watch = 0

    # ---- configuration ----
    @property
    def c(self) -> dict:
        return self.cfg["llm"]

    def api_key(self, provider: str = None) -> str:
        prov = (provider or self.c.get("provider") or ("gemini" if "googleapis.com" in (self.c.get("base_url") or "") else "custom")).strip().lower()
        env = self.c.get("api_key_env") if (not provider or provider == self.c.get("provider")) else None
        if env and os.environ.get(env):
            return os.environ[env].strip()
        if prov == "gemini":
            for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                if os.environ.get(k):
                    return os.environ[k].strip()
        elif prov == "openrouter":
            if os.environ.get("OPENROUTER_API_KEY"):
                return os.environ["OPENROUTER_API_KEY"].strip()
        elif prov == "openai":
            if os.environ.get("OPENAI_API_KEY"):
                return os.environ["OPENAI_API_KEY"].strip()
        elif prov == "groq":
            if os.environ.get("GROQ_API_KEY"):
                return os.environ["GROQ_API_KEY"].strip()
        elif prov == "custom":
            for k in ("CUSTOM_API_KEY", "OPENAI_API_KEY"):
                if os.environ.get(k):
                    return os.environ[k].strip()

        # Check llm_keys.json
        keys_dict = load_provider_keys()
        if keys_dict.get(prov):
            return str(keys_dict[prov]).strip()

        # Check provider-specific file
        prov_file = os.path.join(DATA_DIR, f"llm_key_{prov}")
        if os.path.exists(prov_file):
            try:
                with open(prov_file, encoding="utf-8") as f:
                    val = f.read().strip()
                    if val:
                        return val
            except Exception:
                pass

        # Explicit key_file config OR legacy data/llm_key only when llm_keys.json does not exist yet
        explicit_file = expand(self.c.get("key_file") or "")
        if explicit_file and os.path.exists(explicit_file):
            try:
                with open(explicit_file, encoding="utf-8") as f:
                    val = f.read().strip()
                    if val and (not provider or provider == self.c.get("provider")):
                        return val
            except Exception:
                pass
        keys_json_path = os.path.join(DATA_DIR, "llm_keys.json")
        if prov == "gemini" and not os.path.exists(keys_json_path):
            legacy_path = os.path.join(DATA_DIR, "llm_key")
            if os.path.exists(legacy_path):
                try:
                    with open(legacy_path, encoding="utf-8") as f:
                        old = f.read().strip()
                        if old:
                            return old
                except Exception:
                    pass
        return ""

    def ready(self) -> bool:
        prov = (self.c.get("provider") or "").lower()
        if prov == "ollama":
            return bool(self.c.get("base_url") and self.c.get("model"))
        return bool(self.c.get("base_url") and self.c.get("model") and
                    (self.api_key() or not self.c.get("api_key_env")))

    # ---- budget ----
    def used_today(self, purpose_prefix: str = "") -> int:
        today = date.today().isoformat()
        if purpose_prefix:
            row = self.db.one(
                "SELECT COUNT(*) n FROM llm_calls WHERE day=? AND purpose != 'test' AND ok=1 AND purpose LIKE ?",
                (today, purpose_prefix + "%")
            )
        else:
            row = self.db.one(
                "SELECT COUNT(*) n FROM llm_calls WHERE day=? AND purpose != 'test' AND ok=1",
                (today,)
            )
        return int(row["n"]) if row else 0

    def budget(self) -> dict:
        used = self.used_today()
        watch = self.used_today("watch")
        base_url = (self.c.get("base_url") or "").lower()
        is_gemini = "googleapis" in base_url
        inferred_prov = "gemini" if is_gemini else ("openrouter" if "openrouter" in base_url else ("openai" if "openai.com" in base_url else ("groq" if "groq.com" in base_url else ("ollama" if "localhost" in base_url or "127.0.0.1" in base_url else "custom"))))
        provider = (self.c.get("provider") or inferred_prov).lower()
        preset = LLM_PRESETS.get(provider, {})
        default_daily = preset.get("daily_budget", 1500 if provider == "gemini" else 50)
        default_watch = preset.get("watch_budget", 300 if provider == "gemini" else 12)
        raw_limit = self.c.get("daily_budget")
        raw_watch = self.c.get("watch_budget")
        # If provider isn't gemini but merged default 1500/300 leaked from DEFAULTS, use provider preset defaults
        if provider != "gemini" and raw_limit == 1500 and "daily_budget" in preset:
            limit = int(preset["daily_budget"])
        else:
            limit = int(raw_limit if raw_limit is not None else default_daily)
        if provider != "gemini" and raw_watch == 300 and "watch_budget" in preset:
            watch_limit = int(preset["watch_budget"])
        else:
            watch_limit = int(raw_watch if raw_watch is not None else default_watch)
        return {
            "used": used,
            "limit": limit,
            "watch_used": watch,
            "watch_limit": watch_limit,
            "remaining": max(0, limit - used),
            "ready": self.ready(),
            "model": self.c.get("model", ""),
            "provider": provider,
            "base_url": self.c.get("base_url", ""),
            "has_key": bool(self.api_key()) or provider == "ollama",
        }

    def can_call(self, purpose: str) -> bool:
        if purpose == "test":
            return self.ready()
        with self._budget_lock:
            b = self.budget()
            if not b["ready"] or (b["used"] + self._inflight) >= b["limit"]:
                return False
            if purpose.startswith("watch") and (b["watch_used"] + self._inflight_watch) >= b["watch_limit"]:
                return False
            return True

    def test_connection(self) -> dict:
        """Verify endpoint and credentials with a tiny test call."""
        if not self.ready():
            return {"ok": False, "error": "LLM not configured (missing model, URL, or API key)"}
        try:
            reply = self.chat([{"role": "user", "content": "Respond with the single word: OK"}],
                              purpose="test", max_tokens=64)
            return {"ok": True, "reply": reply.strip(), "model": self.c.get("model", "")}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ---- the call ----
    def chat(self, messages: list, purpose: str, max_tokens: int = 4500, cancel_event=None) -> str:
        if cancel_event and cancel_event.is_set():
            raise LLMCancelled("Stopped by user")
        is_test = (purpose == "test")
        is_watch = purpose.startswith("watch")
        if not self.ready():
            raise LLMUnavailable("LLM not configured (base_url/model/key)")
        with self._budget_lock:
            b = self.budget()
            if not is_test:
                if (b["used"] + self._inflight) >= b["limit"]:
                    raise LLMUnavailable("daily LLM budget exhausted (%d/%d used)" % (b["used"], b["limit"]))
                if is_watch and (b["watch_used"] + self._inflight_watch) >= b["watch_limit"]:
                    raise LLMUnavailable("daily LLM budget exhausted (%d/%d used, watcher cap reached)" % (b["used"], b["limit"]))
                self._inflight += 1
                if is_watch:
                    self._inflight_watch += 1

        try:
            url = self.c["base_url"].rstrip("/") + "/chat/completions"
            url_low = url.lower()
            is_gemini = "generativelanguage.googleapis.com" in url_low
            primary_model = self.c["model"]

            headers = {"Content-Type": "application/json"}
            if "openrouter.ai" in url_low:
                headers["HTTP-Referer"] = "http://127.0.0.1/planner"
                headers["X-Title"] = "Planner"
            key = self.api_key()
            if key:
                headers["Authorization"] = "Bearer " + key

            timeout_sec = min(int(self.c.get("timeout", 120)), 30) if is_test else int(self.c.get("timeout", 120))
            if is_gemini:
                # If the selected Gemini model is overloaded (503 high demand) or unavailable, try stable Flash fallbacks
                fallbacks = [m for m in ("gemini-3.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite") if m != primary_model]
                model_candidates = [primary_model] + ([] if is_test else fallbacks)
            else:
                model_candidates = [primary_model]

            def _sleep_cancelable(sec: float):
                steps = max(1, int(sec / 0.1))
                for _ in range(steps):
                    if cancel_event and cancel_event.is_set():
                        raise LLMCancelled("Stopped by user")
                    time.sleep(0.1)

            last_err = ""
            for m_idx, model_id in enumerate(model_candidates):
                use_json_fmt = bool(is_gemini and not is_test)
                max_attempts = 2 if m_idx == 0 else 1
                for attempt in range(max_attempts):
                    if cancel_event and cancel_event.is_set():
                        raise LLMCancelled("Stopped by user")
                    body = {
                        "model": model_id,
                        "messages": messages,
                        "temperature": self.c.get("temperature", 0.2),
                        "max_tokens": max_tokens,
                    }
                    # Cap reasoning tokens on OpenRouter so reasoning models don't starve content
                    if "openrouter.ai" in url_low:
                        body["reasoning"] = {"max_tokens": 800}
                    if is_gemini:
                        if use_json_fmt:
                            # Prevents Gemini's OpenAI-compat endpoint from emitting MALFORMED_FUNCTION_CALL on tool-JSON prompts
                            body["response_format"] = {"type": "json_object"}
                        if is_test:
                            body["reasoning_effort"] = "low"

                    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
                    try:
                        raw_result = [None, None]  # [payload_dict, exc]
                        done_evt = threading.Event()

                        def _do_request():
                            try:
                                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                                    raw_result[0] = json.loads(resp.read().decode("utf-8", "replace"))
                            except Exception as ex:
                                raw_result[1] = ex
                            finally:
                                done_evt.set()

                        if cancel_event is not None:
                            t = threading.Thread(target=_do_request, daemon=True)
                            t.start()
                            while not done_evt.wait(timeout=0.15):
                                if cancel_event.is_set():
                                    raise LLMCancelled("Stopped by user")
                            if cancel_event.is_set():
                                raise LLMCancelled("Stopped by user")
                            if raw_result[1] is not None:
                                raise raw_result[1]
                            payload = raw_result[0]
                        else:
                            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                                payload = json.loads(resp.read().decode("utf-8", "replace"))

                        if payload.get("error"):
                            err_val = payload["error"]
                            msg = err_val.get("message", err_val) if isinstance(err_val, dict) else str(err_val)
                            last_err = str(msg)[:300]
                            self._record(purpose, False, payload.get("model", model_id), last_err)
                            break
                        choice = (payload.get("choices") or [{}])[0]
                        msg = choice.get("message", {})
                        text = msg.get("content") or ""
                        # If content is empty but model produced reasoning, check if reasoning has the text/JSON
                        if not text.strip() and msg.get("reasoning"):
                            text = msg["reasoning"]
                        model_name = payload.get("model", "") or model_id
                        if not text.strip():
                            finish = choice.get("finish_reason", "unknown")
                            last_err = "empty completion (finish_reason: %s) from %s" % (finish, model_name or "model")
                            self._record(purpose, False, model_name, last_err)
                            if "MALFORMED_FUNCTION_CALL" in str(finish) and attempt + 1 < max_attempts:
                                _sleep_cancelable(1.0)
                                continue
                            break
                        self._record(purpose, True, model_name, "")
                        return strip_think(text)
                    except LLMCancelled:
                        raise
                    except urllib.error.HTTPError as e:
                        detail = e.read().decode("utf-8", "replace")[:500]
                        msg = detail
                        try:
                            p = json.loads(detail)
                            if isinstance(p, list) and p and isinstance(p[0], dict):
                                p = p[0]
                            if isinstance(p, dict) and "error" in p:
                                e_val = p["error"]
                                msg = e_val.get("message", detail) if isinstance(e_val, dict) else str(e_val)
                        except Exception:
                            pass
                        last_err = "HTTP %d: %s" % (e.code, msg)
                        self._record(purpose, False, model_id, last_err)
                        # If Gemini rejects response_format / reasoning_effort with HTTP 400, retry once without them
                        if e.code == 400 and is_gemini and use_json_fmt and attempt + 1 < max_attempts:
                            use_json_fmt = False
                            continue
                        if e.code in (429, 502, 503, 504) and attempt + 1 < max_attempts:
                            _sleep_cancelable(2.5 if is_gemini else 4.0)
                            continue
                        # Only fall back to another Gemini model on transient overload / model-not-found
                        if is_gemini and e.code in (404, 429, 502, 503, 504):
                            break
                        raise LLMUnavailable(last_err)
                    except Exception as e:  # network, timeout, bad JSON
                        last_err = "%s: %s" % (type(e).__name__, e)
                        self._record(purpose, False, model_id, last_err)
                        if "timed out" in last_err.lower() and attempt + 1 < max_attempts:
                            _sleep_cancelable(1.5)
                            continue
                        break
            raise LLMUnavailable(last_err or "LLM call failed")
        finally:
            if not is_test:
                with self._budget_lock:
                    self._inflight = max(0, self._inflight - 1)
                    if is_watch:
                        self._inflight_watch = max(0, self._inflight_watch - 1)

    def _record(self, purpose, ok, model, error):
        self.db.insert("llm_calls", {"ts": now_iso(), "day": date.today().isoformat(),
                                     "purpose": purpose, "ok": 1 if ok else 0,
                                     "model": model, "error": error[:500]})


def strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def _try_repair_truncated_json(s: str) -> dict | None:
    s = s.strip()
    if not s.startswith("{"):
        return None
    in_str, esc = False, False
    stack = []
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in ('{', '['):
                stack.append('}' if ch == '{' else ']')
            elif ch in ('}', ']') and stack:
                if stack[-1] == ch:
                    stack.pop()
    repair = s
    if in_str:
        repair += '"'
    repair = re.sub(r',\s*$', '', repair)
    while stack:
        repair += stack.pop()
    try:
        obj = json.loads(repair)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    return None


def extract_json(text: str):
    """First balanced JSON object in `text` (handles ```json fences, prose, and truncated objects)."""
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fence.group(1)] if fence else []
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start:i + 1])
                    break
        start = text.find("{", start + 1) if not candidates else -1
    for cand in candidates:
        for attempt in (cand, re.sub(r",\s*([}\]])", r"\1", cand)):
            try:
                obj = json.loads(attempt)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue

    # Attempt repair if cut off before closing
    if "{" in text:
        start_idx = text.find("{")
        repaired = _try_repair_truncated_json(text[start_idx:])
        if repaired:
            return repaired

    return None
