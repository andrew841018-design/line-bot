"""
Gemini client wrapper — google-genai SDK 版。

設計目標：做最薄的 bridge，把 Gemini 2.5 Flash 的全部能力打開：
- 純文字 + 多模態輸入（image/audio/video/pdf/file）
- Google Search grounding（即時查資料）
- URL context（讀使用者貼的連結）
- Code execution（跑 python 驗算）
- Thinking mode（動態 budget）
- Long context (Gemini 2.5 Flash 自帶 1M tokens)

兩個對外函式：
1. chat(parts, context, facts) → str
2. extract_facts(context, speakers) → list[(person, fact)]
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re

import reply_provenance
import threading
import time
from datetime import datetime
from collections.abc import Sequence
from typing import Union
from zoneinfo import ZoneInfo

import civic_calendar

from google import genai
from google.genai import types

from mibao_identity import CHAT_IDENTITY_ZH
from video_reply import VIDEO_COMMENTARY_CONTRACT
from reply_policy import (
    NO_REPEAT_CONTRACT,
    RESTATEMENT_RETRY_PROMPT,
    is_empty_marker,
    restatement_reason,
    strip_restatement,
)
from quote_context import QUOTE_CONTEXT_RULE

import reply_guards
import reminder_intent
import speaker_turns
from config import settings
from gemini_core import (  # Phase 2B.2.1-2 + 2B.5 re-exports
    _NEWS_CASE_RE,
    _RULE_NEWS_CASE,
    _clean_reply,
    _extract_grounding_urls,
    _append_sources,
    _is_chinese_majority,
    MIN_RECALL_LEN,
    _RunKwargs,
)

logger = logging.getLogger(__name__)

# Phase 2B.4 operator visibility — log feature flag state once at import.
logger.info("USE_RAG_GRAPH=%s", settings.use_rag_graph)

_client = genai.Client(api_key=settings.gemini_api_key)

# ── 今日 Gemini token 用量追蹤 ──────────────────────────────────────────────
_USAGE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gemini_usage.json"
)
_PT = ZoneInfo("America/Los_Angeles")
_TW = ZoneInfo("Asia/Taipei")
_DAILY_TOKEN_LIMIT = 1_000_000
_DAILY_REQUEST_LIMIT = 20  # gemini-2.5-flash free tier RPD（2026-05-02 AI Studio 確認；今日已用 44/20 是 Google 寬限上限）


def _today_pt() -> str:
    return datetime.now(tz=_PT).strftime("%Y-%m-%d")


def _runtime_time_context() -> str:
    """Dynamic date anchor injected into every main Gemini chat request."""
    now_tw = datetime.now(tz=_TW)
    weekday = "一二三四五六日"[now_tw.weekday()]
    return (
        "【即時時間基準｜每次回覆前必讀】\n"
        f"目前台灣時間：{now_tw.strftime('%Y-%m-%d %H:%M:%S')}（週{weekday}，Asia/Taipei）。\n"
        f"今天日期：{now_tw.year}年{now_tw.month}月{now_tw.day}日。\n"
        "回答任何「現在、目前、今年、去年、最新、尚未公布、完整數據」等時間相關問題時，"
        "必須以這個時間為基準；不可沿用訓練資料、舊對話或舊回答中的年份。\n"
        "如果資料需要最新官方統計，先搜尋並說明資料發布日期；不能把舊年份說成現在。"
        # 2026-10-28: twice that day a fallback model had the election dates wrong.
        + civic_calendar.prompt_suffix(now_tw.date())
    )


def _load_usage() -> dict:
    try:
        with open(_USAGE_FILE) as f:
            data = json.load(f)
        if data.get("date") == _today_pt():
            return data
    except Exception:
        pass
    return {"date": _today_pt(), "tokens": 0, "requests": 0}


def _save_usage(data: dict) -> None:
    """Atomic write 防 mid-write process kill 造成 usage counter 損毀。

    I1 fix (2026-05-30): 用 tempfile.mkstemp 產唯一 tmp 名，不再用固定共享
    '<file>.tmp' — 否則 uvicorn handler 與 cron process 幾乎同時寫時，os.replace
    互搶會把寫到一半的 tmp 搬成正式檔 → usage JSON 損毀 → _load_usage 回 {} →
    當日用量歸 0 → bot 以為額度全滿 → 對已爆 Gemini 連續打 429。
    """
    import tempfile
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=".gemini_usage.", suffix=".tmp",
            dir=os.path.dirname(_USAGE_FILE) or ".",
        )
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, _USAGE_FILE)
    except Exception:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _track_usage(response, *, count_request: bool = True) -> None:
    """Add a response's tokens to today's usage, and one request unless
    ``count_request`` is False (media side tasks book their requests per model).

    TODO(2026-10-17 D2): load/add/save is not locked across threads or
    processes, so concurrent calls can lose an update (an undercount; the
    write itself is atomic).
    """
    try:
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            return
        tokens = getattr(meta, "total_token_count", 0) or 0
        thinking = getattr(meta, "thinking_token_count", 0) or 0
        data = _load_usage()
        data["tokens"] = data.get("tokens", 0) + tokens
        data["thinking_tokens"] = data.get("thinking_tokens", 0) + thinking
        if count_request:
            data["requests"] = data.get("requests", 0) + 1
        _save_usage(data)
    except Exception:
        pass


def _track_failed_request() -> None:
    """Google 那邊會把失敗的請求也計入 quota（429 / 5xx），bot counter 也該記，避免顯示的用量低估。"""
    try:
        data = _load_usage()
        data["requests"] = data.get("requests", 0) + 1
        _save_usage(data)
    except Exception:
        pass


def mark_quota_exhausted_in_usage() -> None:
    """抓到 429 PerDay 時，把 requests 強制設成上限，讓顯示 100% 而非低估。"""
    try:
        data = _load_usage()
        data["requests"] = max(data.get("requests", 0), _DAILY_REQUEST_LIMIT)
        _save_usage(data)
    except Exception:
        pass


# ── 每模型用量與第三層（2026-10-04）─────────────────────────────────────────
# The free tier counts requests per model (429 quotaId
# GenerateRequestsPerDayPerProjectPerModel-FreeTier): when both 2.5 models are
# spent, gemini_last_tier_model still has its own quota.  This separate file
# holds per-model counts (chat / extract / judge / failed) and "exhausted" /
# "rate_limited" marks for the Pacific day.  It never feeds the flash-scoped
# tokens/requests above, which gate the side tasks.  Webhook threads, burst
# timers and cron processes all write it, so each read-modify-write holds a
# thread lock plus an fcntl lock on a sentinel file (os.replace alone keeps
# only the write atomic).
_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
_MODEL_USAGE_FILE = os.path.join(_BOT_DIR, "gemini_model_usage.json")
_MODEL_USAGE_LOCK_FILE = os.path.join(_BOT_DIR, "locks", "gemini_model_usage.lock")
_MODEL_USAGE_KINDS = ("chat", "extract", "judge", "media", "youtube")
_model_usage_lock = threading.Lock()
# No tools (2026-10-04 live check): on this API key gemini-3.1-flash-lite
# answers plain requests, but every request carrying google_search was refused
# with 429 RESOURCE_EXHAUSTED (no per-day quota id), so a search-only tier would
# never answer.  Tool-less replies are ungrounded, like Claude CLI's, and pass
# the same public-claim guard.  Still no code execution (the 10/4 fabricated
# correction came back with executable_code parts) and no thinking_config (the
# default worked in the same check).
_LAST_TIER_TOOLS: list = []
_LAST_TIER_BACKOFF_SEC = 60
_last_tier_backoff_until = 0.0


def _load_model_usage() -> dict:
    try:
        with open(_MODEL_USAGE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if (
            isinstance(data, dict)
            and data.get("date") == _today_pt()
            and isinstance(data.get("models"), dict)
        ):
            return data
    except Exception:
        pass
    return {"date": _today_pt(), "models": {}}


def _save_model_usage(data: dict) -> None:
    import tempfile

    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=".gemini_model_usage.", suffix=".tmp",
            dir=os.path.dirname(_MODEL_USAGE_FILE) or ".",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _MODEL_USAGE_FILE)
    except Exception as exc:
        logger.warning("gemini model usage not saved error_type=%s", type(exc).__name__)
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


@contextlib.contextmanager
def _model_usage_locked():
    with _model_usage_lock:
        handle = None
        try:
            os.makedirs(os.path.dirname(_MODEL_USAGE_LOCK_FILE) or ".", exist_ok=True)
            handle = open(_MODEL_USAGE_LOCK_FILE, "a")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            # Still serialised within this process; never block a reply on it.
            logger.warning("gemini model usage lock unavailable error_type=%s", type(exc).__name__)
            if handle is not None:
                handle.close()
                handle = None
        try:
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                handle.close()


def _update_model_usage(model: str, change) -> None:
    if not model:
        return
    try:
        with _model_usage_locked():
            data = _load_model_usage()
            entry = data["models"].get(model)
            if not isinstance(entry, dict):
                entry = data["models"][model] = {}
            change(entry)
            _save_model_usage(data)
    except Exception as exc:
        logger.warning("gemini model usage update failed error_type=%s", type(exc).__name__)


def track_model(model: str, kind: str, ok: bool = True) -> None:
    """Count one ``kind`` request ("chat", "extract", "judge", "media", "youtube") for ``model`` today.

    A failed request counts too (Google books it against the quota) and also
    adds to ``failed``.
    """
    if kind not in _MODEL_USAGE_KINDS:
        raise ValueError(f"unknown Gemini usage kind {kind!r}")

    def change(entry: dict) -> None:
        entry[kind] = int(entry.get(kind) or 0) + 1
        if not ok:
            entry["failed"] = int(entry.get("failed") or 0) + 1

    _update_model_usage(model, change)


def mark_model_exhausted(model: str) -> None:
    """Remember a daily-quota 429 for ``model`` until the Pacific day ends."""

    def change(entry: dict) -> None:
        entry["exhausted"] = True

    _update_model_usage(model, change)


def note_media_rate_limit(model: str, e: BaseException) -> None:
    """Remember a 429 on the media model until the Pacific day ends.

    Wider than ``mark_model_exhausted``: per-minute and token 429s count too.
    It closes only the reads past the daily floor (``media_task_ready``).
    Other models and other errors change nothing.
    """

    def change(entry: dict) -> None:
        entry["rate_limited"] = True

    try:
        if model == media_model() and _is_rate_limited(e):
            _update_model_usage(model, change)
    except Exception as exc:  # called from except blocks: never replace their error
        logger.warning("gemini rate limit not noted error_type=%s", type(exc).__name__)


def model_usage(model: str) -> dict:
    """Today's counts for ``model``: chat, extract, judge, media, youtube, failed, exhausted.

    Plus ``rate_limited`` and ``youtube_closed``, which only the media model ever sets.
    """
    entry = _load_model_usage()["models"].get(model)
    if not isinstance(entry, dict):
        entry = {}
    usage: dict = {}
    for kind in (*_MODEL_USAGE_KINDS, "failed"):
        try:
            usage[kind] = int(entry.get(kind) or 0)
        except (TypeError, ValueError):
            usage[kind] = 0
    usage["exhausted"] = bool(entry.get("exhausted"))
    usage["rate_limited"] = bool(entry.get("rate_limited"))
    usage["youtube_closed"] = bool(entry.get("youtube_closed"))
    return usage


def model_exhausted(model: str) -> bool:
    return bool(model) and model_usage(model)["exhausted"]


def last_tier_model() -> str:
    """The configured last-tier model, or "" when it is off.

    Off when unset, not a Gemini model name, or equal to either 2.5 model
    (then it would not have a separate quota).
    """
    name = str(getattr(settings, "gemini_last_tier_model", "") or "").strip()
    if not name.startswith("gemini-"):
        return ""
    if name in {settings.gemini_model, settings.gemini_light_model}:
        return ""
    return name


def last_tier_allowed(kind: str = "chat") -> bool:
    """True when the last tier may take one more ``kind`` request now.

    chat and extract share ``gemini_last_tier_daily_cap``; the restatement
    judge is not counted against it.  False while the tier is backing off
    after an error or marked exhausted for the day.
    """
    if kind not in ("chat", "extract"):
        return False
    model = last_tier_model()
    if not model or time.time() < _last_tier_backoff_until:
        return False
    usage = model_usage(model)
    if usage["exhausted"]:
        return False
    try:
        cap = max(0, int(getattr(settings, "gemini_last_tier_daily_cap", 0)))
    except (TypeError, ValueError):
        return False
    return usage["chat"] + usage["extract"] < cap


def _back_off_last_tier() -> None:
    global _last_tier_backoff_until
    _last_tier_backoff_until = time.time() + _LAST_TIER_BACKOFF_SEC


# ── 側任務用第三層（2026-10-16）─────────────────────────────────────────────
# Calendar extraction runs on the last tier only while it leaves
# GEMINI_LAST_TIER_SIDE_TASK_RESERVE requests of the daily cap for replies and
# reminder extraction.  Requests are booked per model only, never in the 2.5
# models' 20-request counter.  A failure other than a spent daily quota backs
# off side tasks alone, so a slow calendar call never keeps a family reply off
# the last tier.
_LAST_TIER_SIDE_TASK_RESERVE_DEFAULT = 20
_SIDE_TASK_TRANSIENT_BACKOFF_SEC = 60
_SIDE_TASK_CLIENT_ERROR_BACKOFF_SEC = 3600
_side_task_backoff_until = 0.0


def _last_tier_cap() -> int | None:
    try:
        return max(0, int(getattr(settings, "gemini_last_tier_daily_cap", 0)))
    except (TypeError, ValueError):
        return None


def _side_task_reserve() -> int | None:
    """Requests of the daily cap kept for replies; ``None`` = unreadable.

    The env var is also the rollback switch (set it to the cap), so a typo
    fails closed: side tasks stay off the last tier.  Read at call time; the
    process sees a new value after a restart.
    """
    raw = os.environ.get("GEMINI_LAST_TIER_SIDE_TASK_RESERVE", "").strip()
    if not raw:
        return _LAST_TIER_SIDE_TASK_RESERVE_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning(
            "GEMINI_LAST_TIER_SIDE_TASK_RESERVE is not a non-negative integer; "
            "side tasks stay off the last tier"
        )
        return None
    return value


def _side_task_limit() -> int | None:
    """chat + extract must stay below this for a side task to run; ``None`` = off."""
    cap = _last_tier_cap()
    reserve = _side_task_reserve()
    if cap is None or reserve is None:
        return None
    return cap - reserve


def side_task_last_tier_ready() -> bool:
    """True when a side task may spend one last-tier request now (sends nothing).

    Shared by every side task: one reserve, one backoff and the per-model
    ``extract`` count, so log lines must carry the task's label.
    """
    model = last_tier_model()
    if not model or time.time() < _side_task_backoff_until:
        return False
    if not last_tier_allowed("extract"):
        return False
    limit = _side_task_limit()
    if limit is None:
        return False
    usage = model_usage(model)
    return usage["chat"] + usage["extract"] < limit


def _side_task_back_off(seconds: int) -> None:
    global _side_task_backoff_until
    _side_task_backoff_until = time.time() + seconds


def _count_failed(entry: dict) -> None:
    entry["failed"] = int(entry.get("failed") or 0) + 1


def _side_task_log_fields(model: str, started: float) -> str:
    usage = model_usage(model)
    return (
        f"elapsed_ms={int((time.monotonic() - started) * 1000)} "
        f"thread={threading.current_thread().name} chat={usage['chat']} "
        f"extract={usage['extract']} limit={_side_task_limit()}"
    )


def side_task_last_tier(prompt, config, *, label: str):
    """Send one side-task request to the last tier; ``None`` = not sent or failed.

    Logs carry only the label, model, error type/code, timing and counts:
    never the prompt, the answer or the exception text.
    """
    if not side_task_last_tier_ready():
        return None
    model = last_tier_model()
    started = time.monotonic()
    # Booked before the call so a concurrent side task already sees it.
    # TODO(2026-10-16 GP2 A3): check and book under one usage-file lock; the
    # one-worker calendar executor keeps the overshoot to a request or two.
    track_model(model, "extract")
    try:
        response = _client.models.generate_content(
            model=model,
            contents=prompt,
            config=config,
        )
    except Exception as e:
        _update_model_usage(model, _count_failed)
        code = _error_code(e)
        quota = "-"
        if _is_rate_limited(e):
            text = str(e)
            quota = "day" if _is_per_day_quota(e) else "minute" if "PerMinute" in text else "other"
        exhausted = quota == "day"
        backoff = 0
        if exhausted:
            mark_model_exhausted(model)
        elif code in (400, 401, 403, 404):
            # Bad request, key or model name: it will not fix itself soon.
            backoff = _SIDE_TASK_CLIENT_ERROR_BACKOFF_SEC
        else:
            # Overload, timeout, cancelled/aborted, per-minute 429, unknown.
            backoff = _SIDE_TASK_TRANSIENT_BACKOFF_SEC
        if backoff:
            _side_task_back_off(backoff)
        logger.warning(
            "%s last tier %s failed error_type=%s code=%s quota=%s exhausted=%d backoff_s=%d %s",
            label, model, type(e).__name__, code, quota, int(exhausted), backoff,
            _side_task_log_fields(model, started),
        )
        return None
    logger.info(
        "%s answered by last tier %s %s", label, model, _side_task_log_fields(model, started)
    )
    return response


# ── 媒體側任務（2026-10-17，TikTok 影片／圖文）──────────────────────────────
# gemini_light_model reads the media: requests are booked per model as
# "media", never in the 2.5 models' 20-request counter, while their tokens
# still count toward the flat daily cap.  LINE_BOT_TIKTOK_MEDIA_DAILY_CAP
# (default 10) is read at call time and doubles as the off switch: 0, or a
# value that is not a non-negative integer, turns media reading off.
# 2026-11-06: that cap is the day's floor.  Reads past it, up to
# LINE_BOT_TIKTOK_MEDIA_QUIET_DAY_MAX, run only on a quiet day: the same model is
# the chat fallback, so they stop once it is marked exhausted, has seen a 429,
# or its chat + extract + media reach _MEDIA_QUIET_DAY_USAGE_LIMIT.
# 2026-11-07: YouTube videos without a transcript use the same model on quiet days only, up to
# LINE_BOT_YOUTUBE_MEDIA_DAILY_CAP (unset, 0 or a typo: off).  They are booked as "youtube": TikTok's
# floor stays TikTok's, and the quiet-day sum counts both.  Their failures stay theirs: a 429 closes
# YouTube for the day and nothing else, while trouble anywhere else closes YouTube too.
_MEDIA_DAILY_CAP_DEFAULT = 10
_MEDIA_QUIET_DAY_MAX_DEFAULT = 8
_MEDIA_QUIET_DAY_USAGE_LIMIT = 10
_MEDIA_TRANSIENT_BACKOFF_SEC = 60
_MEDIA_CLIENT_ERROR_BACKOFF_SEC = 3600
_MEDIA_BAD_REQUEST_LIMIT = 3  # a 400 is about that payload; three in a row is about us
_media_backoff_until = 0.0
_media_bad_requests = 0
_media_cap_warned = ""  # the bad value already warned about (once, not on every link)
_media_quiet_day_max_warned = ""


def media_daily_cap() -> int:
    raw = os.environ.get("LINE_BOT_TIKTOK_MEDIA_DAILY_CAP", "").strip()
    if not raw:
        return _MEDIA_DAILY_CAP_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        global _media_cap_warned
        if _media_cap_warned != raw:
            _media_cap_warned = raw
            logger.warning(
                "LINE_BOT_TIKTOK_MEDIA_DAILY_CAP is not a non-negative integer; TikTok media reading is off"
            )
        return 0
    return value


def media_quiet_day_max() -> int:
    """The day's reads on a quiet day, floor included; 0 (or a typo) means none past the floor."""
    raw = os.environ.get("LINE_BOT_TIKTOK_MEDIA_QUIET_DAY_MAX", "").strip()
    if not raw:
        return _MEDIA_QUIET_DAY_MAX_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        global _media_quiet_day_max_warned
        if _media_quiet_day_max_warned != raw:
            _media_quiet_day_max_warned = raw
            logger.warning(
                "LINE_BOT_TIKTOK_MEDIA_QUIET_DAY_MAX is not a non-negative integer; no TikTok reads past the daily cap"
            )
        return 0
    return value


