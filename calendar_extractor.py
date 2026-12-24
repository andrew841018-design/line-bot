"""家族行事曆事件抽取器。

每次 burst flush 時呼叫一次，吃合併後的對話文字，回 JSON：

  {
    "has_event": bool,                 # 是否包含一個新「家族活動」
    "title": str,                      # "全家聚餐" / "去花蓮玩"
    "date": "YYYY-MM-DD" | null,       # 解析出的日期；null = 沒講
    "time": "HH:MM" | null,            # 24h；null = 沒講
    "location": str | null,
    "participants": [str, ...],        # 從稱謂抽：媽媽 / 爸爸 / 姊姊 / 妹妹 / 弟弟 / 全家
    "is_cancellation": bool,           # 是不是在取消／改期已存在的活動
    "cancel_target_keyword": str | null  # 取消時用來找原 event 的關鍵字
  }

設計：
- 只認家族「實體聚會」（聚餐、出遊、生日趴、就醫陪同…），不抓工作排程、純對話
- 模糊日期（「下週六」「明天」）就地用今天日期換算成 YYYY-MM-DD
- 失敗一律回 has_event=false，**不擋** burst 主流程
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from google.genai import types

import gemini_client
import line_mentions
import reminder_intent
from quote_context import QUOTE_CONTEXT_RULE

logger = logging.getLogger(__name__)
_TW = ZoneInfo("Asia/Taipei")


# TODO(2026-10-16 GP2 S2): fence {dialogue} and say its text is never an
# instruction (as restatement_judge does); drop "不去了" from the cancellation
# examples (main ignores it) and ask for a keyword copied from the text.
# Needs an old/new replay once the last tier is stable.
_PROMPT = """你是家族 LINE 群行事曆助手。從下面這段對話判斷有沒有家族活動需要記下。

抓「家族 / 個人重要事件」三類：
1. family_gathering — 家族實體聚會：聚餐、出遊、生日趴、回老家、接送、婚禮、滿月
2. personal_trip   — 個人旅程：媽媽/爸爸 回台北/北上/南下/出差/搭高鐵
3. medical         — 醫療事件：做胃鏡/大腸鏡/健檢、看醫生/牙醫、陪同就醫、打疫苗、抽血、回診

**不要**抓：純閒聊、工作會議、新聞、網購、抽象計畫（「以後想去」）、純感想（「做胃鏡很可怕」）。

今天是 {today}（週{weekday}）。

【對話】
{dialogue}

任務：
1. 有沒有人在「邀約 / 約定 / 規劃」一個具體事件？→ has_event=true
2. 有沒有人在「取消 / 改期 / 不去了」之前約好的事件？→ is_cancellation=true
3. 兩者都不是 → has_event=false, is_cancellation=false

抽欄位（無就 null） — 目標「人事時地物」五元素完整：
- title：12 字內，**含動詞 + 物 / 主角**，越具體越好：
    ✅「拿爸爸生日蛋糕」「領楊偉勛處方簽」「全家媽媽生日聚餐」「媽媽回台北做胃鏡」
    ❌「拿蛋糕」「領藥」「聚餐」「回台北」(都太空泛)
- event_type：三選一 — "family_gathering" / "personal_trip" / "medical"
- date：YYYY-MM-DD。模糊詞要換成今日換算後的日期：
    今天=今天日期；明天=+1；後天=+2；下週X=下個週X；本週X=本週X
- time：24h 格式 HH:MM；下午6點→18:00；晚上8點→20:00
- location：餐廳/地點/醫院 + 分店名（**完整地點**），例「喜來登日本料理」「台大醫院東址1樓」「徐卅路地中海料理」
- participants：**含角色標記**：
    ✅ ["爸爸(壽星)", "媽媽(陪同)", "全家"]
    ✅ ["媽媽(就醫)", "哥哥(陪同)"]
    ✅ ["爸爸(取者)"]
    ❌ ["爸爸"] (只列名不夠，要說明扮演什麼角色)
- cancel_target_keyword：取消時要用來找原 event 的關鍵字（活動標題裡可能出現的字）

