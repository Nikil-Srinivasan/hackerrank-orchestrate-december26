"""Single entry point for model calls: call_llm(prompt, model, json_schema=None, media=None).

Configuration (no model names in this file):
- code/model_config.json holds the fallback list per phase ("plan", "write", "media") and the
  free-tier limits per model (rpm, tpm, rpd).
- PLAN_MODELS / WRITE_MODELS / MEDIA_MODELS in the repo-root .env override the lists
  (comma-separated). A "groq:" prefix routes a model to Groq's OpenAI-compatible API.

Behaviour:
- temperature 0, JSON output (application/json where supported; else JSON is parsed from text).
- Client-side pacing per model: never more than rpm requests, or tpm estimated input tokens
  (chars/4), in any 60-second window. The window is seeded from usage.jsonl at start-up.
- Daily quota: requests sent today (Pacific day) are counted from usage.jsonl. A model that
  reaches its rpd, or returns a per-day 429, is marked exhausted until the next midnight
  Pacific in code/cache/quota.json and skipped.
- Per-minute 429 / 5xx / timeouts: wait (server retry delay, else exponential backoff) and
  retry the same model, up to 5 tries; then the next model in the list.
- Every request (and every cache hit) is appended to code/cache/usage.jsonl with the model
  that answered. Successful responses are cached in code/cache/llm/<sha256>.json.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

CODE_DIR = Path(__file__).resolve().parent
REPO_ROOT = CODE_DIR.parent
CACHE_DIR = CODE_DIR / "cache"
LLM_CACHE = CACHE_DIR / "llm"
USAGE_LOG = CACHE_DIR / "usage.jsonl"
QUOTA_FILE = CACHE_DIR / "quota.json"
CONFIG_FILE = CODE_DIR / "model_config.json"

load_dotenv(REPO_ROOT / ".env")
CONFIG = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
ENV_KEYS = {"plan": ("PLAN_MODELS", "PLAN_MODEL"), "write": ("WRITE_MODELS", "WRITE_MODEL"),
            "media": ("MEDIA_MODELS", "MEDIA_MODEL")}

MAX_TRIES = 5
BASE_DELAY_S = 2.0
MAX_DELAY_S = 65.0
WINDOW_S = 60.0
TIMEOUT_S = float(os.getenv("LLM_TIMEOUT_S", "120"))

_NO_JSON_MODE: set[str] = set()  # models that rejected response_mime_type at runtime
_clients: dict[str, Any] = {}
_LOCK = threading.RLock()  # guards quota counts, usage log, pacing windows and client creation
OVERLOAD_SWITCH_AFTER = 2  # consecutive 503/504/timeouts on one model before moving to the next


class LLMError(RuntimeError):
    kind = "error"


class _Retryable(Exception):
    def __init__(self, msg: str, retry_after: float | None = None, daily: bool = False,
                 status: int | None = None):
        super().__init__(msg)
        self.retry_after = retry_after
        self.daily = daily
        self.status = status

    @property
    def overloaded(self) -> bool:
        """503 / 504 / client-side timeout: the model is busy, another model may answer at once."""
        return self.status in (503, 504) or self.status is None and "timeout" in str(self).lower()


# --------------------------------------------------------------------------- config

def model_chain(model: str | list[str] | None) -> list[str]:
    """Resolve a phase name / model name / list into an ordered list of model names."""
    if isinstance(model, (list, tuple)):
        return [m for m in model if m]
    key = (model or "write").strip()
    if key in ENV_KEYS:
        raw = next((os.getenv(k) for k in ENV_KEYS[key] if os.getenv(k)), None)
        names = raw.split(",") if raw else CONFIG["chains"][key]
        return [m.strip() for m in names if m.strip()]
    return [key]


def limits_for(model: str) -> dict:
    return CONFIG.get("limits", {}).get(model, {"rpm": None, "tpm": None, "rpd": None})


# --------------------------------------------------------------------------- Pacific day

def _pacific_offset(dt_utc: datetime) -> timedelta:
    """UTC offset for US Pacific time (PDT from 2nd Sunday of March 2am to 1st Sunday of Nov 2am)."""
    try:
        from zoneinfo import ZoneInfo
        return dt_utc.astimezone(ZoneInfo("America/Los_Angeles")).utcoffset()
    except Exception:
        y = dt_utc.year
        mar = date(y, 3, 8 + (6 - date(y, 3, 8).weekday()) % 7)   # 2nd Sunday of March
        nov = date(y, 11, 1 + (6 - date(y, 11, 1).weekday()) % 7)  # 1st Sunday of November
        dst_start = datetime(y, 3, mar.day, 10, tzinfo=timezone.utc)  # 2am PST = 10:00 UTC
        dst_end = datetime(y, 11, nov.day, 9, tzinfo=timezone.utc)    # 2am PDT = 09:00 UTC
        return timedelta(hours=-7) if dst_start <= dt_utc < dst_end else timedelta(hours=-8)


def pacific_date(dt_utc: datetime | None = None) -> date:
    dt_utc = dt_utc or datetime.now(timezone.utc)
    return (dt_utc + _pacific_offset(dt_utc)).date()


def next_pacific_midnight_utc(dt_utc: datetime | None = None) -> datetime:
    dt_utc = dt_utc or datetime.now(timezone.utc)
    tomorrow = pacific_date(dt_utc) + timedelta(days=1)
    guess = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 8, tzinfo=timezone.utc)
    return guess - (_pacific_offset(guess) + timedelta(hours=8))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- usage log / quota state

def _counts_as_request(entry: dict) -> bool:
    """A real request that counts toward the daily quota: sent (not a cache hit), not rejected by a 429."""
    return not entry.get("cached") and not str(entry.get("error") or "").startswith("429")


def read_usage() -> list[dict]:
    if not USAGE_LOG.exists():
        return []
    out = []
    for line in USAGE_LOG.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


class _QuotaTracker:
    """Requests sent today per model, and models marked exhausted until a reset time."""

    def __init__(self):
        self.day = pacific_date()
        self.sent: dict[str, int] = {}
        for e in read_usage():
            if e.get("ts") and _counts_as_request(e) and pacific_date(_parse_ts(e["ts"])) == self.day:
                self.sent[e["model"]] = self.sent.get(e["model"], 0) + 1
        self.exhausted: dict[str, str] = {}
        if QUOTA_FILE.exists():
            try:
                self.exhausted = json.loads(QUOTA_FILE.read_text(encoding="utf-8")).get("exhausted", {})
            except json.JSONDecodeError:
                self.exhausted = {}

    def _roll_day(self):
        today = pacific_date()
        if today != self.day:
            self.day, self.sent = today, {}

    def is_exhausted(self, model: str) -> str | None:
        """Reason string if the model must be skipped today, else None."""
        with _LOCK:
            return self._is_exhausted(model)

    def _is_exhausted(self, model: str) -> str | None:
        self._roll_day()
        until = self.exhausted.get(model)
        if until and _parse_ts(until) > datetime.now(timezone.utc):
            return f"daily quota exhausted until {until}"
        rpd = limits_for(model).get("rpd")
        if rpd is not None and self.sent.get(model, 0) >= rpd:
            self.mark_exhausted(model, "local count reached rpd")
            return f"daily limit {rpd} reached"
        return None

    def record_request(self, model: str):
        with _LOCK:
            self._roll_day()
            self.sent[model] = self.sent.get(model, 0) + 1

    def mark_exhausted(self, model: str, reason: str):
        with _LOCK:
            self._mark_exhausted(model, reason)

    def _mark_exhausted(self, model: str, reason: str):
        until = next_pacific_midnight_utc().strftime("%Y-%m-%dT%H:%M:%SZ")
        self.exhausted[model] = until
        state = {"exhausted": self.exhausted, "updated": _utc_now_iso(),
                 "last_reason": {model: reason[:200]}}
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        QUOTA_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")


class _Pacer:
    """Sliding 60-second window of (time, est_tokens) per model."""

    def __init__(self):
        self.windows: dict[str, deque] = {}
        now = time.time()
        for e in read_usage():
            if e.get("cached") or not e.get("ts"):
                continue
            t = _parse_ts(e["ts"]).timestamp()
            if now - t < WINDOW_S:
                self.windows.setdefault(e["model"], deque()).append((t, e.get("est_tokens") or e.get("prompt_tokens") or 0))

    def wait(self, model: str, est_tokens: int) -> float:
        lim = limits_for(model)
        rpm, tpm = lim.get("rpm"), lim.get("tpm")
        waited = 0.0
        while True:
            with _LOCK:  # shared across threads: check and reserve a slot atomically
                win = self.windows.setdefault(model, deque())
                now = time.time()
                while win and now - win[0][0] >= WINDOW_S:
                    win.popleft()
                over_rpm = rpm is not None and len(win) >= rpm
                over_tpm = tpm is not None and win and sum(t for _, t in win) + est_tokens > tpm
                if not (over_rpm or over_tpm):
                    win.append((now, est_tokens))
                    return waited
                pause = max(0.05, WINDOW_S - (now - win[0][0]) + 0.05)
            time.sleep(pause)
            waited += pause


_quota: _QuotaTracker | None = None
_pacer: _Pacer | None = None


def _state() -> tuple[_QuotaTracker, _Pacer]:
    global _quota, _pacer
    with _LOCK:
        if _quota is None:
            _quota, _pacer = _QuotaTracker(), _Pacer()
        return _quota, _pacer


# --------------------------------------------------------------------------- helpers

def _media_parts(media: list[str | Path] | None) -> list[tuple[bytes, str, str]]:
    parts = []
    for p in media or []:
        path = Path(p)
        if not path.exists():
            continue
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append((path.read_bytes(), mime, path.name))
    return parts


def _cache_key(model: str, prompt: str, media: list[tuple[bytes, str, str]]) -> str:
    h = hashlib.sha256()
    h.update(model.encode())
    h.update(b"\0")
    h.update(prompt.encode())
    for data, mime, _ in media:
        h.update(b"\0" + mime.encode() + b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()


def estimate_tokens(prompt: str) -> int:
    return max(1, len(prompt) // 4)


def parse_json(text: str) -> Any:
    """Parse JSON, tolerating code fences or prose around one JSON object/array."""
    if text is None:
        raise ValueError("empty response")
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        starts = [i for i in (t.find("{"), t.find("[")) if i >= 0]
        if not starts:
            raise
        start = min(starts)
        end = max(t.rfind("}"), t.rfind("]"))
        return json.loads(t[start:end + 1])


RUN_ID: str | None = os.environ.get("RUN_ID") or None  # set by main.py for each batch run
# Cache-only mode (main.py --cache-only): answer from code/cache/llm/ or raise; never send a request.
CACHE_ONLY: bool = os.environ.get("LLM_CACHE_ONLY", "").lower() in ("1", "true", "yes")


def _log_usage(entry: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if RUN_ID:
        entry = {**entry, "run_id": RUN_ID}
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _LOCK, USAGE_LOG.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line)


def _retry_after_from(exc: Exception) -> float | None:
    """Extract a server-suggested delay ('retryDelay': '17s' or Retry-After header)."""
    text = str(exc)
    m = re.search(r"retry[_ ]?delay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", text, re.I) \
        or re.search(r"retry in (\d+(?:\.\d+)?)\s*s", text, re.I)
    if m:
        return float(m.group(1))
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) or {}
    try:
        ra = headers.get("retry-after") or headers.get("Retry-After")
        return float(ra) if ra else None
    except (TypeError, ValueError):
        return None


def is_daily_quota_error(text: str) -> bool:
    """Gemini names the violated quota, e.g. GenerateRequestsPerDayPerProjectPerModel-FreeTier."""
    return bool(re.search(r"PerDay|per[ _-]day|daily", text, re.I))


def _status_of(exc: Exception) -> int | None:
    for attr in ("code", "status_code", "status"):
        v = getattr(exc, attr, None)
        if isinstance(v, int):
            return v
    m = re.match(r"\s*(\d{3})\b", str(exc))
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------- providers

def _gemini_client():
    with _LOCK:
        return _make_gemini_client()


def _make_gemini_client():
    if "gemini" not in _clients:
        from google import genai
        from google.genai import types

        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise LLMError("GEMINI_API_KEY is not set in the repo-root .env")
        _clients["gemini"] = genai.Client(
            api_key=key, http_options=types.HttpOptions(timeout=int(TIMEOUT_S * 1000))
        )
    return _clients["gemini"]


def _call_gemini(model: str, prompt: str, media, json_mode: bool) -> tuple[str, dict]:
    from google.genai import errors, types

    client = _gemini_client()
    contents: list[Any] = [types.Part.from_bytes(data=d, mime_type=m) for d, m, _ in media]
    contents.append(prompt)
    cfg = {"temperature": 0}
    if json_mode and model not in _NO_JSON_MODE:
        cfg["response_mime_type"] = "application/json"
    try:
        resp = client.models.generate_content(
            model=model, contents=contents, config=types.GenerateContentConfig(**cfg)
        )
    except errors.APIError as exc:
        code = getattr(exc, "code", None) or _status_of(exc)
        msg = str(exc)
        if code == 400 and "response_mime_type" in cfg and re.search(r"mime|json mode|JSON", msg, re.I):
            _NO_JSON_MODE.add(model)  # model has no JSON mode: ask again in plain text
            return _call_gemini(model, prompt, media, json_mode)
        if code == 429:
            raise _Retryable(f"429: {msg[:400]}", _retry_after_from(exc), daily=is_daily_quota_error(msg),
                             status=429) from exc
        if code in (408,) or (code and code >= 500):
            raise _Retryable(f"{code}: {msg[:300]}", _retry_after_from(exc), status=code) from exc
        raise LLMError(f"{model}: {code}: {msg[:300]}") from exc
    except (TimeoutError, ConnectionError) as exc:
        raise _Retryable(f"timeout/connection: {exc}") from exc
    except Exception as exc:  # httpx timeouts and similar transport errors
        if "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower():
            raise _Retryable(f"timeout: {exc}") from exc
        raise

    um = resp.usage_metadata
    usage = {
        "prompt_tokens": getattr(um, "prompt_token_count", None) or 0,
        "output_tokens": getattr(um, "candidates_token_count", None) or 0,
        "thinking_tokens": getattr(um, "thoughts_token_count", None) or 0,
    }
    return resp.text or "", usage


def _call_groq(model: str, prompt: str, media, json_mode: bool) -> tuple[str, dict]:
    """Groq via its OpenAI-compatible API. Text only."""
    import openai

    if media:
        raise LLMError("groq provider does not accept media in this agent")
    if "groq" not in _clients:
        key = os.getenv("GROQ_API_KEY")
        if not key or key == "optional":
            raise LLMError("GROQ_API_KEY is not set")
        _clients["groq"] = openai.OpenAI(api_key=key, base_url="https://api.groq.com/openai/v1",
                                         timeout=TIMEOUT_S)
    kwargs = {"response_format": {"type": "json_object"}} if json_mode else {}
    try:
        resp = _clients["groq"].chat.completions.create(
            model=model, temperature=0, messages=[{"role": "user", "content": prompt}], **kwargs
        )
    except openai.RateLimitError as exc:
        raise _Retryable(f"429: {exc}", _retry_after_from(exc), daily=is_daily_quota_error(str(exc))) from exc
    except (openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError) as exc:
        raise _Retryable(str(exc)) from exc
    except openai.APIError as exc:
        raise LLMError(f"groq {model}: {exc}") from exc
    u = resp.usage
    return resp.choices[0].message.content or "", {
        "prompt_tokens": getattr(u, "prompt_tokens", 0) or 0,
        "output_tokens": getattr(u, "completion_tokens", 0) or 0,
        "thinking_tokens": 0,
    }


def _provider_call(model: str, prompt: str, media, json_mode: bool) -> tuple[str, dict]:
    if model.startswith("groq:"):
        return _call_groq(model.split(":", 1)[1], prompt, media, json_mode)
    return _call_gemini(model, prompt, media, json_mode)


# --------------------------------------------------------------------------- public

def call_llm(prompt: str, model: str | list[str] | None = "write", json_schema: dict | None = None,
             media: list[str | Path] | None = None, phase: str | None = None,
             case_id: str | None = None, use_cache: bool = True) -> dict:
    """Run one prompt through the model list and return
    {"data", "text", "model" (the one that answered), "usage", "cached", "latency_s",
     "skipped": [models skipped or failed before it]}.

    json_schema (optional) is a light check: {"required": [keys]} must be present. A reply that
    is not valid JSON raises LLMError with kind "invalid_json" so the caller can retry once.
    """
    phase = phase or (model if isinstance(model, str) and model in ENV_KEYS else None)
    parts = _media_parts(media)
    est = estimate_tokens(prompt)
    quota, pacer = _state()
    errors_seen, skipped = [], []
    chain = model_chain(model)

    # Cache first, across the whole chain: if any model in the list already answered this exact
    # prompt, reuse that answer before sending a request to anyone. A rerun then reproduces the
    # original answers (including ones a fallback model gave) and sends no requests.
    if use_cache:
        for name in chain:
            cache_file = LLM_CACHE / f"{_cache_key(name, prompt, parts)}.json"
            if cache_file.exists():
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                _log_usage({"ts": _utc_now_iso(), "model": name, "phase": phase, "case_id": case_id,
                            **cached["usage"], "est_tokens": est, "latency_s": 0.0, "ok": True,
                            "cached": True, "error": None})
                return {"data": cached["data"], "text": cached["text"], "model": name,
                        "usage": cached["usage"], "cached": True, "latency_s": 0.0, "skipped": skipped}

    if CACHE_ONLY:
        err = LLMError(f"cache miss for {', '.join(chain)} (cache-only mode, no request sent)")
        err.kind = "cache_miss"
        raise err

    for name in chain:
        key = _cache_key(name, prompt, parts)
        cache_file = LLM_CACHE / f"{key}.json"
        if use_cache and cache_file.exists():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            _log_usage({"ts": _utc_now_iso(), "model": name, "phase": phase, "case_id": case_id,
                        **cached["usage"], "est_tokens": est, "latency_s": 0.0, "ok": True,
                        "cached": True, "error": None})
            return {"data": cached["data"], "text": cached["text"], "model": name,
                    "usage": cached["usage"], "cached": True, "latency_s": 0.0, "skipped": skipped}

        reason = quota.is_exhausted(name)
        if reason:
            skipped.append({"model": name, "reason": reason})
            continue

        overload_streak = 0
        for attempt in range(1, MAX_TRIES + 1):
            paced = pacer.wait(name, est)
            t0 = time.time()
            entry = {"ts": _utc_now_iso(), "model": name, "phase": phase, "case_id": case_id,
                     "attempt": attempt, "cached": False, "est_tokens": est,
                     "paced_s": round(paced, 2)}
            try:
                quota.record_request(name)
                text, usage = _provider_call(name, prompt, parts, json_mode=True)
            except _Retryable as exc:
                _log_usage({**entry, "prompt_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                            "latency_s": round(time.time() - t0, 2), "ok": False, "error": str(exc)[:400]})
                errors_seen.append(f"{name}#{attempt}: {str(exc)[:160]}")
                if exc.daily:
                    quota.mark_exhausted(name, str(exc))
                    skipped.append({"model": name, "reason": "429 per-day quota exhausted"})
                    break  # next model
                overload_streak = overload_streak + 1 if exc.overloaded else 0
                if overload_streak >= OVERLOAD_SWITCH_AFTER:
                    skipped.append({"model": name, "reason": f"overloaded ({exc.status or 'timeout'}) "
                                                              f"{overload_streak}x in a row"})
                    break  # busy model: try the next one now instead of waiting
                if attempt == MAX_TRIES:
                    skipped.append({"model": name, "reason": f"failed {MAX_TRIES} tries: {str(exc)[:120]}"})
                    break
                delay = exc.retry_after if exc.retry_after is not None else BASE_DELAY_S * 2 ** (attempt - 1)
                time.sleep(min(delay + 0.5, MAX_DELAY_S))
                continue
            except LLMError as exc:
                _log_usage({**entry, "prompt_tokens": 0, "output_tokens": 0, "thinking_tokens": 0,
                            "latency_s": round(time.time() - t0, 2), "ok": False, "error": str(exc)[:400]})
                errors_seen.append(str(exc)[:200])
                skipped.append({"model": name, "reason": str(exc)[:160]})
                break  # not retryable for this model: next one

            latency = round(time.time() - t0, 2)
            try:
                data = parse_json(text)
                missing = [k for k in (json_schema or {}).get("required", [])
                           if not isinstance(data, dict) or k not in data]
                if missing:
                    raise ValueError(f"missing keys {missing}")
            except (ValueError, json.JSONDecodeError) as exc:
                _log_usage({**entry, **usage, "latency_s": latency, "ok": False,
                            "error": f"invalid_json: {exc}"[:300]})
                err = LLMError(f"{name}: invalid JSON: {exc}")
                err.kind = "invalid_json"
                raise err from exc
            _log_usage({**entry, **usage, "latency_s": latency, "ok": True, "error": None})
            LLM_CACHE.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"model": name, "text": text, "data": data, "usage": usage},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cache_file)  # atomic, so a parallel reader never sees half a file
            return {"data": data, "text": text, "model": name, "usage": usage, "cached": False,
                    "latency_s": latency, "skipped": skipped}

    raise LLMError("all models failed or exhausted: "
                   + " | ".join([f"{s['model']}: {s['reason']}" for s in skipped][-4:] or errors_seen[-4:]))