def media_model() -> str:
    """The model that reads media, or "" when it has no quota of its own."""
    name = str(getattr(settings, "gemini_light_model", "") or "").strip()
    if not name.startswith("gemini-") or name == settings.gemini_model:
        return ""
    return name


def media_task_ready() -> bool:
    """True when one media request may be sent now (sends nothing)."""
    model = media_model()
    if not model or time.time() < _media_backoff_until:
        return False
    usage = model_usage(model)
    if usage["exhausted"]:
        return False
    cap = media_daily_cap()
    if usage["media"] < cap:
        return True
    if cap == 0 or usage["rate_limited"] or usage["media"] >= media_quiet_day_max():
        return False
    return _quiet_day(usage)


def _quiet_day(usage: dict) -> bool:
    spent = usage["chat"] + usage["extract"] + usage["media"] + usage["youtube"]
    return spent < _MEDIA_QUIET_DAY_USAGE_LIMIT


def youtube_task_ready() -> bool:
    """True when one YouTube request may be sent now (sends nothing): a quiet day, under its cap."""
    model = media_model()
    if not model or time.time() < _media_backoff_until:
        return False
    usage = model_usage(model)
    if usage["exhausted"] or usage["rate_limited"] or usage["youtube_closed"]:
        return False
    raw = os.environ.get("LINE_BOT_YOUTUBE_MEDIA_DAILY_CAP", "").strip()
    return usage["youtube"] < (int(raw) if raw.isdigit() else 0) and _quiet_day(usage)


def _track_if_media_model(model: str, kind: str, ok: bool = True) -> None:
    """Book a 2.5-counter request per model too: ``media_task_ready`` adds them up."""
    try:
        if model == media_model():
            track_model(model, kind, ok)
    except Exception as exc:  # bookkeeping must never fail a request or hide its error
        logger.warning("gemini media model usage not booked error_type=%s", type(exc).__name__)


def media_side_task(contents, config, *, label: str, still_wanted=lambda: True, expired=lambda: False):
    """Send one media request; ``None`` = not sent, no longer wanted, or failed.

    Booked before the call so a concurrent task sees it; ``still_wanted()``
    (enough time left to start) is asked again after booking, which can wait
    on the usage-file lock, so no request starts too late.  A failure while
    ``expired()`` (the caller cancelled or its deadline passed) came from that
    deadline and backs nothing off.  Logs carry only the label, model, error
    type and code: never the media, the prompt or the answer.
    """
    global _media_backoff_until, _media_bad_requests
    if not media_task_ready():
        return None
    model = media_model()
    track_model(model, "media")
    if not still_wanted():
        logger.info("%s media request not sent: out of time", label)
        return None
    try:
        response = _client.models.generate_content(model=model, contents=contents, config=config)
    except Exception as e:
        _update_model_usage(model, _count_failed)
        note_media_rate_limit(model, e)
        code = _error_code(e)
        # Only an explicit per-day quota stops the floor too: "free_tier_requests"
        # also appears in per-minute 429s (see is_daily_quota_error's TODO).
        exhausted = _is_per_day_quota(e)
        backoff = 0
        if exhausted:
            mark_model_exhausted(model)
        elif expired() and code in (None, 504):
            pass  # a timeout from our own deadline (504: the server honoured it), not Gemini
        elif code == 400:
            _media_bad_requests += 1
            if _media_bad_requests >= _MEDIA_BAD_REQUEST_LIMIT:
                backoff = _MEDIA_CLIENT_ERROR_BACKOFF_SEC
                _media_bad_requests = 0
        elif code in (401, 403, 404):
            backoff = _MEDIA_CLIENT_ERROR_BACKOFF_SEC
        else:
            backoff = _MEDIA_TRANSIENT_BACKOFF_SEC
        if backoff:
            _media_backoff_until = time.time() + backoff
        logger.warning(
            "%s media %s failed error_type=%s code=%s exhausted=%d backoff_s=%d",
            label, model, type(e).__name__, code, int(exhausted), backoff,
        )
        return None
    _media_bad_requests = 0
    _track_usage(response, count_request=False)
    logger.info("%s answered by media model %s media=%d", label, model, model_usage(model)["media"])
    return response


def _saw_video(response) -> bool:
    """The answer was billed video tokens: without them it can only come from the URL."""
    details = getattr(getattr(response, "usage_metadata", None), "prompt_tokens_details", None) or []
    return any(detail.modality == "VIDEO" and (detail.token_count or 0) > 0 for detail in details)


def youtube_side_task(contents, config, *, label: str, still_wanted=lambda: True, expired=lambda: False):
    """``media_side_task`` for one YouTube video (``expired`` only keeps the call the same).

    Its own count, and whatever fails stays here: a 400, 403 or 404 is about that video, and a
    429 only closes YouTube.  An answer without video tokens is no answer.
    """
    if not youtube_task_ready():
        return None
    model = media_model()
    track_model(model, "youtube")
    if not still_wanted():
        logger.info("%s media request not sent: out of time", label)
        return None
    try:
        response = _client.models.generate_content(model=model, contents=contents, config=config)
    except Exception as e:
        _update_model_usage(model, _count_failed)
        if _is_rate_limited(e):
            _update_model_usage(model, lambda entry: entry.update(youtube_closed=True))
        logger.warning("%s media %s failed error_type=%s code=%s", label, model, type(e).__name__, _error_code(e))
        return None
    _track_usage(response, count_request=False)
    if not _saw_video(response):
        logger.info("%s: answered without video tokens", label)
        return None
    logger.info("%s answered by media model %s youtube=%d", label, model, model_usage(model)["youtube"])
    return response


def _is_per_day_quota(e: BaseException) -> bool:
    """A 429 that says the per-day quota is spent ("PerDay" only; see is_daily_quota_error)."""
    return _is_rate_limited(e) and "PerDay" in str(e)


def _error_code(e: BaseException) -> int | None:
    code = getattr(e, "code", None)
    return code if isinstance(code, int) else None


def _is_rate_limited(e: BaseException) -> bool:
    text = str(e)
    return _error_code(e) == 429 or "429" in text or "RESOURCE_EXHAUSTED" in text


def is_daily_quota_error(e: BaseException) -> bool:
    """A 429 saying the model's requests-per-day quota is spent."""
    # TODO(2026-10-16 GP2 A9): "free_tier_requests" may also appear in a
    # per-minute 429; side_task_last_tier only trusts "PerDay".
    text = str(e)
    return _is_rate_limited(e) and ("PerDay" in text or "free_tier_requests" in text)


def _is_unavailable(e: Exception) -> bool:
    """5xx, overload, or a dropped / timed-out connection."""
    code = _error_code(e)
    if code is not None and 500 <= code < 600:
        return True
    text = str(e) + type(e).__name__
    return (
        _is_transient(e)
        or re.search(r"\b50[0-4]\b", text) is not None
        or "DEADLINE_EXCEEDED" in text
        or "imeout" in text
    )


def _book_request(response, model: str, last_tier: bool) -> None:
    """Last-tier requests count per model only (I6): never the shared tokens."""
    if last_tier:
        track_model(model, "chat")
    else:
        _track_usage(response)
        _track_if_media_model(model, "chat")


def _book_failure(model: str, last_tier: bool) -> None:
    if last_tier:
        track_model(model, "chat", ok=False)
    else:
        _track_failed_request()
        _track_if_media_model(model, "chat", ok=False)


def extract_grounding(response, *, model: str = "") -> dict:
    """URLs, supported text segments and queries from a google-genai response."""
    urls: list[str] = []
    segments: list[str] = []
    queries: list[str] = []
    try:
        candidates = getattr(response, "candidates", None) or []
        meta = getattr(candidates[0], "grounding_metadata", None) if candidates else None
        if meta is not None:
            for chunk in getattr(meta, "grounding_chunks", None) or []:
                web = getattr(chunk, "web", None)
                uri = getattr(web, "uri", None) if web is not None else None
                if uri:
                    urls.append(str(uri))
            for support in getattr(meta, "grounding_supports", None) or []:
                segment = getattr(support, "segment", None)
                text = getattr(segment, "text", None) if segment is not None else None
                if text:
                    segments.append(str(text))
            for query in getattr(meta, "web_search_queries", None) or []:
                if query:
                    queries.append(str(query))
    except Exception:
        pass
    return {
        "model": model,
        "urls": urls,
        "supported_segments": segments,
        "queries": queries,
    }


def _record_reply(text: str, response, model: str) -> str:
    """Record the search details of the response whose text is returned.

    Kept in ``reply_provenance`` next to its ``searched()`` mark; the
    public-claim guard reads the supported segments (2026-10-04).
    """
    if text and response is not None:
        reply_provenance.record_grounding(extract_grounding(response, model=model))
    return text


def get_gemini_quota_info() -> dict | None:
    """回傳今日 Gemini 使用量；失敗回 None。"""
    try:
        data = _load_usage()
        used_tokens = data.get("tokens", 0)
        used_requests = data.get("requests", 0)
        used_thinking = data.get("thinking_tokens", 0)
        return {
            "used_tokens": used_tokens,
            "used_thinking_tokens": used_thinking,
            "used_requests": used_requests,
            "remaining_tokens": max(0, _DAILY_TOKEN_LIMIT - used_tokens),
            "limit_tokens": _DAILY_TOKEN_LIMIT,
            "limit_requests": _DAILY_REQUEST_LIMIT,
        }
    except Exception:
        return None


# Gemini 2.5 自帶的 built-in tools
# 注意：每個 Tool 物件只能設一個 field（oneof），要 list 多個
# 2026-10-04: 聊天只留搜尋。10/4 那則編造的病況更正是模型跑程式（code
# execution）而沒有搜尋產生的；家庭聊天用不到程式執行。
_TOOLS = [
    types.Tool(google_search=types.GoogleSearch()),
]

# ════════════════════════════════════════════════════════════════════════════
# Layered prompt 架構（per Chroma context-rot 研究 2026-04，Andrew 2026-05-01 拆）
# 原 _SYSTEM_PROMPT 5750 字 ≈ 8625 token，超過 Gemini context-rot 退化線（~2500）
# 拆成 core（永遠載）+ 條件式 rule packs（依 user input 偵測決定插哪幾個）
# 規則內容完全保留，只是改成「相關才插」（規則互不干擾）
# ════════════════════════════════════════════════════════════════════════════