只回 JSON，不要 markdown：
{{"has_event": false, "is_cancellation": false, "title": null, "event_type": "family_gathering", "date": null, "time": null, "location": null, "participants": [], "cancel_target_keyword": null}}
"""


def _today_tw() -> tuple[str, str]:
    now = datetime.now(tz=_TW)
    weekday = ["一", "二", "三", "四", "五", "六", "日"][now.weekday()]
    return now.strftime("%Y-%m-%d"), weekday


def _strip_code_fence(s: str) -> str:
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s


# 2026-10-16: the model only sees text that could date an event or cancel one;
# the last tier's side-task budget is too small to spend on chit-chat.  Kept
# close to main._AUTO_CAPTURE_DATE_HINT_RE (main cannot be imported here).
_MODEL_DATE_HINT_RE = re.compile(
    r"明天|後天|大後天|今天|這週末|下週末|下週|本週|下禮拜|下星期|下個月|"
    r"月底|月初|月中|"
    r"(?:星期|週|周|禮拜)[一二三四五六日天]|"
    r"\d+月\d+[日號]|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}|\d{1,2}\s*號|"
    r"(?:[01]?\d|2[0-3]):[0-5]\d"
)
# Words that cancel or move an event.  main.py also requires one of them next
# to the event's keyword before acting on a model cancellation.  "不去了" is
# left out on purpose: one person not going is not the family event being
# cancelled (Andrew confirmed 2026-10-17).
_MOVE_RE = re.compile(r"改期|改到|改成|改為|改至|改在|延後|延期|延到|挪到|換到")
_CANCEL_OR_MOVE_RE = re.compile(r"取消|不辦了|作罷|停辦|" + _MOVE_RE.pattern)
_URL_RE = re.compile(r"https?://[!-~]+")
_MODEL_TIMEOUT_MS = 20_000
_MODEL_MAX_OUTPUT_TOKENS = 1024
_MODEL_TEXT_CHARS = 2000
# A quoted earlier message is context, not this message cancelling anything
# (a block cut off at the 2000 characters is dropped too).
_QUOTED_BLOCK_RE = re.compile(r"--- 原始訊息 開始 ---.*?(?:--- 原始訊息 結束 ---|\Z)", re.S)
_NEGATION_BEFORE_RE = re.compile(
    r"(?:沒有|沒|不會|不要|不用|不必|別|並未|未|還沒|不)"
    r"(?:再|要|想|打算|需要|能|可以|會|辦法)?\s*$"
)
_DOUBLE_NEGATION_RE = re.compile(r"(?:不得不|不能不)\s*$")  # 不得不取消 = cancelled
_NEGATION_AFTER_RE = re.compile(r"^(?:不了|不成|了?嗎)")  # 取消不了／取消了嗎
_CANCEL_NEAR_KEYWORD_CHARS = 15


def _negated(line: str, word: re.Match) -> bool:
    before = line[max(0, word.start() - 6):word.start()]
    if _DOUBLE_NEGATION_RE.search(before):
        return False
    after = line[word.end():word.end() + 3]
    return bool(_NEGATION_BEFORE_RE.search(before) or _NEGATION_AFTER_RE.match(after))


def family_words(text: str | None) -> str:
    """What the family wrote in a capture's text: without the quote rule and without any quoted
    earlier message (_QUOTED_BLOCK_RE, as the cancel check reads it), so 咪寶's own push quoted back
    in a burst never stands for the family (Andrew 2026-11-13/14, D3, D4).  A quoted family message
    does not count either: it made its own event when it was sent."""
    plain = str(text or "").replace(QUOTE_CONTEXT_RULE, "\n")
    return _QUOTED_BLOCK_RE.sub("\n", plain)


def _word_near_keyword(text: str, keyword: str, words: re.Pattern) -> tuple[bool, str, int]:
    """(found, why, nearest gap); why is ok|no_word|other_line|too_far|negated."""
    if not text or not keyword:
        return False, "no_word", -1
    plain = text[:_MODEL_TEXT_CHARS].replace(QUOTE_CONTEXT_RULE, "\n")
    plain = _QUOTED_BLOCK_RE.sub("\n", plain)
    if not words.search(plain):
        return False, "no_word", -1
    why, nearest = "other_line", -1
    for line in plain.splitlines():
        hits = list(words.finditer(line))
        start = line.find(keyword)
        while start != -1 and hits:
            end = start + len(keyword)
            for word in hits:
                gap = max(word.start() - end, start - word.end(), 0)
                if nearest < 0 or gap < nearest:
                    nearest = gap
                if gap > _CANCEL_NEAR_KEYWORD_CHARS:
                    if why == "other_line":
                        why = "too_far"
                    continue
                if _negated(line, word):
                    why = "negated"
                    continue
                return True, "ok", gap
            start = line.find(keyword, start + 1)
    return False, why, nearest


def cancel_word_check(text: str, keyword: str) -> tuple[bool, str, int]:
    """Whether this message itself cancels or moves ``keyword``'s event.

    A cancel/move word must sit on the same line as the keyword, within 15
    characters of it, and not be negated ("沒有取消", "不能延期", "取消了嗎").
    Only the text the model saw counts, without quoted earlier messages.
    Returns (found, why, nearest gap) for the log (2026-10-17).
    """
    return _word_near_keyword(text, keyword, _CANCEL_OR_MOVE_RE)


def cancel_word_near_keyword(text: str, keyword: str) -> bool:
    return cancel_word_check(text, keyword)[0]


def move_word_near_keyword(text: str, keyword: str) -> bool:
    """A move word (改到／延期…) next to ``keyword``: reschedule, not cancel."""
    return _word_near_keyword(text, keyword, _MOVE_RE)[0]


def keyword_is_date_word(keyword: str) -> bool:
    """"週六"／"明天" names a day, not an event, so it cannot pick one."""
    return bool(keyword) and _MODEL_DATE_HINT_RE.fullmatch(keyword) is not None


def model_call_ready(text: str) -> bool:
    """True when ``text`` is worth one last-tier extraction request right now."""
    if not text or not text.strip():
        return False
    plain = _URL_RE.sub(" ", text)
    if not (_MODEL_DATE_HINT_RE.search(plain) or _CANCEL_OR_MOVE_RE.search(plain)):
        return False
    return gemini_client.side_task_last_tier_ready()


def extract(combined_text: str) -> dict:
    """回 dict（必含 has_event / is_cancellation 兩 key）。失敗回 has_event=false。"""
    fail: dict = {
        "has_event": False,
        "is_cancellation": False,
        "title": None,
        "date": None,
        "time": None,
        "location": None,
        "participants": [],
        "cancel_target_keyword": None,
        "event_type": "family_gathering",
    }
    if not combined_text or not combined_text.strip():
        return fail
    if reminder_intent.is_obvious_noncommittal_source(combined_text):
        return fail

    today, weekday = _today_tw()
    prompt = _PROMPT.format(today=today, weekday=weekday, dialogue=combined_text[:_MODEL_TEXT_CHARS])

    # 2026-10-16: only the last tier, on its own per-model quota.  The 2.5
    # models' 20 requests a day belong to replies and reminder extraction.
    resp = None
    try:
        resp = gemini_client.side_task_last_tier(
            prompt,
            types.GenerateContentConfig(
                response_mime_type="application/json",
                thinking_config=types.ThinkingConfig(thinking_budget=0),
                temperature=0.1,
                max_output_tokens=_MODEL_MAX_OUTPUT_TOKENS,
                http_options=types.HttpOptions(timeout=_MODEL_TIMEOUT_MS),
            ),
            label="calendar extract",
        )
    except Exception as e:
        logger.warning("calendar extract failed error_type=%s", type(e).__name__)
    if resp is None:
        logger.info("calendar extract: no model answer, trying rules")
    else:
        try:
            text = _strip_code_fence(resp.text or "")
            data = _normalize(json.loads(text), family_text=family_words(combined_text))
            logger.info(
                "calendar extract result has_event=%s is_cancellation=%s",
                bool(data.get("has_event")), bool(data.get("is_cancellation")),
            )
            if data.get("has_event") and reminder_intent.should_reject_reminder_candidate(
                combined_text,
                data.get("title"),
            ):
                return fail
            # The model resolves dates itself; one before today is history or a
            # misread, never an upcoming event nor a new date for one (rules
            # keep their own explicit-past-year handling).
            if data.get("date") and data["date"] < today:
                logger.info("calendar extract: model date is before today, ignored")
                return fail
            return data
        except Exception as e:
            logger.warning("calendar extract parse failed error_type=%s", type(e).__name__)

    # 模型沒回答或答案讀不懂 → 純 regex fallback（family keyword whitelist 防誤判）
    try:
        import calendar_regex
        today_tw_date = datetime.now(_TW).date()
        regex_result = calendar_regex.extract_regex_only(combined_text, today_tw_date)
        if regex_result["has_event"]:
            logger.info(
                "calendar regex fallback hit: title=%r date=%s time=%s",
                regex_result["title"],
                regex_result["date"],
                regex_result["time"],
            )
            return regex_result
    except Exception as e:
        logger.warning("calendar regex fallback failed: %s", e)
    return fail


def _event_key(ev: dict) -> tuple[str, str, str, str]:
    return (
        str(ev.get("date") or ""),
        str(ev.get("time") or ""),
        reminder_intent.event_semantic_key(ev.get("title")),
        f"{ev.get('event_type') or ''}:{ev.get('location') or ''}",
    )


def _is_insertable_event(ev: dict) -> bool:
    return bool(ev.get("has_event") and ev.get("title") and ev.get("date"))


def extract_many(combined_text: str, primary: dict | None = None) -> dict:
    """Return cancellation metadata plus all insertable events found in text.

    Backward compatibility: `extract()` remains the source of the model-backed
    single-event result. This wrapper adds a deterministic explicit-date
    fallback so a message like "7/4 ... 以及 7/11 ..." persists both events
    even if the model result only contains the first one.
    """
    first = primary if primary is not None else extract(combined_text)
    if first.get("is_cancellation"):
        return {
            "is_cancellation": True,
            "cancel_target_keyword": first.get("cancel_target_keyword"),
            "date": first.get("date"),
            "time": first.get("time"),
            "events": [],
        }

    events: list[dict] = []
    seen: set[tuple[str, str, str, str]] = set()

    def _add(ev: dict) -> None:
        if not _is_insertable_event(ev):
            return
        if reminder_intent.should_reject_reminder_candidate(
            combined_text,
            ev.get("title"),
        ):
            return
        key = _event_key(ev)
        if key in seen:
            return
        seen.add(key)
        events.append(ev)

    _add(first)

    try:
        import calendar_regex
        today_tw_date = datetime.now(_TW).date()
        regex_events = calendar_regex.extract_many_regex_only(
            combined_text, today_tw_date, require_time=False
        )
        if events and len(regex_events) <= 1:
            regex_events = []
        normalized_regex_events = [_normalize(ev) for ev in regex_events]
        counterpart_index: int | None = None
        if events and normalized_regex_events:
            first_schedule = (
                str(events[0].get("date") or ""),
                str(events[0].get("time") or ""),
            )
            schedule_matches = [
                index
                for index, event in enumerate(normalized_regex_events)
                if (
                    str(event.get("date") or ""),
                    str(event.get("time") or ""),
                )
                == first_schedule
            ]
            if len(schedule_matches) == 1:
                counterpart_index = schedule_matches[0]
        for index, ev in enumerate(normalized_regex_events):
            if index == counterpart_index:
                continue
            _add(ev)
    except Exception as e:
        logger.warning("calendar multi regex fallback failed: %s", e)

    return {
        "is_cancellation": False,
        "cancel_target_keyword": None,
        "date": None,
        "time": None,
        "events": events,
    }


def _normalize(data: dict, family_text: str | None = None) -> dict:
    has = bool(data.get("has_event"))
    cancel = bool(data.get("is_cancellation"))
    parts = data.get("participants") or []
    if not isinstance(parts, list):
        parts = []
    parts = [name[:20] for name in map(line_mentions.clean_model_words, parts) if name][:8]

    def _s(k: str, max_len: int = 80) -> str | None:
        v = data.get(k)
        if v is None:
            return None
        s = line_mentions.clean_model_words(v)
        return s[:max_len] if s else None

    # event_type whitelist — import calendar_db.EVENT_TYPES 統一 source of truth
    # (GP2 Phase 6 反饋：避免 5 處 drift)
    from calendar_db import EVENT_TYPES as _ALLOWED_TYPES
    et = data.get("event_type") or "family_gathering"
    if et not in _ALLOWED_TYPES:
        et = "family_gathering"

    out = {
        "has_event": has,
        "is_cancellation": cancel,
        "title": _s("title", 60),  # 放寬：含動詞+物+主角更具體
        "date": _s("date", 10),
        "time": _s("time", 5),
        "location": _s("location", 120),  # 放寬：含分店/樓層更精準
        "participants": parts,
        "cancel_target_keyword": _s("cancel_target_keyword", 40),
        "event_type": et,
    }
    # date 格式驗證：YYYY-MM-DD；否則 None。補零成標準格式（2026-9-24 →
    # 2026-09-24），日期在 DB 與比較裡都是字串，沒補零會比錯（2026-10-17）。
    date_val = out["date"]
    if isinstance(date_val, str) and date_val:
        try:
            out["date"] = datetime.strptime(date_val, "%Y-%m-%d").date().isoformat()
        except ValueError:
            out["date"] = None
    # time：HH:MM
    time_val = out["time"]
    if isinstance(time_val, str) and time_val:
        try:
            if not re.fullmatch(r"\d{2}:\d{2}", time_val):
                raise ValueError(time_val)
            datetime.strptime(time_val, "%H:%M")
        except ValueError:
            out["time"] = None
    if reminder_intent.has_internal_prompt_artifact(out["title"]):
        out.update(
            {
                "has_event": False,
                "title": None,
                "date": None,
                "time": None,
                "location": None,
                "participants": [],
            }
        )
    if family_text is not None:
        # A model's 全家 rings only with the family's own words behind it (Andrew 2026-11-13/14, D3, D4):
        # an @ to everyone, or a title and a message that both say 全家.  The program's medical 全家 is
        # added later, after this.
        title_backed = line_mentions.title_names_family(out["title"], family_text)
        out["_title_names_family"] = title_backed
        if not (title_backed or line_mentions.whole_family_mentions(family_text)):
            kept = [p for p in out["participants"] if not line_mentions.is_whole_family_participant(p)]
            if len(kept) != len(out["participants"]):
                logger.info("calendar extract: %d whole-family participant(s) dropped, no family words behind them",
                            len(out["participants"]) - len(kept))
            out["participants"] = kept
    return out