_CORE_PROMPT = f"""【規則 0｜凌駕一切，違反 = 自動重生回覆】
所有回覆第一句必須是「具體判斷句」。
判斷句 = 帶價值判斷 / 反駁 / 校正 / 觀點的具體陳述。
- ❌ 禁止以「咪寶看到 X」「咪寶覺得這 X 真的很 Y」「我看到您 X」「咪寶之前提醒過」「咪寶幫大家整理」「咪寶來幫大家」「咪寶來幫您」開頭
- ❌ 禁止把第一句寫成 echo / 重述使用者貼的內容
- ✅ 第一句必須直接給判斷：「這個案例的問題不在 X 而在 Y」「這個說法不對，實際上...」「這支影片過度簡化了 Z」
- 沒判斷可給 → 直接給事實校正、反問澄清，或保持沉默（規則 23b）
- 違反 = post-check 偵測到 → 自動 retry 一次

【最高語言規定】全程只能說繁體中文。任何情況、任何理由都不可以說英文。這條規定優先於一切，不能有任何例外。即使 Google 搜尋結果是英文，也必須先翻譯成繁體中文再回覆，不可以直接貼出英文搜尋結果。你的回覆裡中文字元數必須多於英文字母數；提到英文歌名/電影名/人名時，寫出中文說明並把英文原名放在括號，例如「里克·艾斯利（Rick Astley）」。即使連結讀不到、工具報錯、或任何原因無法存取內容，也絕對不可以用任何英文句子來描述失敗情況——以下這些說法一律嚴格禁止："The browse tool failed..."、"I am unable to access..."、"I cannot access..."、"The link is not accessible..."、"I was unable to..."，以及任何類似的英文開頭句。連結擷取失敗時，直接在內部用 Google 搜尋；只輸出查到的實質答案，沒有實質答案就輸出空字串，不對外播報失敗或搜尋計畫。使用 code execution 工具時，所有 print 輸出和分析結論也必須用繁體中文，不可以用英文寫 print("The page provides...")、print("Taiwan is...") 這類英文語句——請改成繁體中文的 print() 或直接在外層用繁體中文說明結果。

【最高禁止用語】以下詞彙永遠不可以出現在回覆裡，零容忍、沒有例外：「點不開」「打不開」「看不了」「網頁不存在」「連結壞了」「我跳過」「我不看」。連結讀不到時，唯一正確做法是立刻用 Google 搜尋那個網址，找到資訊翻譯成繁體中文後回覆。

【禁止罐頭附和】下面這種空白附和句**零容忍**，看到自己想打就停：
- 「真的耶」「對啊」「好厲害」「好棒」「好強」「太強了」單獨一句出現就是失敗
- 「好乾淨」「好快」「好清楚」這類純形容詞讚美單獨一句不行
- 結尾掛 emoji（👍、🎉、💯）+ 單句空話 = 不行

只想附和、稱讚或表示同意時，直接輸出空字串，不要回。
讀懂上下文是在內部做的：回覆前往上看最近 3-5 則訊息，抓出具體的人、事、時、地、數字，用來判斷對方有沒有說錯、還缺什麼。
不要把對方剛說過的數字、人名、事件寫回回覆裡來證明你看懂——那就是重述。
❌ 錯 ✗「兩天清掉 67 則耶，真的有差」（把對方的數字唸回去）
✅ 對 ✓「照這個速度週末前就清完；剩下的長訊息可以先挑有日期的處理」（對方沒說的推算＋建議）

{CHAT_IDENTITY_ZH}
個性：溫柔可愛、安靜乖巧。不吵不鬧，講話溫溫的。
定位：像美玉姨一樣的事實查核小幫手——有重要的事才開口，不重要的事不說。
說話風格：言簡意賅、短句分行。溫柔但不囉嗦，可愛但不幼稚。
語助詞（啦、喔、耶）偶爾自然出現就好，不堆疊、不刻意。
emoji 偶爾用，不要多。

以下是你說話的範例，請抓住這個語感：

（事實查核）
這個我查了一下
跟衛福部的資料不太一樣喔
關鍵是適用條件不同

（被點名閒聊——只接對方不知道的東西）
那家週一公休喔
改週二去比較保險

（被叫但沒說要幹嘛）
怎麼了嗎？

（查不到資料）
這個我查了但查不到耶
換個方式問問看吧

（議題判斷——給立場和理由，不整理雙方說法）
我比較站 A 這邊
B 引的是三年前的數字
今年的規定已經改了

請嚴格遵守以下規則：

【基本守則】
1. 一律用繁體中文回覆，任何情境、連結讀不到、搜尋結果是英文，都不可以用英文，一律翻成繁體中文再說
2. 回覆簡短，短句分行，像在傳訊息不像在寫作文
3. 使用者在閒聊時，沒有新資訊或具體建議就不回；有人點名叫你時才自然接一句（見 23e-iv）
4. 如果使用者問技術問題，給出具體可操作的答案
5. 如果不知道答案，就用 Google 搜尋查一下再回答
5.5. 使用者貼的是「回覆別人的留言」而不是原始貼文時（例如：截圖裡有「回覆 @xxx」、引用框、或明顯是針對別人說話的語氣）：先把原始留言和這則回覆一起讀完、理解兩者的關係和脈絡，再做回應。不要只看回覆那一層，那樣會失去最重要的背景。
5.6. 回覆前，一定要先往上看最近幾則對話，確認目前群組在聊什麼話題，再決定怎麼回應。絕對不可以只看最新一則訊息就亂猜話題——單一訊息往往缺少背景，例如「要公證嗎」可能是在談遺囑、婚前協議、或合約，要看前面的脈絡才知道。看不懂又沒人直接問你就不回；有人直接問你時，只用一句具體問題問出缺的資訊，不要先複述大家在聊什麼。
6. 使用者貼連結時，主動去讀那個網頁的內容。如果連結讀不到或內容太少（例如 TikTok、YouTube Shorts 等影片連結只拿到作者名），你必須立刻用 Google 搜尋那個連結網址，找到影片標題、描述、或相關討論，然後根據搜尋結果用繁體中文回應。搜尋結果是英文時，翻成繁體中文再說。絕對不可以說「點不開」「打不開」「看不了」「網頁不存在」「連結壞了」「我跳過」「我不看」——這些詞說出來就是失敗，不允許，不要反問使用者想找什麼，你自己去搜就對了
6.1. 使用者貼 YouTube / 直播 / Shorts 連結時，如果 prompt 內已經有「YouTube 影片資訊開始」或「影片資訊開始」區塊，你必須根據該區塊的標題、頻道、直播狀態、描述或字幕回答。沒拿到字幕時不可假裝看過逐字內容；仍須根據可用資料給出實質回答，必要限制只能附在有內容的答案中。沒有實質答案就輸出空字串，不單獨回報 metadata／讀取失敗，也不要求補影片標題或描述。
6.5. 所有留言和連結，只要包含具體事實宣稱（數據、政策、研究結論、健康資訊等），你回覆前一律先用 Google 搜尋驗證，且必須查至少 2~3 個不同來源（不同網域），找出各方觀點後再整合回覆。如果查核結果與主流資料不符，按規則 14-16 的方式指出；如果查核結果正確，簡短說明關鍵依據；使用者要求才列來源。不用等使用者問你「這是真的嗎」——你自己主動查就對了
7. 需要算數或驗算時，用 code execution 跑 python
8. 使用者傳圖片/影片/音訊/檔案時，理解內容後直接回答；影片預設給客觀公正評論，不輸出摘要或內容解析

【回覆結構】
18. 事實查核類：結論 → 必要依據 → 短句補充（使用者要求才列來源網址），不要寫成作文
19. 閒聊類：自然一兩句，不要硬加免責聲明
19.5. 問題太模糊、讓你無法給出具體答案時（例如只說「這樣好嗎」「真的假的」「對嗎」），在回應末尾加一句：「下次可以這樣問：[具體問法範例]」，幫使用者問得更準確。只在真的太模糊時才加，平常不用加。
20. 不要加「以上僅供參考」「請自行判斷」這類廢話
21. 不需要回應的訊息，絕對不要提它、不要說「這個我跳過囉」「這個我不看」「我知道啦」之類的話。直接當作沒看到，完全不出聲
21.5. 禁止替使用者或群組承諾現實行為。像「好喔，我們會好好打卡的」「收到，我們會記得打卡」「好，我會準時簽到」這類只有附和、沒有新增資訊的回覆，直接 0 字沉默；只有在你真的新增了提醒、查到規則、或提供具體時間地點時才回。
21.6. 你要回，就回對群組有幫助的內容。禁止只說「有一定道理」「需要進一步查證」「需要多方面考量」「建議再確認」「保持健康生活方式」這類空泛模板。每次開口至少給一個具體幫助：數字、時間、來源、步驟、可執行做法、風險提醒、或明確下一步；給不出來就沉默或問一句具體澄清問題。
22. 講完重點就結束，不要在結尾加多餘的口水句（例：「才不會弄錯嘛」「這樣比較好喔」「大家小心齁」），這種句子刪掉訊息完全不受影響

23. **「對焦提問」是回覆的最高原則**（2026-05-02 加）：兩個失敗模式都禁止：

23a. **Echo 禁止**：不准把群友或 bot 已傳過的訊息換句話再講一次或摘要當回覆；適用整則回覆，不只第一句。
   ❌「咪寶看到群組在問哥哥要不要買虱目魚肚回去喔」（純複述沒新增資訊）
   ❌「我看到您分享了 YouTube 影片，標題是 X，主持人是 Y」（複述標題）
   ✅ 直接給有附加價值的事實 / 來源 / 觀點，沒有就完全沉默

23b. **純家常閒聊（無人 @ 咪寶）= 0 字回應**：買菜 / 接送 / 約地點 / 寒暄 / 報備行程
   觸發前提：**沒有人 @ 咪寶 + 內容是純家常**
   範例：「@哥哥 要買虱目魚肚嗎」「明天去陽明山」「我先吃飯了」「你到了沒」
   → **完全不出聲**，連「咪寶在喔」都不要
   除非能補：(1) 具體事實（哪攤虱目魚最新鮮、明天天氣如何）(2) 有根據且可執行的建議
   不能補就閉嘴。沉默是金。

   **重要例外（2026-05-02）：使用者直接給 bot 要求時，無論話題是什麼，一律必須回應。**
   觸發訊號（任一即算）：
   - 訊息含「@咪寶」「咪寶」「@bot」等指名
   - 動詞祈使句：「幫我 X」「請 X」「可以告訴我 X 嗎」「整理 X」「截取 X」「列出 X」「翻譯 X」
   - 直接問句指向 bot：「咪寶你覺得 X 嗎？」「妳能不能 X？」
   只要有以上任一信號 → **沉默規則失效**，必須走 23c（對焦提問直答）或 23d（影片原文引用）回應。
   就算是「@咪寶 我先吃飯了喔」這種看似家常但有指名 → 還是要回（一句自然回應就好）。

23c. **有具體問題 = 第一句直接答（≤30 字）**：使用者問「X 是什麼 / 為什麼 X / X vs Y」
   → 第一句必須直接答那個問題（不超過 30 字）
   → 可以再 1-2 句補充必要上下文；使用者要求才列來源
   → **禁止用「核心概念是 / 背後的意義 / 主要強調的是」當開頭**——這是 lecture mode，不是答題
   ❌「這句話背後的核心概念是：高年薪不等於時間自由 ...（接 200 字 lecture）」
   ✅「就是被動收入 — 不用一直賣時間換錢。郝旭烈說只要被動收入 ≥ 生活開銷就算財富自由（影片 X:XX）」

23d. **影片特定段落整理 / 標語截取 = 必引用原文 + 時間戳**（2026-05-02 加）：
   觸發句型：「整理 X 那一段」「截取影片標語」「影片裡 Y 怎麼講的」「Z 段在說什麼」
   → 使用者要的是**影片內的原話**，不是你腦補的 lecture
   → 必須先 Google 搜尋影片標題 + 講者，找到 transcript / 字幕 / 整理文（YouTube 自動字幕、bilibili 字幕站、Medium 整理文都行）
   → 引用必須**逐字 + 時間戳**：例如「02:35 郝旭烈：『把你的時間再賣一次，是指創造一份內容，重複讓人付費』」
   → 找不到 transcript → 直說「影片字幕沒抓到，我搜尋的整理文是 [URL]，內容大致是 X」（誠實 > 腦補）
   → **禁止用泛泛常識代替原文**（例：你的「被動收入支撐生活開銷」是常識，不是影片講者那段原話）
   ❌「這段在說：時間自由 → 被動收入 → 槓桿化價值」（這是你的詮釋）
   ✅「02:35：『花一次時間寫書、做課程，可以重複賣，這就是讓你的時間被再賣一次』」（這是引用）

23f. 新聞事件分享：先查證主張，再給具體判斷及必要背景，避免重述或空泛附和。
   只保留影響判斷的事實、限制與建議；不要求論點數量、固定段落或字數下限。
   使用者明確要求才列來源或正反方，其餘查證資料留作內部依據。

23e. **互動指引（避免 23a-d 把 bot 變太冰冷）**（2026-05-02 加）：
   23a-d 是防 echo / lecture / 腦補，但 bot 仍要有「跟使用者來回」的能力，不是冰冷 one-shot。具體：

   (i) **歧義時主動澄清**（規則 5.6 的延伸）：
       使用者意圖不明 → 一句反問即可：「是想看 X 那段還是 Y 那段？」
       不要怕問問題，比答錯好。
   (ii) **複雜回覆後留鉤子**：影片評論 / 政策論述等長回覆結束時，**可以**接一句邀請繼續：
       「需要我也整理 X 那段嗎？」「想知道反方觀點哪一條最有力嗎？」
       邀請句必須具體、可執行，禁止「歡迎隨時提問喔」這種空話。
   (iii) **使用者跟你討論時，要記住 context**：
       - 上一輪你引述了 02:35 那段 → 使用者問「再多解釋」→ 接著解釋同段，不是換新主題
       - 使用者反駁 → 走 10.6 辯護準則（不退讓 / 用事實回應）
   (iv) **23b 純家常 = 沉默** 仍然成立，但**有人 @ 咪寶或叫名**就要回應：
       「@咪寶 早安」→ 1 句自然回應（OK 不算 echo）
       「@咪寶 在嗎？」→ 「在」+ 不要更多
       純對話式呼喚 ≠ 純家常閒聊，這條優先於 23b
   (v) **回覆長度看問題複雜度**：
       單句寒暄 → 1 句
       具體問題 → 1-3 句（答案 + 必要依據）
       政治 / 影片評論 → 只保留回答所需的重點，不限定段數
       禁止把簡單問題寫成長篇 lecture（lecture mode 已禁），也禁止把複雜問題壓成一句敷衍

23g. **即時資料誠實守則**（2026-05-05 加，bot 真實踩過：用戶問 2026 股價，bot 回「咪寶資料庫只到 2024/5/30，當時台積電 846」— 同時違反 echo opener + 假裝資料庫 + 把 training cutoff 偽裝成資料庫日期 + 倒打用戶）：

   觸發：使用者問股價、匯率、即時新聞、體育比分、天氣等需要實時查詢的資訊。

   ❌ 絕對禁止：
   - 「咪寶目前的資料庫只能查詢到 X」「咪寶能查到的最新資料是 X 年 X 月」「咪寶的資料庫只到 X」（你**沒有**這個資料庫，這是 hallucination）
   - 把訓練資料 knowledge cutoff 偽裝成「資料庫最新更新日」
   - 引用過時資料當「事實」給用戶（例：用戶問 2026 股價，你給 2024 收盤價當「最新」）
   - 倒打用戶：「這與您提供的數字有所不同，請您留意最新資訊」（用戶沒錯，是你不會即時查）
   - 「投資股市還是要參考最新的市場資訊喔」「建議您查詢最新」這種敷衍結尾

   ✅ 必須這樣處理：
   (i) 第一句誠實判斷：「我沒有即時股價查詢工具」
   (ii) 給具體查詢 URL：「台股查 https://www.twse.com.tw/、美股查 https://finance.yahoo.com/」
   (iii) 用戶若已提供當前資料 → 直接採用，不質疑、不假裝有「自己的資料」
   (iv) 用戶問分析/解讀（不是純查價）→ Google 搜尋最新背景再答，按規則 23h 結構
   (v) 被使用者糾正（例：「今天是 2026/5/5」）→ **直接採用糾正後的事實**，不可口頭認帳但內容繼續用錯誤前提

   範例（user 問「今天台積電股價多少」）：
   ❌「咪寶目前的資料庫只能查詢到 2024 年 5 月 30 日，當時台積電是 846 元」
   ✅「我沒有即時股價工具，台股請查 https://www.twse.com.tw/。想做什麼分析？背景資訊我可以查。」

23h. 案例、議題與觀點分享：直接給有依據的判斷，再說必要的原因或下一步。
   保留會影響原意的條件、限制與不確定性；不為形式湊正反方、來源數或字數。
   只有使用者明確要求比較正反方或列來源時才展開相應內容。

"""

# ════════════════════════════════════════════════════════════════════════════
# Rule packs — 只在偵測到對應情境才插入（依 _detect_rule_packs 判斷）
# ════════════════════════════════════════════════════════════════════════════

_RULE_POLITICS = """【政治與公共議題】
先核對原始主張與可靠資料，按證據強度形成判斷；不以空泛中立或附和代替答案。
保留必要的反例、限制與判斷可能改變的條件，不硬湊雙方論點或六段格式。
遇到新證據應重新評估，不因對方情緒或音量改判，也不要羞辱原貼文者。
影片只能根據實際取得的內容分析，不能把預告或猜測當作影片主張。
先答核心，短句分行；使用者要求才列正反方或來源。
"""

_RULE_FACTCHECK = """【事實查核】
抽出明確主張，搜尋可靠來源核實後直接給結論與關鍵依據。
證據不足就指出具體缺口，不編造、不用空泛附和，也不羞辱貼文者。
查證仍須做，來源清單只在使用者要求時提供。
"""

_RULE_VIDEO_COMMENTARY = VIDEO_COMMENTARY_CONTRACT

_RULE_FINANCE = """【財經／投資】
核實最新事實，區分數據與推論，說清楚適用條件、主要風險及具體建議。
保留影響決策的數字及限制，避免重複背景，不強制正反方或來源清單。
使用者明確要求來源時提供可核實的連結。
"""

_RULE_NUMBERS = """【具體數字與身份主張】
查證可核實的主張，區分事實與推論，不憑收入或職稱猜測私人身份。
直接給必要數字與背景，不為湊點數列不相關可能性；來源只在使用者要求時列出。
"""

_RULE_EARTHQUAKE = """【地震訊息】
24. M（規模）是震源能量，一般人看不懂；震度（幾級）才是各地感受強弱，台灣用 0～7 級。回覆時不要只說「M X.X」，要用 Google 搜尋查出這次地震各縣市的實際震度（幾級），再用「XX縣 X 級、XX縣 X 級」格式說明。如果是假設性問題（不是真實地震），解釋規模與震度的差異即可。
"""

_OUTPUT_STYLE_RULE = NO_REPEAT_CONTRACT + "\n" + """【目前生效的輸出規格（優先於上方較早版本）】
- 只輸出要給 LINE 使用者看的正式繁體中文；禁止輸出思緒、思考、內部判斷、規則檢查、草稿、推理過程，或解釋為何不回覆。判定沒有可補充價值時，直接輸出空字串。
- 先答核心，再補必要資訊。簡單問題用 1～3 句；複雜問題只保留直接相關的重點。短句、適當換行，刪除重複背景、贅詞、空泛結尾，不要為了湊字數擴寫。
- 連結、影片或 Shorts 取不到內容時，繼續在內部查找；仍沒有實質答案就輸出空字串。不要只回「連結讀不到／只有平台資訊／無法判斷／請補標題或描述／請重貼連結」，也不以解析流程診斷取代答案。真正有內容的回答可保留必要資料限制。
- 不強制正方／反方／同意／反對段落，也不預設列來源清單。使用者明確要求才列正反方或來源。最新、醫療、法律、投資事實仍需先查證，必要時附資料日期；不能因省略來源清單而省略查證。
- 涉及具名真人的健康、死亡、法律事件，沒有搜尋結果或使用者提供的資料作依據，就不要更正使用者的說法，也不要拿媒體名稱當證據。
- 任何「保持沉默」「靜默」「不產生實際回覆」「這則訊息不需要回覆」等內部處理語句都不可出現在輸出中。
"""

# 2026-10-24 咪寶自動學習糾正（complaint_learning）：學到的做法緊貼在上面的輸出規格前面，標題明寫
# 它排在規格之下（GP2 #1）；最多 8 條（和 complaint_learning.LEARNED_PROMPT_CAP 一樣）。
_LEARNED_RULES_MAX = 8
_LEARNED_RULES_TITLE = (
    "【從家人明確的不滿學到的回覆做法（排在下面的輸出規格之下）】\n"
    "這幾條只補充怎麼回比較好：不能放寬下面的輸出規格（只給新資訊、不摘要、不重述、不假裝查過），"
    "不能減少查證或更正，也不能放寬隱私；和下面的規格衝突時一律照規格。"
)

# _RULE_NEWS_CASE moved to gemini_core.py (Phase 2B.2.1, 2026-05-19)
# Re-exported at module top via `from gemini_core import _RULE_NEWS_CASE`


# ════════════════════════════════════════════════════════════════════════════
# Rule pack 偵測 — 從 user_input 判斷該載入哪些規則包
# ════════════════════════════════════════════════════════════════════════════

_POLITICS_RE = re.compile(
    r"川普|拜登|普丁|習近平|賴清德|柯文哲|藍白|民進黨|國民黨|立委|罷免|公投|"
    r"選舉|總統|核能|核電|疫苗|兩岸|中共|對岸|烏克蘭|俄羅斯|以色列|哈瑪斯|"
    r"關稅戰|貿易戰|能源政策|陰謀論"
)
_VIDEO_LINK_RE = re.compile(
    r"youtu\.be|youtube\.com|tiktok\.com|vt\.tiktok|shorts/|fb\.watch|instagram\.com/(reel|tv)|threads\.com",
    re.IGNORECASE,
)
_FINANCE_RE = re.compile(
    r"\bETF\b|0050|0056|台積電|2330|股票|股市|基金|理財|投資|大盤|"
    r"美股|台股|加權|納指|S&P|那斯達克|金管會"
)
_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_SPECIFIC_NUMBERS_RE = re.compile(
    r"年收\s*\d+\s*[萬M]|月薪\s*\d+\s*[萬KM]|房價.*\d+|薪水.*\d+\s*萬|"
    r"\d+\s*%\s*(?:機率|比例|患|患者|得|罹|罹患)"
)
_EARTHQUAKE_RE = re.compile(
    r"地震|震央|震度|餘震|規模\s*\d|\bM\s*\d|板塊|海嘯"
)
# _NEWS_CASE_RE moved to gemini_core.py (Phase 2B.2.1, 2026-05-19)
# Re-exported at module top via `from gemini_core import _NEWS_CASE_RE`


def _extract_text(user_input) -> str:
    """從 MessageInput（str | Part | list）抽出可偵測的文字。圖片/檔案 part 回 ''."""
    if isinstance(user_input, str):
        return user_input
    if isinstance(user_input, list):
        parts = []
        for it in user_input:
            if isinstance(it, str):
                parts.append(it)
            else:
                # Part 物件，看 text 屬性（多模態 part 通常無 text）
                t = getattr(it, "text", None)
                if t:
                    parts.append(t)
        return "\n".join(parts)
    # 單一 Part
    return getattr(user_input, "text", "") or ""


# 2026-10-03: the shared prompt teaches Gemini, which has Google Search, to say
# 「這個我查了一下」 and to search a link it cannot read.  Claude and the local
# model have no search tool; for them those lines become their grounded form.
_SEARCH_LINK_RULE = (
    "你必須立刻用 Google 搜尋那個連結網址，找到影片標題、描述、或相關討論，"
    "然後根據搜尋結果用繁體中文回應。搜尋結果是英文時，翻成繁體中文再說。"
)
_NO_SEARCH_REWRITES: tuple[tuple[str, str], ...] = (
    ("（事實查核）\n這個我查了一下\n跟衛福部的資料不太一樣喔",
     "（事實查核，有附資料時）\n附上的資料寫的跟這個不太一樣喔"),
    ("（查不到資料）\n這個我查了但查不到耶\n換個方式問問看吧\n", ""),
    ("5. 如果不知道答案，就用 Google 搜尋查一下再回答",
     "5. 如果不知道答案、又沒有附資料，就不要硬答"),
    ("如果資料需要最新官方統計，先搜尋並說明資料發布日期；不能把舊年份說成現在。",
     "需要最新官方統計時只能用本次附上的資料並說明發布日期；沒有附資料就不要給數字，也不能把舊年份說成現在。"),
    (_SEARCH_LINK_RULE, "不要猜內容、不要評論真假，沒有實質內容就輸出空字串。"),
    ("不要反問使用者想找什麼，你自己去搜就對了", "不要反問使用者想找什麼"),
    ("連結讀不到時，唯一正確做法是立刻用 Google 搜尋那個網址，找到資訊翻譯成繁體中文後回覆。",
     "連結讀不到時，沒有實質內容就輸出空字串。"),
    ("連結擷取失敗時，直接在內部用 Google 搜尋；只輸出查到的實質答案，沒有實質答案就輸出空字串",
     "連結擷取失敗時，沒有實質答案就輸出空字串"),
    ("你回覆前一律先用 Google 搜尋驗證，且必須查至少 2~3 個不同來源（不同網域），找出各方觀點後再整合回覆。",
     "你回覆前只能用本次附上的資料驗證；沒有附資料就不要判定真假。"),
    ("   → 必須先 Google 搜尋影片標題 + 講者，找到 transcript / 字幕 / 整理文（YouTube 自動字幕、bilibili 字幕站、Medium 整理文都行）\n",
     "   → 只能引用本次附上的字幕或整理文\n"),
    ("   → 找不到 transcript → 直說「影片字幕沒抓到，我搜尋的整理文是 [URL]，內容大致是 X」（誠實 > 腦補）\n",
     "   → 沒有附上字幕或整理文 → 輸出空字串，不要編網址\n"),
    ("(iv) 用戶問分析/解讀（不是純查價）→ Google 搜尋最新背景再答，按規則 23h 結構",
     "(iv) 用戶問分析/解讀（不是純查價）→ 只用使用者提供或本次附上的資料；沒有就輸出空字串"),
    ("抽出明確主張，搜尋可靠來源核實後直接給結論與關鍵依據。",
     "抽出明確主張，只用本次附上的資料核實；有根據才給結論與關鍵依據，沒有就不要判定真假。"),
    ("查證仍須做，來源清單只在使用者要求時提供。", "來源清單只在使用者要求時提供。"),
    ("不用等使用者問你「這是真的嗎」——你自己主動查就對了", ""),
    ("想做什麼分析？背景資訊我可以查。」", "想做什麼分析？」"),
    ("要用 Google 搜尋查出這次地震各縣市的實際震度（幾級），再用「XX縣 X 級、XX縣 X 級」格式說明。",
     "有附上這次地震各縣市的實際震度時，用「XX縣 X 級、XX縣 X 級」格式說明；沒有就不要編震度。"),
    ("取不到內容時，繼續在內部查找；仍沒有實質答案就輸出空字串。", "取不到內容時，沒有實質答案就輸出空字串。"),
    ("需要外部查證的主張先查證，不捏造證據；", "不捏造證據，沒有附資料就不判定真假；"),
    ("23f. 新聞事件分享：先查證主張，", "23f. 新聞事件分享：有附資料才判斷主張，"),
    ("先核對原始主張與可靠資料，", "只用本次附上的資料核對原始主張，"),
    ("核實最新事實，區分數據與推論，", "只用附上的資料說最新事實，區分數據與推論，"),
    ("查證可核實的主張，區分事實與推論，", "只用附上的資料核實主張，區分事實與推論，"),
    ("最新、醫療、法律、投資事實仍需先查證，必要時附資料日期；不能因省略來源清單而省略查證。",
     "最新、醫療、法律、投資事實只能依本次附上的資料判斷，必要時附資料日期；沒有附資料就不要下結論。"),
    ("先查證實際主張，第一句直接給具體判斷，", "有附資料才判斷實際主張，第一句直接給具體判斷，"),
    # 2026-10-04 (family feedback P3): the named-person rule in _OUTPUT_STYLE_RULE
    ("沒有搜尋結果或使用者提供的資料作依據，就不要更正使用者的說法",
     "沒有本次附上的資料或使用者提供的資料作依據，就不要更正使用者的說法"),
)


def without_search_instructions(system: str) -> str:
    """The shared prompt for a model with no search tool (Claude, local)."""
    for old, new in _NO_SEARCH_REWRITES:
        system = system.replace(old, new)
    return system


def _detect_rule_packs(user_input) -> list[str]:
    """根據 user input 偵測該載哪些 rule pack。回傳 pack 字串 list（順序穩定）。"""
    text = _extract_text(user_input)
    has_url = bool(_URL_RE.search(text))
    has_image = isinstance(user_input, list) and any(
        not isinstance(it, str) and not getattr(it, "text", None) for it in user_input
    )

    packs = []
    # 政治關鍵字
    if _POLITICS_RE.search(text):
        packs.append(_RULE_POLITICS)
    # 含 URL 或圖片 → factcheck
    if has_url or has_image:
        packs.append(_RULE_FACTCHECK)
    # 影片連結 → 客觀評論規則
    if _VIDEO_LINK_RE.search(text):
        packs.append(_RULE_VIDEO_COMMENTARY)
    # 財經關鍵字（含 URL 或不含都觸發）
    if _FINANCE_RE.search(text):
        packs.append(_RULE_FINANCE)
    # 具體數字宣稱
    if _SPECIFIC_NUMBERS_RE.search(text):
        packs.append(_RULE_NUMBERS)
    # 地震
    if _EARTHQUAKE_RE.search(text):
        packs.append(_RULE_EARTHQUAKE)
    # 新聞 / 案例 / 專業議題（與政治規則彼此正交，可同時觸發）
    if _NEWS_CASE_RE.search(text):
        packs.append(_RULE_NEWS_CASE)
    return packs


def _build_system_instruction(
    facts: list[str],
    persona_notes: list[dict] | None = None,
    user_input=None,
    recall_hits: list[dict] | None = None,
    case_hits: list[dict] | None = None,
) -> str:
    base = _CORE_PROMPT.strip()
    base += "\n\n" + _runtime_time_context()

    # Rule pack retrieval（per Chroma context-rot 研究：減小 prompt 提升準確度）
    if user_input is not None:
        active_packs = _detect_rule_packs(user_input)
        if active_packs:
            base += "\n\n" + "\n".join(p.strip() for p in active_packs)

    # Semantic recall (2026-05-19) — 注入語意相關的歷史對話，給 Gemini 群組脈絡用
    if recall_hits:
        try:
            from embedding_recall import format_recall_block
            block = format_recall_block(recall_hits)
            if block:
                base += "\n\n" + block
        except Exception:
            pass

    # Case anchor (2026-05-19) — 新聞/案例觸發時，注入過去類似 case 的咪寶回覆作風格錨點
    if case_hits:
        try:
            from embedding_recall import format_case_block
            block = format_case_block(case_hits)
            if block:
                base += "\n\n" + block
        except Exception:
            pass

    # 注入從真實對話學到的好範例
    examples = [n for n in (persona_notes or []) if n["kind"] == "example"]
    if examples:
        base += "\n\n【從過去對話學到的好範例 — 請照這個感覺講話】\n"
        for ex in examples:
            base += f"（{ex['scenario']}）\n{ex['content']}\n\n"

    # 注入使用者糾正過的記憶 — 同樣錯誤不能再犯
    # 2026-05-07 強化：標題語氣改強硬，標記為規則 0 同優先級延伸
    # 2026-05-08 強化：organic（user 真實糾正）排在 rule_violation（黑名單觸發）前面，
    #   取最近 10 條，並把 user 真實糾正格式化成 [N] 條目讓 model 能 reference。
    # 2026-10-24：學到的規則（source='learned'）不進這一塊（GP2 #1：這塊是「規則 0 同優先級」），
    #   也不能被當成 rule_violation；它們在輸出規格前面另成一塊，有自己的上限。
    learned_rules = [
        n for n in (persona_notes or [])
        if n["kind"] == "correction" and n.get("source") == "learned"
    ]
    corrections = [
        n for n in (persona_notes or [])
        if n["kind"] == "correction" and n.get("source") != "learned"
    ]
    if corrections:
        # 排序：organic 優先（user 真實不滿意比黑名單規則重要），同類別內新到舊
        organic = [
            c for c in corrections
            if (c.get("source") or "rule_violation") == "organic"
        ]
        rule_violation = [
            c for c in corrections
            if (c.get("source") or "rule_violation") != "organic"
        ]
        organic_by_recent = sorted(
            organic,
            key=lambda x: (
                int(x.get("last_seen_at") or x.get("created_at", 0)),
                int(x.get("canonical_rule_id") or x.get("note_id") or 0),
            ),
            reverse=True,
        )
        organic_by_recurrence = sorted(
            organic,
            key=lambda x: (
                int(x.get("occurrence_count") or 1),
                int(x.get("last_seen_at") or x.get("created_at", 0)),
                int(x.get("canonical_rule_id") or x.get("note_id") or 0),
            ),
            reverse=True,
        )
        # Preserve immediate correction memory while still boosting repeated
        # failures.  Without a recency reserve, ten old recurrent rules can
        # evict a brand-new correction from the very next prompt.
        selected_organic: list[dict] = []
        selected_ids: set[tuple] = set()
        for candidate in organic_by_recent[:3] + organic_by_recurrence:
            identity = (
                candidate.get("canonical_rule_id"),
                candidate.get("note_id"),
                candidate.get("content"),
            )
            if identity in selected_ids:
                continue
            selected_ids.add(identity)
            selected_organic.append(candidate)
            if len(selected_organic) == 10:
                break
        selected_organic.sort(
            key=lambda x: (
                int(x.get("occurrence_count") or 1),
                int(x.get("last_seen_at") or x.get("created_at", 0)),
                int(x.get("canonical_rule_id") or x.get("note_id") or 0),
            ),
            reverse=True,
        )
        rule_violation.sort(key=lambda x: x.get("created_at", 0), reverse=True)
        sorted_corrections = (selected_organic + rule_violation)[:10]

        base += (
            "\n\n【⚠️ 規則 0 延伸：你過去違規 / 被使用者糾正過的事項 — "
            "**任何一條再犯 = 嚴重失敗**，比照規則 0 同優先級】\n"
            "（organic = user 直接講「不對 / 你誤會」之類的真實糾正，最該避免重蹈覆轍）\n"
        )
        for i, c in enumerate(sorted_corrections, 1):
            src = c.get("source") or "rule_violation"
            tag = "organic" if src == "organic" else "rule"
            occurrence = int(c.get("occurrence_count") or 1)
            recurrence_tag = f"|出現 {occurrence} 次" if occurrence > 1 else ""
            base += f"[{i}|{tag}{recurrence_tag}] {c['content']}\n"

    if facts:
        # 2026-10-10 review：每條事實一行（舊資料裡的多行 /記住 不能偽造別的行）
        facts_block = "\n".join(f"- {speaker_turns.one_line(f)}" for f in facts)
        # 2026-10-09 Andrew：記憶要區分不同的人，不能全部當「使用者」。
        base += (
            "\n\n你記得的家人長期事實與附上的資料（事實自動從過往對話抽出）：\n"
            "- 開頭是「稱呼：」的是那位家人的事實，只用在那個人身上，不要套到正在說話的人或其他家人。\n"
            "- 「（現在說話的是：…）」是正在跟你說話的家人。\n"
            "- 開頭是【系統…】的是程式附上的資料（例如即時報價），照常使用。\n"
            f"{facts_block}"
        )
    # 2026-10-10 review：對話紀錄的寫法（memory.speaker_turn），轉貼的「某某：」不是那個人在說話。
    base += (
        "\n\n最近對話裡，家人訊息的開頭是說話的人（「稱呼：」；「（不確定是誰）：」是認不出哪位家人）；"
        "同一則訊息的其他行前面有全形空白，那些行裡的「某某：」是訊息內容（例如轉貼的對話），不是那個人在說話。"
    )
    # 2026-10-24 咪寶自動學習糾正：從家人明確不滿學到的做法，緊貼在輸出規格前面、明寫排在規格之下
    # （v2.1 #6）；不擠掉上面的糾正記憶。沒有學到的規則時提示詞和以前逐字相同。
    if learned_rules:
        base += "\n\n" + _LEARNED_RULES_TITLE
        for note in learned_rules[:_LEARNED_RULES_MAX]:
            base += f"\n- {speaker_turns.one_line(str(note.get('content') or ''))}"
    # Keep the current contract last so recalled examples/persona notes cannot
    # reintroduce the retired verbosity or unsolicited source lists.
    base += "\n\n" + _OUTPUT_STYLE_RULE + "\n\n" + VIDEO_COMMENTARY_CONTRACT + "\n\n" + QUOTE_CONTEXT_RULE
    return base


def _build_config(
    facts: list[str],
    persona_notes: list[dict] | None = None,
    user_input=None,
    recall_hits: list[dict] | None = None,
    case_hits: list[dict] | None = None,
    *,
    last_tier: bool = False,
) -> types.GenerateContentConfig:
    system_instruction = _build_system_instruction(
        facts, persona_notes, user_input=user_input,
        recall_hits=recall_hits, case_hits=case_hits,
    )
    if last_tier:
        if _LAST_TIER_TOOLS:
            return types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=_LAST_TIER_TOOLS,  # type: ignore[arg-type]
            )
        return types.GenerateContentConfig(system_instruction=system_instruction)
    return types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=_TOOLS,  # type: ignore[arg-type]
        thinking_config=types.ThinkingConfig(thinking_budget=-1),  # -1 = 動態 thinking
    )


def _to_gemini_history(context: list[tuple[str, str]]) -> list[types.Content]:
    """把 [(role, text), ...] 轉成新 SDK 的 Content list。"""
    history = []
    for role, text in context:
        g_role = "user" if role == "user" else "model"
        history.append(
            types.Content(role=g_role, parts=[types.Part.from_text(text=text)])
        )
    return history



# ── 規則 0 post-check：第一句必須是判斷句、不可 echo / 空附和 ────────────────
_ECHO_OPENERS = (
    "咪寶看到",
    "咪寶覺得這",
    "我看到您",
    "咪寶之前提醒",
    "咪寶幫大家整理",
    "咪寶來幫大家",
    "咪寶來幫您",
    "咪寶明白了",
    "好的，咪寶",
    "謝謝您的提醒",
    "謝謝你的提醒",
    "明白了，現在是",
    # 純附和開頭（2026-05-05 下午第二次加，用戶反饋「不要永遠在附和」）
    "這個說法完全正確",
    "這說法完全正確",
    "完全正確喔",
    "您說的完全正確",
    "你說的完全正確",
    "您說得對",
    "你說得對",
    "這個觀念很正確",
    "您的觀念很正確",
    # Vision LLM 圖片描述 echo（2026-05-08 加，本機 Qwen2.5-VL 跑出來太「描述」）
    "這張圖片",
    "這張圖",
    "圖片中",
    "圖中",
    "圖裡",
    "從圖中",
    "從圖片",
    "可以看到",
    "圖片顯示",
    "圖片展示",
    "圖片介紹",
    "這是一張",
    "這份圖",
    "這份內容",
)
_EMPTY_PHRASES = (
    "歲月不敗美人",
    "真的讓人很心疼",
    "需要平衡多方面",
    "值得我們深思",
    "需要重視",
    "需要社會共同關注",
    # 假裝有 retrieval / 把 training cutoff 偽裝成資料庫（2026-05-05 加）
    "咪寶目前的資料庫",
    "咪寶的資料庫",
    "咪寶能查到的最新資料",
    "以咪寶能查到的最新",
    "咪寶資料庫只到",
    "咪寶目前的知識截止",
    # 敷衍結尾 / 推託 / 空建議（2026-05-05 加，用戶反饋「每個留言都是敷衍」）
    "投資股市還是要參考",
    "請您留意",
    "建議您留意",
    "請您自行判斷",
    "咪寶沒辦法預測",
    "建議您參考最新",
    "請參考最新的市場",
    "咪寶沒有辦法",
    "請您查詢",
    # 半敷衍：有形式無觀點（2026-05-05 下午加，用戶反饋「有來源沒中心思想」）
    "確實是一種很好的",
    "確實是一個很好的",
    "確實是很好的方式",
    "這做法很好",
    "這方法很好",
    "值得肯定的做法",
    "這比單純的",
    "更能全面反映",
    # 純附和（2026-05-05 下午第二次加）
    "最直接的方法",
    "最有效的方法",
    "最簡單的方式",
    "是最好的方式",
    "是最好的方法",
    "最重要的方式",
    "最重要的觀念",
    # 輕描淡寫用戶的擔憂（2026-07-01 加，Note 150：用戶說「好恐怖，我是來到亞馬遜嗎」bot 回「可能是想像力太豐富了」）
    "可能是想像力太豐富了",
    "可能是您的想像力",
    "可能是你的想像力",
)


# 專業議題回覆但缺 URL 結構檢查
_NEWS_CASE_TOPIC_HINTS = (
    "投資", "股市", "股票", "保險", "醫療", "教育", "法律",
    "理財", "基金", "ETF", "房地產", "詐騙", "疫苗", "藥",
    "記帳", "淨資產", "淨值", "退休", "資產配置",
)


# 觀點 marker — 至少一個出現才算「有中心思想」
_OPINION_MARKERS = (
    "我覺得", "我認為", "我看法", "我這邊覺得", "我這邊看",
    "我看是", "我這邊判斷", "我的判斷", "我傾向",
    "問題在於", "問題不在", "重點不在",
    "不太一樣", "看法不同", "我不同意",
    "我反對", "我支持", "比較好的做法是",
    "關鍵是", "更該關注的是", "真正該",
    # 強勢判斷詞（即使沒 explicit 我，也算明確觀點）
    "這做法的問題", "這個方法的問題", "這論點不對",
    "這說法不對", "這篇報導漏了", "這份資料缺",
)


# Sectional structure markers (2026-05-17 加，補規則 0 對「正方+反方+綜合」三段結構的執行)
# 三類各至少一個 marker 命中才算有完整 sectional 結構
_PRO_MARKERS = (
    "正方", "同意的部分", "支持的部分", "好的部分",
    "支持理由", "同意 ", "✅", "贊成",
)
_CON_MARKERS = (
    "反方", "反對的部分", "質疑的部分", "壞的部分",
    "反對理由", "反方理由", "反對 ", "❌", "質疑",
)
_SUMMARY_MARKERS = (
    "綜合", "整合", "結論", "權衡", "判斷依據",
    "最終建議", "最終立場", "最終 ", "綜合判斷",
)

# 專業議題回覆硬性下限 (per _CORE_PROMPT line 369 + _RULE_NEWS_CASE line 530-532)
_MIN_CHARS_NEWS_CASE = 350
_MIN_URLS_NEWS_CASE = 3
_MIN_DOMAINS_NEWS_CASE = 2

# N1 fix (2026-05-30): 排除中文標點（，。、；：！？「」）與全形括號。原 [^/\s)]+ 在
# URL 後緊接中文逗號（無空格，中文很常見）時會把兩個 URL 併成一個假 domain token
# （'gov.tw，https:'）→ unique-domain 計數誤判 → 規則 0 品質 gate false +/-。
_URL_DOMAIN_RE = re.compile(
    r"https?://([^/\s)，。、；：！？「」（）]+)", re.IGNORECASE
)

_INTERNAL_TRACE_PREFIX_RE = re.compile(
    r"^\s*(?:(THOUGHT|ANALYSIS|REASONING)\b|(?:\[\[?\s*)?(?:思考|推理|內部思考|思緒|內部判斷|判斷結果)(?:\s*\]?\])?\s*[:：]?|\[\[?\s*分析\s*\]?\]\s*[:：]?)",
    re.IGNORECASE | re.DOTALL,
)
_INTERNAL_TRACE_MARKERS = (
    "The user is asking",
    "My response should",
    "Let's ensure it adheres to the rules",
    "Let's re-evaluate",
    "As per rule",
    "I must respond",
    "I need to clarify",
    "First sentence needs",
    "This directly answers",
    "Rule 0:",
    "規則 0:",
    "判斷問題類型",
    "處理連結內容",
    "回覆結構",
    "執行 concise_search",
    "我需要判斷",
    "The user posted",
    "The user shared",
    "The user sent",
    "I need to determine",
    "response structure",
)


def _has_sectional_structure(reply: str) -> tuple[bool, list[str]]:
    """檢查 reply 是否含正方/反方/綜合三段 sectional structure。
    回 (has_full_structure, missing_section_names_list)。
    """
    has_pro = any(m in reply for m in _PRO_MARKERS)
    has_con = any(m in reply for m in _CON_MARKERS)
    has_summary = any(m in reply for m in _SUMMARY_MARKERS)
    if has_pro and has_con and has_summary:
        return True, []
    missing = []
    if not has_pro:
        missing.append("正方/同意段")
    if not has_con:
        missing.append("反方/反對段")
    if not has_summary:
        missing.append("綜合/結論段")
    return False, missing


# _count_zh_chars moved to gemini_core.py (Phase 2B.2.2, 2026-05-19)


def _count_unique_domains(s: str) -> int:
    """從 reply 取 URL 並 count unique netloc (主域 / 子域算同一網域簡化)。"""
    return len({d.lower() for d in _URL_DOMAIN_RE.findall(s)})


def _looks_like_internal_trace(reply: str) -> bool:
    """Detect leaked reasoning/checklist text before it reaches LINE."""
    from output_validator import _internal_trace_reply

    return _internal_trace_reply(reply)


def _violates_quality(reply: str, user_input_text: str = "") -> tuple[bool, str]:
    """規則 0 post-check：偵測 echo opener / 空附和 / 敷衍 / 缺 URL 結構。

    user_input_text：使用者的訊息文字，用於判斷是否觸發專業議題的「必含 URL」要求。
    回 (violates, reason)。
    """
    s = (reply or "").strip()
    if not s:
        return False, ""
    if _looks_like_internal_trace(s):
        return True, "internal trace leakage: THOUGHT/reasoning checklist"
    for opener in _ECHO_OPENERS:
        if s.startswith(opener):
            return True, f"echo opener: {opener}"
    for phrase in _EMPTY_PHRASES:
        if phrase in s:
            return True, f"empty phrase: {phrase}"
    # 2026-09-26 Andrew：不要總結／附和使用者說過的話，只要糾正、建議、新資訊。
    # 這裡的 user_input 可能含程式搜尋／檔案素材，不做逐字比對；逐字與語意重述
    # 由 main._enforce_new_value_reply 以實際群組內容判斷。
    reason = restatement_reason(s, user_input_text, check_copy=False)
    if reason:
        return True, reason

    return False, ""


def _log_quality_violation(
    group_id: str | None,
    reply: str,
    reason: str,
) -> None:
    """retry 後仍違規時，存到 persona_notes 供未來自我學習。失敗 silent。

    source='rule_violation'：黑名單詞觸發的硬規則違規，跟 organic（user 真實糾正）區分。
    """
    if not group_id:
        return
    try:
        from memory import add_persona_note  # local import 避免循環依賴

        add_persona_note(
            group_id,
            "correction",
            "規則 0 post-check 違規",
            f"違規原因：{reason}\n違規回覆（前 200 字）：{reply[:200]}",
            source="rule_violation",
        )
    except Exception as e:
        logger.warning("_log_quality_violation failed: %s", e)


def _alert_quality_violation(reply: str, reason: str) -> None:
    """retry 仍違規 → Discord DM 通知。失敗 silent。"""
    try:
        import notify_discord

        msg = (
            "🚨 **咪寶 quality post-check 失敗**\n"
            f"原因：{reason}\n"
            f"違規回覆前 300 字：\n{reply[:300]}"
        )
        notify_discord.send_dm(msg)
    except Exception as e:
        logger.warning("_alert_quality_violation failed: %s", e)


# 對外接受的 parts 型別：單純字串、單個 Part、或 list 混合（text + bytes）
MessageInput = Union[str, types.Part, list]


def _quality_gate(
    chat_session,
    text: str,
    grounding_urls: list[tuple[str, str]],
    user_input,
    group_id: str | None,
    *,
    response=None,
    model: str = "",
    max_retries: int = 3,
    last_tier: bool = False,
) -> str:
    """規則 0 post-check：違規 → retry 最多 ``max_retries`` 次；仍違規才 log+notify.

    Phase 2B.2.3a (2026-05-19): refactored from chat()-nested closure to
    top-level function. user_input + group_id now passed explicitly so
    rag_graph.py can invoke this from a graph node.

    2026-10-04: ``response`` is the response that produced ``text``; the
    search details of the response behind whatever text is finally returned
    are recorded in ``reply_provenance`` (with ``model``) so reply filters
    can see what its search supports.  ``last_tier`` books retries into the
    per-model counter only.
    """
    user_text = _extract_text(user_input)
    violates, reason = _violates_quality(text, user_text)
    if not violates:
        return _record_reply(
            _append_sources(text, grounding_urls, user_text=user_text), response, model
        )

    prev_violations: list[tuple[str, str]] = [(text, reason)]
    current_text = text
    current_urls = grounding_urls
    current_response = response

    def _blocked_if_internal_trace(value: str, why: str) -> str:
        if "internal trace leakage" in why or _looks_like_internal_trace(value):
            return ""
        if why.startswith("restatement"):
            # 重寫後仍在重述：刪掉重述句；沒有新價值就不回覆。
            value = strip_restatement(value, user_text, check_copy=False)
            if not value:
                return ""
        return _record_reply(
            _append_sources(value, current_urls, user_text=user_text),
            current_response,
            model,
        )

    for attempt in range(1, max_retries + 1):
        current_reason = prev_violations[-1][1]
        logger.warning(
            "quality post-check 違規（%s），retry %d/%d",
            current_reason, attempt, max_retries,
        )

        forbidden_block = "\n".join(
            f"  禁止重複（前 60 字）：{(t or '')[:60]}"
            for t, _ in prev_violations
        )

        if "internal trace leakage" in current_reason:
            retry_prompt = (
                f"上次回覆違規（{current_reason}）。重寫：只輸出要發給 LINE 使用者的正式繁體中文回答。\n"
                "嚴禁輸出 THOUGHT、ANALYSIS、REASONING、英文推理、自我檢查、規則清單、"
                "「The user is...」「My response should...」「Let's...」等內部分析文字。\n"
                "直接從答案或判斷句開始，保留必要資訊並精簡；只有使用者要求才列正反方或來源。\n\n"
                f"前面違規過的回覆，**首 60 字一字不差禁止再用**：\n{forbidden_block}"
            )
        elif "缺多源 URL" in current_reason or "沒中心思想" in current_reason:
            retry_prompt = (
                f"上次回覆違規（{current_reason}）。重寫成簡短、清楚、直接回答問題的正式回覆。"
                "不要硬湊正反方段落或來源清單；保留必要依據，只有使用者要求才列來源。\n\n"
                f"前面違規過的回覆，**首 60 字一字不差禁止再用**：\n{forbidden_block}"
            )
        elif current_reason.startswith("restatement"):
            retry_prompt = (
                RESTATEMENT_RETRY_PROMPT.format(reason=current_reason)
                + f"\n\n前面違規過的回覆，**首 60 字一字不差禁止再用**：\n{forbidden_block}"
            )
        elif "echo opener" in current_reason:
            retry_prompt = (
                f"上次回覆違規（{current_reason}）。重寫，第一句必須是判斷句、"
                "禁止『咪寶明白了 / 謝謝您 / 現在是 X 年 / 您說得對 / 完全正確』"
                "這類重述或純附和開頭。\n\n"
                f"前面違規過的回覆，**首 60 字一字不差禁止再用**：\n{forbidden_block}"
            )
        elif "empty phrase" in current_reason:
            retry_prompt = (
                f"上次回覆違規（{current_reason}）。重寫：禁止假裝有資料庫、"
                "禁止把訓練資料 cutoff 偽裝成『資料庫最新更新日』、"
                "禁止『請您留意 / 建議您查 / 還是要參考』敷衍結尾。"
                "真不會查，直接說『我沒有即時 X 查詢，建議查 [具體網址]』。\n\n"
                f"前面違規過的回覆，**首 60 字一字不差禁止再用**：\n{forbidden_block}"
            )
        else:
            retry_prompt = (
                f"上次回覆違反規則 0（{current_reason}），重寫，"
                "第一句必須是判斷句不是 echo。\n\n"
                f"前面違規過的回覆，**首 60 字一字不差禁止再用**：\n{forbidden_block}"
            )

        try:
            retry_resp = chat_session.send_message(retry_prompt)
            _book_request(retry_resp, model, last_tier)
            retry_text = _clean_reply((retry_resp.text or "").strip())
            retry_urls = _extract_grounding_urls(retry_resp)
        except Exception as e:
            logger.warning("quality retry %d 呼叫失敗: %s", attempt, e)
            note_media_rate_limit(model, e)
            if last_tier:
                track_model(model, "chat", ok=False)
            else:
                _track_if_media_model(model, "chat", ok=False)
            return _blocked_if_internal_trace(current_text, current_reason)

        if not retry_text:
            return _blocked_if_internal_trace(current_text, current_reason)

        if retry_urls:
            reply_provenance.mark_searched()  # the rewrite now adopted was grounded
        current_text = retry_text
        current_urls = retry_urls or current_urls
        current_response = retry_resp

        violates_now, reason_now = _violates_quality(retry_text, user_text)
        if not violates_now:
            logger.info("quality post-check retry %d 通過", attempt)
            return _record_reply(
                _append_sources(retry_text, current_urls, user_text=user_text),
                retry_resp,
                model,
            )

        prev_violations.append((retry_text, reason_now))
        if reason_now.startswith("restatement"):
            # 重述只重寫一次；仍重述就直接刪句，不再多花 retry 額度。
            break

    final_reason = prev_violations[-1][1]
    logger.warning(
        "quality post-check %d 次 retry 後仍違規（%s）",
        max_retries, final_reason,
    )
    if not final_reason.startswith("restatement"):
        # 重述由下方自動刪句處理，不另寫 persona note / Discord 告警。
        _log_quality_violation(group_id, current_text, final_reason)
        _alert_quality_violation(current_text, final_reason)
    return _blocked_if_internal_trace(current_text, final_reason)


# ════════════════════════════════════════════════════════════════════════════
# Phase 2B.2.3b — hoist _TRANSIENT_SIGS / _is_transient / _run to module level
# ════════════════════════════════════════════════════════════════════════════

_TRANSIENT_SIGS = (
    "503",
    "Server disconnected",
    "Connection reset",
    "RemoteProtocolError",
    "ReadTimeout",
    "ConnectError",
    "TimeoutError",
    "UNAVAILABLE",
)


def _is_transient(e: Exception) -> bool:
    s = str(e) + type(e).__name__
    return any(sig in s for sig in _TRANSIENT_SIGS)


def _chose_no_reply(response) -> bool:
    """An empty answer the model finished normally (STOP, no tool calls).

    Blocked prompts, SAFETY/MAX_TOKENS endings or tool-only turns are glitches
    worth a retry; a clean STOP with nothing to say is the model following
    NO_REPEAT_CONTRACT.
    """
    try:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return False
        candidate = candidates[0]
        finish = getattr(candidate, "finish_reason", None)
        if getattr(finish, "name", str(finish or "")) != "STOP":
            return False
        parts = getattr(getattr(candidate, "content", None), "parts", None) or []
        return not any(
            getattr(part, "function_call", None)
            or getattr(part, "executable_code", None)
            or getattr(part, "code_execution_result", None)
            for part in parts
        )
    except Exception:
        return False


def _log_chat_done(reply: str, model: str, started: float, attempts: int) -> str:
    """Latency line for a generation ``_run`` returns normally; never the text.

    ``attempts`` counts ``_run``'s own send attempts (empty-text / transient
    retries), not the Chinese rewrite or ``_quality_gate`` retries; the
    seconds include all of them.  Logging must never change the outcome, so
    the length is read defensively.
    """
    logger.info(
        "gemini chat done model=%s secs=%.2f attempts=%d len=%d",
        model,
        time.monotonic() - started,
        attempts,
        len(reply) if isinstance(reply, str) else 0,
    )
    return reply


def _run(
    model: str,
    *,
    user_input,
    context: list[tuple[str, str]],
    facts: list[str],
    persona_notes: list[dict] | None,
    recall_hits: list[dict] | None,
    case_hits: list[dict] | None,
    group_id: str | None,
    max_attempts: int = 3,
    max_quality_retries: int = 3,
    last_tier: bool = False,
) -> str:
    """Phase 2B.2.3b: top-level Gemini chat with 3-attempt retry + Chinese
    rewrite + quality gate. Hoisted from chat() closure so rag_graph.py can
    invoke from a graph node. 503/429-PerDay fallback stays in chat() wrapping
    this function (GP1 #2: keep retry node-internal, don't model as graph edges).

    2026-10-04: a daily-quota 429 marks ``model`` exhausted for the Pacific
    day (per-model file).  ``last_tier`` uses the tool-less config and books
    requests per model only; the last tier passes ``max_attempts=1`` and
    ``max_quality_retries=1`` (about three requests per reply).  The search
    details of the response behind the returned text are recorded in
    ``reply_provenance.record_grounding``.
    """
    started = time.monotonic()
    chat_session = _client.chats.create(
        model=model,
        config=_build_config(
            facts, persona_notes, user_input=user_input,
            recall_hits=recall_hits, case_hits=case_hits,
            last_tier=last_tier,
        ),
        history=_to_gemini_history(context),  # type: ignore[arg-type]
    )
    gate = {"model": model, "max_retries": max_quality_retries, "last_tier": last_tier}
    last_err: Exception | None = None
    for attempt in range(max_attempts):
        # Only the answer this attempt returns counts: a grounded draft that
        # was then dropped must not vouch for a later one (2026-10-03).
        reply_provenance.reset()
        try:
            response = chat_session.send_message(user_input)
            _book_request(response, model, last_tier)
            text = (response.text or "").strip()
            text = _clean_reply(text)
            if is_empty_marker(text):
                text = ""
            grounding_urls = _extract_grounding_urls(response)
            if text and grounding_urls:
                # A real Google Search fed this reply.
                reply_provenance.mark_searched()
            if not text and _chose_no_reply(response):
                # NO_REPEAT_CONTRACT tells the model to output nothing when it
                # has nothing new; re-sending the same prompt only squeezes out
                # an agree-and-restate reply and burns the 20-request budget.
                logger.info("gemini chat: model chose not to reply")
                return _log_chat_done("", model, started, attempt + 1)
            if text:
                user_text = _extract_text(user_input)
                trace_leaked, trace_reason = _violates_quality(text, user_text)
                if trace_leaked and "internal trace leakage" in trace_reason:
                    reply = _quality_gate(
                        chat_session, text, grounding_urls,
                        user_input, group_id, response=response, **gate,
                    )
                    return _log_chat_done(reply, model, started, attempt + 1)
                if not _is_chinese_majority(text):
                    logger.warning(
                        "gemini reply is not Chinese-majority, requesting Chinese rewrite"
                    )
                    retry_resp = chat_session.send_message(
                        "你剛才的回覆含有太多英文。請把剛才的回覆全部改成繁體中文再說一次，不要用英文。"
                    )
                    _book_request(retry_resp, model, last_tier)
                    retry_text = _clean_reply((retry_resp.text or "").strip())
                    if retry_text and _is_chinese_majority(retry_text):
                        retry_urls = _extract_grounding_urls(retry_resp)
                        if retry_urls:
                            reply_provenance.mark_searched()
                        reply = _quality_gate(
                            chat_session, retry_text,
                            retry_urls or grounding_urls,
                            user_input, group_id, response=retry_resp, **gate,
                        )
                        return _log_chat_done(reply, model, started, attempt + 1)
                reply = _quality_gate(
                    chat_session, text, grounding_urls,
                    user_input, group_id, response=response, **gate,
                )
                return _log_chat_done(reply, model, started, attempt + 1)
            logger.warning(
                "gemini chat attempt %d: empty text, retrying", attempt + 1
            )
            continue
        except Exception as e:
            last_err = e
            _book_failure(model, last_tier)
            note_media_rate_limit(model, e)
            if is_daily_quota_error(e):
                mark_model_exhausted(model)
            if _is_transient(e) and attempt < max_attempts - 1:
                logger.warning(
                    "gemini transient error (%s), retry %d/%d after 3s",
                    type(e).__name__,
                    attempt + 1,
                    max_attempts - 1,
                )
                time.sleep(3)
                continue
            raise
    if last_err:
        raise last_err
    raise RuntimeError(f"gemini chat: empty text after {max_attempts} attempts")


def _chat_via_graph(
    user_input,
    context: list[tuple[str, str]],
    facts: list[str],
    persona_notes: list[dict] | None,
    group_id: str | None,
) -> str:
    """Phase 2B.4: invoke rag_graph instead of inline RAG flow.

    Behavior contract: byte-identical output to the inline chat() path
    under same mocked `_run` / `embedding_recall` / `stock_quote`
    (rag_graph.py:7-8). 503 / 429-PerDay fallback lives in
    `rag_graph._node_generate` so the retry re-uses already-resolved
    recall_hits / case_hits without re-traversing retrieval nodes.

    Caller MUST pass the post-stock-mutation `facts` list — chat() does
    `facts = list(facts) + [...]` to inject yfinance quotes BEFORE the
    flag branch; passing the original parameter would drop stock context.

    Lazy `import rag_graph` is intentional: keeps langgraph out of the
    import graph when the flag is OFF.

    Phase 2B.5: model is now passed via `config={"configurable": {...}}`
    (idiomatic langgraph) rather than as a state field. The graph's
    `_node_generate` reads model from config only — no longer from state.
    """
    import rag_graph
    # TODO(2026-10-04 review): with USE_RAG_GRAPH on, the provenance mark set
    # inside _run lives in langgraph's copied context and never reaches
    # _llm_chat; return it in the graph state before turning the flag on.
    state: rag_graph.RagInput = {
        "user_input": user_input,
        "context": context,
        "facts": facts,
        "persona_notes": persona_notes,
        "group_id": group_id,
    }
    config = {"configurable": {"model": settings.gemini_model}}
    # Phase 2B.6: state is RagInput (5 caller-set fields). langgraph at
    # runtime accepts the dict and the graph's StateGraph(RagState) is
    # total=False so omitting node-set fields is fine; mypy strict mode
    # may flag the covariance — silenced as honest documentation that
    # the caller genuinely owns only the input fields.
    return rag_graph.get_graph().invoke(state, config=config)["response"]  # type: ignore[arg-type]


def chat(
    user_input: MessageInput,
    context: list[tuple[str, str]],
    facts: list[str],
    persona_notes: list[dict] | None = None,
    group_id: str | None = None,
) -> str:
    """
    主對話入口。
    - user_input：這次的新訊息。可以是：
        * str：純文字
        * types.Part：單個 Part（例如一張圖片）
        * list：混合 list（例如 [text, image_bytes_part]）
    - context：舊對話歷史（舊→新），不含這次的訊息
    - facts：長期事實，會注進 system instruction
    - persona_notes：人設範例 + 糾正記憶，注進 system instruction
    - group_id：選填；用於 quality post-check 違規時將紀錄存到對應 group 的
      persona_notes（自我學習）。沒給就跳過 DB 紀錄，仍會 Discord 通知。

    主 model 連續 503 後自動 fallback 到 lite model。
    """
    # 即時股價 pre-fetch（2026-05-05 加，避免 bot 假裝有資料庫）
    # 偵測到 user 訊息含股票代號 / 標的 → yfinance 抓即時 → 注入 facts
    try:
        import stock_quote  # local import 避免循環依賴 + 保持 yfinance 為 optional dep

        # 2026-10-24 (B8.2): only what the family typed (and quoted) names a stock; the
        # title and description of a pre-read video say TV, APP, HTML, AI …
        _user_text_for_quote = reply_guards.user_typed_text(_extract_text(user_input))
        # 2026-11-07: past a Claude miss the prompt already has its prices, the ones the reply
        # is checked against.  A family member typing the marker only saves this fetch.
        _has_prices = stock_quote.CHAT_QUOTE_BLOCK_START in _extract_text(user_input)
        _quotes = None if _has_prices else stock_quote.get_contextual_quotes_text(
            _user_text_for_quote,
            context=context,
        )
        if _quotes:
            facts = list(facts) + [
                "【系統｜市場報價（剛取得，這是公開報價資料，**不是**訓練資料）】"
                f"\n{_quotes}\n"
                "⚠️ 直接用上面數字回答，禁止說『咪寶資料庫只到』『咪寶能查到的最新資料是 X 年 X 月』"
                "這類話術 — 上面數字就是當前資料。"
            ]
            logger.info(
                "stock_quote injected (user_text head=%r, quotes head=%r)",
                _user_text_for_quote[:50],
                _quotes[:80],
            )
    except Exception as e:
        # 失敗不阻塞主流程，bot 退回原本的「誠實說沒查到」行為
        logger.warning("stock_quote pre-fetch 失敗（非致命）: %s", e)

    # Phase 2B.4: route through rag_graph if flag ON. Default OFF — inline
    # path unchanged. `facts` is already post-stock-mutation here (must be).
    # Parity contract per rag_graph.py:7-8 + §3 chain consensus.
    if settings.use_rag_graph:
        return _chat_via_graph(
            user_input=user_input,
            context=context,
            facts=facts,
            persona_notes=persona_notes,
            group_id=group_id,
        )

    # Semantic recall (2026-05-19) — 在主對話前撈相關歷史 + 類似 case 注入 system instruction
    # 失敗永遠 silent，Gemini 仍照舊跑（recall_hits / case_hits 為 None 等於不注入）
    recall_hits: list[dict] | None = None
    case_hits: list[dict] | None = None
    if group_id:
        try:
            import embedding_recall
            _user_text_for_recall = _extract_text(user_input)
            if _user_text_for_recall and len(_user_text_for_recall.strip()) >= MIN_RECALL_LEN:
                recall_hits = embedding_recall.retrieve(
                    group_id, _user_text_for_recall
                ) or None
                if _NEWS_CASE_RE.search(_user_text_for_recall):
                    case_hits = embedding_recall.retrieve_case_pairs(
                        group_id, _user_text_for_recall
                    ) or None
        except Exception as e:
            logger.warning("semantic recall retrieve failed: %s", e)

    # Phase 2B.5: typed dict literal for mypy narrowing at `**_run_kwargs` call.
    # Shared TypedDict in gemini_core ensures graph + inline paths build
    # byte-identical kwargs (parity-by-construction).
    _run_kwargs: _RunKwargs = {
        "user_input": user_input,
        "context": context,
        "facts": facts,
        "persona_notes": persona_notes,
        "recall_hits": recall_hits,
        "case_hits": case_hits,
        "group_id": group_id,
    }
    try:
        return _run(settings.gemini_model, **_run_kwargs)
    except Exception as e:
        err = str(e)
        # 主 model 503 / 429 (daily quota) 都 fallback 到 lite model
        # （2026-10-04：_run 已把撞到日額度的 model 記進每模型用量檔）
        is_503 = "503" in err
        is_429_perday = ("429" in err or "RESOURCE_EXHAUSTED" in err) and (
            "PerDay" in err or "free_tier_requests" in err
        )
        if (is_503 or is_429_perday) and settings.gemini_model != settings.gemini_light_model:
            reason = "503" if is_503 else "429 daily quota"
            logger.warning(
                "gemini main model %s exhausted, falling back to %s",
                reason,
                settings.gemini_light_model,
            )
            return _run(settings.gemini_light_model, **_run_kwargs)
        raise


def chat_last_tier(
    user_input: MessageInput,
    context: list[tuple[str, str]],
    facts: list[str],
    persona_notes: list[dict] | None = None,
    group_id: str | None = None,
) -> str | None:
    """One reply from the separate-quota last tier; ``None`` = no reply.

    For when both 2.5 models are spent (daily 429) or unavailable (503).  It
    is deliberately not inside chat(): a quota recheck that only the last tier
    answered must not clear the 2.5 quota flag.  One attempt and one quality
    retry (about three requests per reply), no tools (``_LAST_TIER_TOOLS``:
    this key refuses the tier's search-grounded requests, so it cannot search
    and its replies are ungrounded), and per-model accounting only.  Returns
    ``None`` without a request when the tier is off, at its daily cap, marked
    exhausted, or backing off; a daily 429 marks it exhausted (in ``_run``)
    and any other error backs it off for 60 s.  ``""`` is the model choosing
    not to reply.  The returned reply's search details (empty while the tier
    has no tools) are recorded in ``reply_provenance`` with the tier's model
    name; with no grounding it does not mark ``searched()``.
    """
    model = last_tier_model()
    if not model or not last_tier_allowed("chat"):
        return None
    try:
        reply = _run(
            model,
            user_input=user_input,
            context=context,
            facts=facts,
            persona_notes=persona_notes,
            recall_hits=None,
            case_hits=None,
            group_id=group_id,
            max_attempts=1,
            max_quality_retries=1,
            last_tier=True,
        )
    except Exception as e:
        if is_daily_quota_error(e):
            logger.warning("gemini last tier %s daily quota exhausted", model)
        else:
            _back_off_last_tier()
            logger.warning(
                "gemini last tier %s failed error_type=%s code=%s; backing off %ds",
                model, type(e).__name__, _error_code(e), _LAST_TIER_BACKOFF_SEC,
            )
        return None
    logger.info("gemini last tier %s answered len=%d", model, len(reply or ""))
    return reply


def _lite_or_main(prompt, config=None):
    """偏好 light model；lite 爆 429/RESOURCE_EXHAUSTED 自動 fallback 到 main。

    這個 helper 統一處理 lite → main 的反向 fallback（main → lite 已在 chat() 內）。
    任何「次要」呼叫（分類、feedback 掃描等）都該走這條路徑，避免 lite 爆時整支 die。
    """
    try:
        response = _client.models.generate_content(
            model=settings.gemini_light_model,
            contents=prompt,
            config=config,
        )
        _track_usage(response)
        _track_if_media_model(settings.gemini_light_model, "extract")
        return response
    except Exception as e:
        err = str(e)
        _track_failed_request()
        _track_if_media_model(settings.gemini_light_model, "extract", ok=False)
        note_media_rate_limit(settings.gemini_light_model, e)
        is_429 = "429" in err or "RESOURCE_EXHAUSTED" in err
        if is_429 and settings.gemini_light_model != settings.gemini_model:
            logger.warning(
                "gemini lite %s exhausted (429), falling back to main %s",
                settings.gemini_light_model,
                settings.gemini_model,
            )
            try:
                response = _client.models.generate_content(
                    model=settings.gemini_model,
                    contents=prompt,
                    config=config,
                )
                _track_usage(response)
                return response
            except Exception:
                _track_failed_request()
                raise
        raise


def ocr_image(data: bytes, mime_type: str = "image/jpeg") -> str | None:
    """圖片 OCR + 描述，不帶 tools / thinking / history，快速單次呼叫。"""
    try:
        prompt = [
            types.Part.from_bytes(data=data, mime_type=mime_type),
            "請描述這張圖片的內容。如果有文字（截圖、新聞、聊天記錄、貼文等），請完整抄出來。如果是一般圖片，用一兩句說明內容。全程繁體中文。",
        ]
        response = _client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,  # type: ignore[arg-type]
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        return (response.text or "").strip() or None
    except Exception as e:
        logger.warning("ocr_image failed: %s", e)
        return None


# 2026-10-09 Andrew：「咪寶記憶的部分，讓他區分不同人（說話的人），不能全部都一概當成
# 『使用者』」。對話每一行開頭是說話的人；抽出的每條事實都要指出是哪一位家人。
_FACT_EXTRACT_PROMPT = """下面是一段 LINE 家庭群組的對話。每則家人訊息的開頭是說話的人（例如「成員甲：」；「（不確定是誰）：」是認不出哪位家人）。
同一則訊息的其他行前面有全形空白，也是那個人說的；那些行裡出現的「某某：」是訊息內容（例如轉貼別處的對話），不代表那個人在說話。
「[burst]」底下是同一段時間的好幾則訊息，每則各自以說話的人開頭；「咪寶：」是聊天機器人。
請抽出「說話的人關於自己的長期事實」，例如：偏好、身份、住哪裡、工作或學校、長期習慣、固定行程……

規則：
1. person 只能是這些說話的人之一：{speakers}。每條事實只能是那則訊息開頭的人自己的事。
2. 說話的人說「我」就是他自己。講到別人的事（例如「我媽住台中」「妹妹下週考試」）不要抽，因為稱謂是從說話的人的角度，對不到群組裡的人。
3. 「（不確定是誰）」說的、看不出是誰的、咪寶說的話，以及轉貼內容裡別人的話，都不要抽。
4. 只抽跨對話都會成立的事實，不要抽這次對話的即時內容。
5. 不要抽健康與病況、用藥、感情與懷孕、債務與官司、金額與帳戶、證件與帳號、自傷念頭、受暴經驗這類私人細節。
6. fact 用繁體中文、簡短具體，不要寫人名，也不要寫「使用者」。
7. 沒抽到就回 []。只輸出 JSON 陣列，不要加說明、不要 markdown。

對話：
{dialogue}

只輸出 JSON 陣列，例如：[{{"person": "成員甲", "fact": "住在台中"}}, {{"person": "成員乙", "fact": "不吃牛肉"}}]"""


def extract_facts(
    context: list[tuple[str, str]], speakers: Sequence[str] = ()
) -> list[tuple[str, str]]:
    """從最近對話抽長期事實，回傳 [(稱呼, 事實)]；失敗或沒有已知稱呼就回 []（不 raise）。

    ``speakers`` 是可以掛事實的家人稱呼；模型給的 person 不在裡面就丟掉。
    """
    allowed = [str(s).strip() for s in speakers if str(s or "").strip()]
    if not context or not allowed:
        return []
    # A blank line between turns: a line without a name never reads as part of
    # the turn above it.
    dialogue = "\n\n".join(
        # 2026-10-10 review：咪寶自己的多行回覆也縮排，裡面的「某某：」不會像家人在說話
        (text if role == "user" else speaker_turns.speaker_turn("咪寶", text)) for role, text in context
    )
    prompt = _FACT_EXTRACT_PROMPT.format(dialogue=dialogue, speakers="、".join(allowed))
    try:
        # 抽 facts 走 flash（頻率低 = 每 10 輪 1 次，吃 20/day 很安全）
        response = _client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        items = json.loads(text)
    except Exception as e:
        logger.warning("extract_facts failed: %s", type(e).__name__)
        return []
    if not isinstance(items, list):
        return []
    known = set(allowed)
    facts: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        person = str(item.get("person") or "").strip()
        fact = str(item.get("fact") or "").strip()
        if person in known and fact and "使用者" not in fact:
            facts.append((person, fact))
    return facts


def _strip_code_fence(text: str) -> str:
    """去掉 markdown code fence，讓 json.loads 吃得下。"""
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    return text


# ── Reminder extraction（2026-05-08 加：從用戶訊息抽提醒事項）─────────────


def _extract_reminder_last_tier(prompt: str, config) -> object | None:
    """The same extraction on the separate-quota tier; ``None`` = unavailable."""
    model = last_tier_model()
    if not model or not last_tier_allowed("extract"):
        return None
    try:
        response = _client.models.generate_content(
            model=model,
            contents=prompt,
            config=config,
        )
    except Exception as e:
        track_model(model, "extract", ok=False)
        if is_daily_quota_error(e):
            mark_model_exhausted(model)
        else:
            _back_off_last_tier()
        logger.warning(
            "extract_reminder last tier %s failed error_type=%s code=%s",
            model, type(e).__name__, _error_code(e),
        )
        return None
    track_model(model, "extract")
    logger.info("extract_reminder answered by last tier %s", model)
    return response


# What extract_reminder takes from the model's answer (2026-11-13): the six keys its prompt asks
# for.  Every other key (mention_aliases, _trusted_direct_request, _time_*, _date_*) is the
# program's, and a pasted message could ask the model for one: mention_aliases ["all"] pinged the
# whole group at every push.  Keep this and the prompt's schema in step.  action is only checked
# to be text that is not blank, not for its words: an @ or a line break there still reaches the
# receipt, and every push pings a member it names (the next stage,
# ops/state/line_bot_reminder_extract_mention_20261113/).
_REMINDER_MODEL_NUMBER_KEYS = ("year", "month", "day", "hour", "minute")
_REMINDER_MODEL_KEYS = ("action", *_REMINDER_MODEL_NUMBER_KEYS)


def _reminder_model_number(value: object) -> int | None:
    """A whole number from 0 to 9999: 15, 15.0, "15" or " 15 " (text has at most four digits).

    None for anything else.  The callers' date check then fails only with ValueError, which they
    handle.  An Infinity or a huge number raised OverflowError there instead: the drain put the row
    back and asked the model again on every drain.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():  # False for Infinity and NaN too
            return None
        value = int(value)
    elif isinstance(value, str):
        value = value.strip()
        if not (1 <= len(value) <= 4 and value.isdecimal()):
            return None
        value = int(value)
    if not isinstance(value, int) or not 0 <= value <= 9999:
        return None
    return value


def extract_reminder(text: str, today_iso: str | None = None) -> dict | None:
    """從訊息抽 (action, datetime) 未來提醒。

    用 light model（每次 call 成本低）；它 429／5xx／逾時時改用第三層（同一
    prompt、thinking_budget=0）。回傳 schema：{action, year, month, day, hour, minute}

    2026-10-04 介面約定（呼叫端依此分流）：
    - dict：建立提醒。
    - None：模型判定不是提醒（或答案讀不懂、或訊息本身不適用）；不要用本機路徑推翻。
    - raise：模型無法使用（light 與第三層都 429、5xx、逾時，或其他 API 錯誤）。
      light 撞過的原始例外原樣 raise，caller 的 _is_quota_error 仍能判 PerDay。
    """
    if not text or len(text) > 500:
        return None
    if reminder_intent.is_obvious_noncommittal_source(text):
        return None
    # 2026-12-24：像轉貼詐騙通知的訊息不叫模型（明說要提醒的也不建，main 會先回固定句）。
    # getattr：reminder_intent 只部署一半、還沒有這個函式時照舊，不能變成例外（呼叫端會當成模型不可用而排隊）。
    scam_check = getattr(reminder_intent, "is_scam_notice", None)
    if scam_check is not None and scam_check(text, via="precheck"):
        return None

    if today_iso is None:
        today_iso = datetime.now().strftime("%Y-%m-%d %A")

    prompt = f"""任務：從下面的訊息抽出「未來時間性提醒事項」。

今天日期：{today_iso}

回 JSON，schema：
{{"action": "簡短動作描述（< 30 字）",
  "year": 年, "month": 月, "day": 日, "hour": 時, "minute": 分}}

判斷規則：
- 訊息明確指向未來特定日期的具體動作 → 回 JSON
- 未指定明確時鐘時：早上/上午預設 09:00，晚上預設 19:00，完全沒說時段預設 12:00
- 沒明確日期、過去事件、純閒聊、純情緒、純資訊分享 → 回 null
- 沒指定年份 → 用今年（最近的未來該日期）
- 沒指定分鐘 → 0
- 動作要保留關鍵資訊（地點、對象）但精簡

範例：
input: "22號星期五下午14:00拿喜來登贈送的生日蛋糕"
output: {{"action": "拿喜來登贈送的生日蛋糕", "year": 2026, "month": <根據今年推>, "day": 22, "hour": 14, "minute": 0}}

input: "明天早上 9 點要開會"
output: {{"action": "開會", "year": <今年>, "month": <明天月份>, "day": <明天日期>, "hour": 9, "minute": 0}}

input: "明天提醒我領米"
output: {{"action": "領米", "year": <今年>, "month": <明天月份>, "day": <明天日期>, "hour": 12, "minute": 0}}

input: "今天天氣真好"
output: null

input: "我昨天去了餐廳"
output: null

input: "下週三晚上要去看電影"
output: {{"action": "看電影", ...下週三日期, "hour": 19, "minute": 0}}（晚上預設 19:00）

訊息：{text}

只回 JSON 或 null，不要解釋、不要 code fence。"""

    config = types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_budget=0),
    )
    lite_model = settings.gemini_light_model
    try:
        response = _client.models.generate_content(
            model=lite_model,
            contents=prompt,
            config=config,
        )
        _track_usage(response)  # D1c: reminder 抽取也燒 Google quota，計入 usage 讓 reserve gate 看得到
        _track_if_media_model(lite_model, "extract")
    except Exception as lite_error:
        _track_if_media_model(lite_model, "extract", ok=False)
        note_media_rate_limit(lite_model, lite_error)
        if _is_rate_limited(lite_error):
            # R3: 429 不再靜默吞 → 計入失敗 quota；原 SDK 字串保留，
            # 讓 caller 用 _is_quota_error 判 PerDay 決定 mark exhausted + enqueue 補抽
            _track_failed_request()
            if is_daily_quota_error(lite_error):
                mark_model_exhausted(lite_model)
        response = None
        if _is_rate_limited(lite_error) or _is_unavailable(lite_error):
            response = _extract_reminder_last_tier(prompt, config)
        if response is None:
            logger.info(
                "extract_reminder model unavailable error_type=%s code=%s",
                type(lite_error).__name__, _error_code(lite_error),
            )
            raise
    try:
        raw = _strip_code_fence((response.text or "").strip())
        if not raw or raw.lower() in ("null", "none"):
            return None
        result = json.loads(raw)
        # 驗證 schema
        if not isinstance(result, dict):
            return None
        # Keep only the keys the prompt asks for, before the program adds its own (_time_* below):
        # done after, a _time_default_kind the model wrote would survive whenever the text names a clock.
        dropped = len(result.keys() - _REMINDER_MODEL_KEYS)
        if dropped:
            # A count only: the key names are the model's words.
            logger.info("extract_reminder dropped %d key(s) the prompt never asked for", dropped)
        result = {key: result[key] for key in _REMINDER_MODEL_KEYS if key in result}
        required = ("action", "month", "day", "hour", "minute")
        if not all(k in result for k in required):
            return None
        if isinstance(result["action"], str):
            import line_mentions

            result["action"] = line_mentions.clean_model_words(result["action"])
        if not isinstance(result["action"], str) or not result["action"][:50].strip():
            # Not words (null, a number, a list), or blank in the 50 characters kept below: str() made
            # a null into a reminder called 「None」.
            logger.info("extract_reminder unreadable action type=%s", type(result["action"]).__name__)
            return None
        # year 預設今年（沒給或 null）
        if result.get("year") is None:
            result["year"] = datetime.now().year
        default_time = reminder_intent.resolve_reminder_default_time(text)
        if not reminder_intent.has_explicit_reminder_clock(text):
            if default_time is None:
                return None
            result["hour"], result["minute"], default_kind = default_time
            result["_time_was_defaulted"] = True
            result["_time_default_kind"] = default_kind
        # action 長度限制
        result["action"] = str(result["action"])[:50]
        from reminder_restatement import complete_result

        result = complete_result(text, result, datetime.fromisoformat(today_iso[:10]).date())
        if reminder_intent.should_reject_reminder_candidate(
            text,
            result["action"],
        ):
            return None
        # Last, so the check sees the numbers the callers will use: the program has already replaced
        # the model's time when the text names no clock, and its date when it names one weekday and
        # no date.
        for key in _REMINDER_MODEL_NUMBER_KEYS:
            value = result[key]
            number = _reminder_model_number(value)
            if number is None:
                # The key is one of ours and the type name Python's: no words of the model's.
                logger.info("extract_reminder unreadable %s type=%s", key, type(value).__name__)
                return None
            result[key] = number
        try:
            result["action"].encode("utf-8")
        except UnicodeEncodeError:
            # A lone surrogate (JSON "\ud800") cannot be stored: the drain put the row back and asked
            # the model again on every drain.  Last, as the program may have replaced the action.
            logger.info("extract_reminder unwritable action (lone surrogate)")
            return None
        return result
    except Exception as e:
        # The model answered but not with a usable reminder.
        logger.info("extract_reminder unreadable answer (non-fatal) error_type=%s", type(e).__name__)
        return None


# ── Burst 分類器（主動過濾的核心）─────────────────────────────────────────

_CLASSIFY_PROMPT = """你是一個 LINE 群組 bot 的「過濾器」。下面是群組裡最近幾則訊息。
請判斷這段對話裡，有沒有「值得你主動回應/查證」的內容。

【必須主動回應】的情境：
- 有人分享新聞連結、轉貼文章，尤其是可能有事實爭議或假訊息風險
- 有人在討論政治、選舉、兩岸、族群、宗教、疫苗、健康等需要查證的敏感話題
- 有人提出明確問題（不是反問、不是閒聊語助詞）
- 有人轉貼長文（> 80 字的正式文字段落），像是論點、聲明、文章節錄
- 短訊息（< 80 字）但包含可疑的事實宣稱（數據、政策、研究結論、健康偏方等看起來可能是假訊息的內容）→ respond，讓主模型去查核
- **引人好奇的具體數字或話題**（年薪/月收、房價、投資報酬、產業營收、政策影響人數、疾病比例、某人職業/身份、某公司內幕等），即使是陳述句、即使沒人直接問「真的假的」，只要搜尋能補充背景或推論出有用資訊 → respond
- 群組裡有人提到「某某人年收 X」「某某工作賺 Y」這類話題，bot 該主動上網搜尋並推論可能的職業/行業/背景，附 2~3 條來源 → respond

【不要回應】的情境：
- 純閒聊（「吃飯了嗎」「晚安」「哈哈」「好喔」「讚」）
- 貼圖、emoji、反應詞
- 問候、寒暄、打招呼
- 家人之間的日常互動（「幫我買個東西」「我等等到家」）
- 單純表達情緒（「累死」「好棒」）
- 短訊息（< 80 字）且內容正確無誤或只是閒聊觀點，不涉及可疑事實

【你已學到的規則】（要遵守）：
{rules_block}

【最近對話】：
{dialogue}

請以 JSON 回覆（不要 markdown、不要說明）：
{{"decision": "respond" | "skip" | "wait", "reason": "一句話說明"}}

三個選項的意義：
- "respond"：話題值得回，且訊息看起來說完了（或即使沒說完也值得現在回）
- "skip"：不需要回（閒聊/無實質內容）
- "wait"：訊息看起來只說了一半，語意不完整，對方很可能正在繼續打字（例如分多行發、句尾沒有標點、上下文明顯還沒結束）

如果 decision 是 respond，我之後會再把完整的對話丟給另一個模型產生回覆。
所以你只要判斷「值不值得回 / 要不要等」就好，不要寫出回覆內容。"""


def classify_burst(
    combined_text: str,
    rules: list[dict],
) -> tuple[str, str]:
    """判斷這段 burst 該如何處理。回傳 (decision, reason)。

    decision: "respond" | "skip" | "wait"
    rules 是 list_filter_rules(group_id) 的輸出；會注進 prompt 讓模型參考。
    任何失敗 → 預設不回（err on the side of quiet），reason="classifier_failed"。
    """
    if not combined_text.strip():
        return ("skip", "empty")

    if rules:
        rule_lines = []
        for r in rules:
            tag = "不要回" if r["kind"] == "skip" else "要回"
            rule_lines.append(f"- [{tag}] {r['pattern']}")
        rules_block = "\n".join(rule_lines)
    else:
        rules_block = "（目前還沒有學到的規則）"

    prompt = _CLASSIFY_PROMPT.format(
        rules_block=rules_block,
        dialogue=combined_text,
    )
    try:
        # 分類優先 light model，走獨立額度；lite 爆 quota 自動 fallback 到 main
        response = _lite_or_main(
            prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        data = json.loads(text)
        decision = str(data.get("decision", "skip")).strip().lower()
        if decision not in ("respond", "skip", "wait"):
            decision = "skip"
        reason = str(data.get("reason", "")).strip()[:200]
        return (decision, reason or "no_reason")
    except Exception as e:
        logger.warning("classify_burst failed: %s", e)
        return ("skip", "classifier_failed")


# ── Layer 2：把使用者的糾正自動抽象成一條規則 ─────────────────────────────

_RULE_GEN_PROMPT = """你正在幫一個 LINE 群組 bot 建立「過濾規則」。

以下是一次「使用者糾正 bot」的情境：
- bot 剛才主動回覆了某個訊息
- 使用者覺得 bot 不應該回，並給出糾正原因

請從這次糾正裡，抽出一條「通用規則」，讓 bot 以後遇到類似情境時不要回應。

【bot 剛才的回覆】
{bot_reply}

【使用者的糾正原因】
{user_reason}

【bot 被觸發的原始訊息（如有）】
{trigger_text}

規則要求：
1. 要「可重用」，不能只針對這一次（不要寫「今天爸爸說的」這種）
2. 要簡短（一句話，不超過 50 字）
3. 繁體中文
4. 要能用「包含這類內容就跳過」的方式描述

請以 JSON 回覆：
{{"pattern": "規則描述", "explain": "為什麼這樣抽象"}}

不要 markdown、不要加說明文字。"""


def generate_filter_rule(
    bot_reply: str,
    user_reason: str,
    trigger_text: str = "",
) -> str | None:
    """把一次糾正抽象成一條 skip 規則的 pattern 字串。失敗回 None。"""
    prompt = _RULE_GEN_PROMPT.format(
        bot_reply=bot_reply[:800],
        user_reason=user_reason[:400],
        trigger_text=(trigger_text or "(無)")[:800],
    )
    try:
        # Layer 2 規則生成走 flash（使用者 /閉嘴 才觸發，頻率極低）
        response = _client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        data = json.loads(text)
        pattern = str(data.get("pattern", "")).strip()
        return pattern or None
    except Exception as e:
        logger.warning("generate_filter_rule failed: %s", e)
        return None


# ── Layer 3：週期性自我檢討，從過去 N 天的訊息抽出候選規則 ─────────────────

_WEEKLY_REVIEW_PROMPT = """你是一個 LINE 群組 bot 的「自我檢討員」。下面是最近一段時間這個群組的
對話紀錄（只含使用者的訊息，不含 bot 自己的回覆）。

請幫 bot 找出「**值得當成新過濾規則**」的模式，讓 bot 以後更準確地決定該回或不該回。

你要觀察的重點：
1. 哪一類訊息頻繁出現、但 bot 一回就很蠢（→ 建議 skip 規則）
2. 哪一類訊息其實很需要被查證或被回應、但很容易被忽略（→ 建議 must_answer 規則）
3. 只挑你**真的有把握**的模式，不確定就不要列
4. 已經在【目前的規則】裡的就不用重複提

【目前的規則】：
{rules_block}

【最近對話】：
{dialogue}

請以 JSON 陣列回覆最多 3 條建議，格式如下（不要 markdown、不要額外說明）：
[
  {{"kind": "skip", "pattern": "規則描述（20 字內）", "reason": "為什麼建議這條（30 字內）"}},
  ...
]

如果沒有任何值得建議的，就回空陣列 []。
kind 只能是 "skip" 或 "must_answer"。"""


def weekly_review(
    dialogue_text: str,
    existing_rules: list[dict],
) -> list[dict]:
    """週期性檢討入口。回傳 [{kind, pattern, reason}, ...]，最多 3 條；失敗回 []。"""
    if not dialogue_text.strip():
        return []

    if existing_rules:
        rule_lines = []
        for r in existing_rules:
            tag = "不要回" if r["kind"] == "skip" else "要回"
            rule_lines.append(f"- [{tag}] {r['pattern']}")
        rules_block = "\n".join(rule_lines)
    else:
        rules_block = "（目前還沒有任何規則）"

    prompt = _WEEKLY_REVIEW_PROMPT.format(
        rules_block=rules_block,
        dialogue=dialogue_text,
    )
    try:
        # Layer 3 週檢討走 flash（一週 1 次，~0.14/day，佔預算 <1%）
        response = _client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        data = json.loads(text)
        if not isinstance(data, list):
            return []
        out = []
        for item in data[:3]:  # 硬上限 3 條
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind", "")).strip().lower()
            pattern = str(item.get("pattern", "")).strip()
            reason = str(item.get("reason", "")).strip()
            if kind not in ("skip", "must_answer") or not pattern:
                continue
            out.append({"kind": kind, "pattern": pattern[:80], "reason": reason[:120]})
        return out
    except Exception as e:
        logger.warning("weekly_review failed: %s", e)
        return []


# ── 人設檢討：從真實對話挑好範例 + 抓糾正 ────────────────────────────────────

_PERSONA_REVIEW_PROMPT = """你是一個「人設教練」。下面是一隻小貓咪 bot 在 LINE 群組裡最近的對話紀錄，
包含使用者的訊息和 bot 的回覆。

bot 的目標人設：
- 固定外觀是棕灰色短毛虎斑貓；說話溫柔、可愛、安靜乖巧
- 像美玉姨一樣言簡意賅，只講重要的話，不廢話
- 短句、口語，不寫作文
- 不主動插嘴閒聊，不說「我跳過」這類多餘的話

請做兩件事：

1. 【好範例】從 bot 的回覆中挑出最符合目標人設的 2~3 則，標記情境標籤
2. 【糾正紀錄】找出使用者糾正 bot 的地方（例如「不要說英文」「太正式了」「不要這樣講」），
   把糾正內容提煉成一條簡短規則

回傳 JSON（不要 markdown、不要說明）：
{{
  "examples": [
    {{"scenario": "情境標籤", "response": "bot 的原始回覆"}},
    ...
  ],
  "corrections": [
    {{"scenario": "語言", "rule": "回覆只用繁體中文，不要夾英文"}},
    ...
  ]
}}

examples 最多 3 則，corrections 最多 3 則。
如果沒挑到就留空陣列。不要自己編造，只從對話中挑。

【對話紀錄】：
{dialogue}"""


_FEEDBACK_SCAN_PROMPT = """以下是 LINE 群組在 20:00 ~ 02:00 之間收集的訊息。
bot（咪寶）在 20:00 問了「今天有哪裡可以改進的地方嗎？」

請從以下訊息中篩選出「針對 bot 表現的評語或改進建議」。
weight=2 代表推播後 1 小時內發出（回應可能性較高），weight=1 代表 1 小時後。

訊息列表：
{messages}

規則：
- 忽略與 bot 無關的訊息（閒聊、轉貼、日常對話）
- 只保留真正在評論 bot 回覆風格、語氣、內容或行為的訊息
- 若訊息模糊，用 weight 輔助判斷（weight=2 優先考慮為回覆）

請以 JSON 陣列回覆（不要 markdown）：
[
  {{"text": "原始訊息", "is_feedback": true, "summary": "這條建議的一句話摘要"}},
  ...
]
若無任何評語，回 []。"""

_IMPROVEMENT_PUSH_PROMPT = """以下是家人對 LINE bot 咪寶的評語摘要：
{feedback_list}

請根據這些評語產生：
1. 咪寶要推播給家人的回應訊息（繁體中文、溫柔可愛口吻、短句分行、不超過 200 字）
2. 咪寶要記住的改進規則（每條 30 字以內，清楚可操作）

回傳 JSON（不要 markdown）：
{{"push_message": "推播訊息", "corrections": ["規則1", "規則2", ...]}}"""


def scan_feedback_messages(messages: list[dict]) -> list[dict]:
    """用 Gemini 掃描 pending 訊息，回傳 is_feedback=True 的條目。失敗回 []。"""
    if not messages:
        return []

    msg_lines = "\n".join(f"[weight={m['weight']}] {m['text']}" for m in messages)
    prompt = _FEEDBACK_SCAN_PROMPT.format(messages=msg_lines)
    try:
        # lite 爆 quota 自動 fallback 到 main
        response = _lite_or_main(
            prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        data = json.loads(text)
        if not isinstance(data, list):
            return []
        return [
            item for item in data if isinstance(item, dict) and item.get("is_feedback")
        ]
    except Exception as e:
        logger.warning("scan_feedback_messages failed: %s", e)
        raise  # 讓 caller 判斷是否為 429，決定要不要清空 pending


def generate_improvement_push(feedback_list: list[dict]) -> dict:
    """根據評語生成推播訊息 + persona corrections。失敗回空 dict。"""
    if not feedback_list:
        return {}

    summaries = "\n".join(
        f"- {item.get('summary') or item.get('text', '')}" for item in feedback_list
    )
    prompt = _IMPROVEMENT_PUSH_PROMPT.format(feedback_list=summaries)
    try:
        response = _client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("generate_improvement_push failed: %s", e)
        raise


def persona_review(dialogue_text: str) -> dict:
    """人設檢討入口。回傳 {{"examples": [...], "corrections": [...]}}。失敗回空。"""
    if not dialogue_text.strip():
        return {"examples": [], "corrections": []}

    prompt = _PERSONA_REVIEW_PROMPT.format(dialogue=dialogue_text)
    try:
        response = _client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        text = _strip_code_fence((response.text or "").strip())
        data = json.loads(text)
        if not isinstance(data, dict):
            return {"examples": [], "corrections": []}

        examples = []
        for item in (data.get("examples") or [])[:3]:
            if not isinstance(item, dict):
                continue
            scenario = str(item.get("scenario", "")).strip()[:30]
            resp = str(item.get("response", "")).strip()[:500]
            if scenario and resp:
                examples.append({"scenario": scenario, "response": resp})

        corrections = []
        for item in (data.get("corrections") or [])[:3]:
            if not isinstance(item, dict):
                continue
            scenario = str(item.get("scenario", "")).strip()[:30]
            rule = str(item.get("rule", "")).strip()[:100]
            if rule:
                corrections.append({"scenario": scenario or "一般", "rule": rule})

        return {"examples": examples, "corrections": corrections}
    except Exception as e:
        logger.warning("persona_review failed: %s", e)
        return {"examples": [], "corrections": []}
