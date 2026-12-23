"""每日重點整理：送出時的認領、重查、排版與結算（PLAN_v3 A、B）。

main._reply 在回覆家人時呼叫 ``take``：拿到一則排好的文字就接在回覆後面送，送完用 ``settle``
記結果。這裡不叫 LINE、不叫模型，也不 import main。

開關和 job 共用 LINE_BOT_DAILY_DIGEST：只有 on（或 1）才會送；dry_run 和 off 一樣不送，
而且開關不是 on 時 ``take`` 完全不碰 DB（PLAN_v2 §3.4）。
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import date

import digest_store
import memory

logger = logging.getLogger(__name__)

MODE_ENV = "LINE_BOT_DAILY_DIGEST"
HEADER = "📌 今日重點"
CATEGORIES = {
    "schedule": "📅 行程與約定",
    "ask": "🙋 要回應或去做的事",
    "health": "🩺 健康與就醫",
    "decision": "📢 決定與警示",
}
WEEKDAYS = "一二三四五六日"
MAX_UTF16 = 4900
CLAIM_LIMIT = 40
SETTLE_ATTEMPTS = 2
ROLES = ("爸爸", "媽媽")


def mode() -> str:
    raw = os.environ.get(MODE_ENV, "").strip().lower()
    if raw in ("on", "1"):
        return "on"
    if raw == "dry_run":
        return "dry_run"
    return "off"


@dataclass
class DigestClaim:
    token: str
    item_ids: list[int]
    text: str
    settled: bool = field(default=False)
    wanted: tuple[str, str] | None = None  # 第一次要寫的送出結果


# ── 排版 ───────────────────────────────────────────────────────────────────


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


UNKNOWN_SPEAKER = "不確定是誰"
# 看不出是誰的健康條目：任一位家長暫停中就不送（Andrew 2026-12-22 D18 ①）
ANY_PARENT = "任一家長"
# LINE 收回的期限：舊說明 24 小時、新說明台灣可到 7 天；取 7 天再加一小時（事後審查反例席 I6）
UNSEND_MAX_AGE_SECONDS = 7 * 86400 + 3600


def _md(day: date) -> str:
    return f"{day.month}/{day.day}"


def _parse_day(value: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _safe_label(label: str) -> str:
    """稱呼排進括號前：去掉外層括號（避免「（（不確定是誰），…）」；事後審查正確性席 N10），
    顯示名稱裡有連結或電話就不用它（安全席 F10）。"""
    import fact_filters

    text = " ".join(str(label or "").split()).strip("（）()")
    if not text:
        return UNKNOWN_SPEAKER
    if fact_filters.LINK_RE.search(text) or fact_filters.has_contact(text) or re.search(r"\d{6,}", text):
        return UNKNOWN_SPEAKER
    return text


def format_line(item: dict) -> str:
    """一條重點：「・12/23（三） 15:00 社區大掃除（成員甲，12/22 說）」。日期與星期由程式算。"""
    when = ""
    when_day = _parse_day(item.get("when_day", ""))
    when_time = item.get("when_time", "")
    if when_day is not None:
        when = f"{_md(when_day)}（{WEEKDAYS[when_day.weekday()]}）"
        if when_time:
            when += f" {when_time}"
        when += " "
    elif when_time:
        when = f"{when_time} "
    text = item.get("text", "")
    source_org = item.get("source_org", "")
    if source_org:
        text += f"（來源：{source_org}）"
    labels = []
    for label in list(item.get("labels") or [])[:2]:
        labels.append(_safe_label(label))
    who = "、".join(labels)
    said_day = _parse_day(item.get("said_day", ""))
    said = ""
    if said_day is not None:
        said = f"，{_md(said_day)} 說"
    if who or said:
        return f"・{when}{text}（{who}{said}）".replace("（，", "（")
    return f"・{when}{text}"


def render(items: list[dict]) -> str:
    """把幾條重點排成一則文字：標題（涵蓋哪幾天）＋依類別分段。"""
    said_days = []
    for item in items:
        day = _parse_day(item.get("said_day", ""))
        if day is not None:
            said_days.append(day)
    header = HEADER
    if said_days:
        first_day = min(said_days)
        last_day = max(said_days)
        if first_day == last_day:
            header = f"{HEADER}（{_md(last_day)}）"
        else:
            header = f"{HEADER}（{_md(first_day)}–{_md(last_day)}）"
    lines = [header]
    for cat, title in CATEGORIES.items():
        cat_items = [item for item in items if item.get("cat") == cat]
        if not cat_items:
            continue
        lines.append("")
        lines.append(title)
        for item in cat_items:
            lines.append(format_line(item))
    return "\n".join(lines)


def fit(items: list[dict], max_utf16: int = MAX_UTF16) -> tuple[list[dict], list[dict]]:
    """照順序放，排成一則超過上限就停；回傳（放得下的, 放不下的）。"""
    kept: list[dict] = []
    for index, item in enumerate(items):
        candidate = kept + [item]
        if utf16_len(render(candidate)) > max_utf16:
            return kept, items[index:]
        kept = candidate
    return kept, []


# ── 送出前重查 ─────────────────────────────────────────────────────────────

# 收回的訊息和條目共用這麼多比例的雙字詞，就當作條目講的是那則（計畫第 2 輪 P1）
UNSENT_OVERLAP_RATIO = 0.4
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def bigrams(text: str) -> set[str]:
    grams: set[str] = set()
    for run in _CJK_RE.findall(text or ""):
        for index in range(len(run) - 1):
            grams.add(run[index:index + 2])
    return grams


def paused_roles(group_id: str) -> set[str] | None:
    """目前暫停中的家長角色；讀不到回 None（呼叫端把和家長有關的條目留在待送，不送也不丟）。"""
    try:
        import parent_health_db

        states = parent_health_db.consent_states(group_id)
    except Exception as exc:
        logger.warning("digest: health consent unreadable error_type=%s", type(exc).__name__)
        return None
    paused = set()
    for role, state in states.items():
        if state.get("status") == "paused":
            paused.add(role)
    return paused


def _touched_by_later_unsent(group_id: str, item: dict, unsent: dict[str, int], cache: dict | None = None) -> bool:
    """條目產生之後才收回的訊息，如果是那次整理收進去的、而且內容和條目重疊，就當作條目講的是它。

    模型可能沒把真正的出處列進 src（例：甲說要動手術、乙說載他去，src 只填乙）。
    收回的那則讀不到內容（已汰舊，或 bot 斷線時沒收到）：只有那次整理的窗可能含有它（收回期限內）
    才當作有關，寧可不送；窗比收回期限還早的不受影響（事後審查反例席 I6、正確性席 N1）。
    ``cache``：同一次重查裡每則收回的訊息只讀一次 DB（待送多時會拖慢回覆；QA 2026-12-23 N5）。
    """
    if cache is None:
        cache = {}
    item_created = int(item.get("created_at") or 0)
    window = None
    item_grams = bigrams(item.get("text", ""))
    for message_id, unsent_at in unsent.items():
        if unsent_at < item_created:
            continue  # 整理之前就收回的，整理時已經排除
        if window is None:
            window_key = ("window", item.get("run_day", ""))
            if window_key not in cache:
                cache[window_key] = digest_store.run_window(group_id, item.get("run_day", ""))
            window = cache[window_key]
            if window is None:
                return True
        record_key = ("record", message_id)
        if record_key not in cache:
            cache[record_key] = memory.get_raw_message_record(group_id, message_id)
        record = cache[record_key]
        if record is None:
            if window[1] <= unsent_at - UNSEND_MAX_AGE_SECONDS:
                continue
            logger.info("digest: unsent message not stored, withholding item from that window")
            return True
        created_at = int(record.get("created_at") or 0)
        if not (window[0] <= created_at < window[1]):
            continue
        if not item_grams:
            continue
        shared = item_grams & bigrams(record.get("text", ""))
        if len(shared) / len(item_grams) >= UNSENT_OVERLAP_RATIO:
            return True
    return False


def _recheck(group_id: str, items: list[dict]) -> list[dict]:
    """還沒認領前逐條重查：收回的拿掉、暫停家長的拿掉、單條過不了送出前檢查的拿掉。

    只改還在 pending 的列（close_pending），所以和別的回覆同時重查也不會互相覆蓋。
    """
    unsent = digest_store.unsent_records(group_id)
    paused = paused_roles(group_id)
    kept = []
    cache: dict = {}
    for item in items:
        ids = list(item.get("src_ids") or []) + list(item.get("quoted_ids") or [])
        source_unsent = False
        for message_id in ids:
            if message_id in unsent:
                source_unsent = True
        if source_unsent or _touched_by_later_unsent(group_id, item, unsent, cache):
            digest_store.close_pending(item["id"], digest_store.WITHDRAWN, "source_unsent")
            continue
        roles = set(item.get("parent_roles") or [])
        if roles:
            # 只有和家長健康有關的條目才會記角色（job 決定）；暫停中就不送，讀不到就先留著
            if paused is None:
                continue
            if roles & paused or (ANY_PARENT in roles and paused):
                digest_store.close_pending(item["id"], digest_store.WITHDRAWN, "health_paused")
                continue
        if not _outbound_ok(render([item])):
            digest_store.close_pending(item["id"], digest_store.REJECTED, "outbound_check")
            continue
        kept.append(item)
    return kept


def _outbound_ok(text: str) -> bool:
    import output_validator
    import reply_policy

    if reply_policy.has_printed_silence(text):
        return False
    if reply_policy.is_printed_placeholder(text):
        return False
    return bool(output_validator.validate_outbound_text(text).ok)


# ── 認領與結算 ─────────────────────────────────────────────────────────────


def take(group_id: str, *, max_utf16: int = MAX_UTF16) -> DigestClaim | None:
    """選出這次要送的條目、重查、排成一則，再一次認領；沒有可送的回 None。開關不是 on 時不碰 DB。

    先唯讀選、再只認領選中的那幾條（全部認領到才算）：同一秒兩則留言只有一邊帶得到重點，
    中途出錯也不會有條目卡在 sending（計畫第 2 輪 P13）。
    回傳的 claim 一定要交給 ``settle``，否則 15 分鐘後轉 uncertain、永遠不送。
    """
    if mode() != "on" or not group_id:
        return None
    digest_store.fence_stale_sending(group_id)
    for _attempt in range(2):
        if not digest_store.has_pending(group_id):
            return None
        before = _withhold_state(group_id)
        claim = _take_once(group_id, max_utf16)
        if claim is None:
            return None
        try:
            unchanged = _withhold_state(group_id) == before
        except Exception as exc:
            # 讀不到就不知道有沒有人剛收回：放回去，下一則回覆再送（QA 第 2 輪 N3）
            logger.error("digest: withhold state unreadable error_type=%s", type(exc).__name__)
            settle(claim, "pending")
            return None
        if unchanged:
            return claim
        # 選好到認領之間有人收回訊息或暫停：放回去重選一次（QA 2026-12-23 N6）
        settle(claim, "pending")
    return None


def _withhold_state(group_id: str):
    """決定「不能送」的兩件事：收回紀錄與暫停中的家長。"""
    return digest_store.unsent_records(group_id), paused_roles(group_id)


def _take_once(group_id: str, max_utf16: int) -> DigestClaim | None:
    # 全部待送都重查，湊滿 CLAIM_LIMIT 條可送的為止：重查留下的（例如家長狀態讀不到）不能擋住後面的（事後審查 N2）
    kept = []
    for item in _recheck(group_id, digest_store.preview_pending(group_id)):
        kept.append(item)
        if len(kept) >= CLAIM_LIMIT:
            break
    fitted, _overflow = fit(kept, max_utf16)
    if not fitted:
        return None
    text = render(fitted)
    # 合起來過不了送出前檢查：從最後一條開始少一條再試。只剩一條還不過（單條排版時過、合起來的標頭不過這類），
    # 那條標成 rejected，保證下次會往前走，不會每次都選同一批卡住（事後審查 I5、N2）。
    while not _outbound_ok(text):
        logger.warning("digest: combined digest failed outbound check items=%d", len(fitted))
        if len(fitted) == 1:
            digest_store.close_pending(fitted[0]["id"], digest_store.REJECTED, "outbound_check_combined")
            return None
        fitted = fitted[:-1]
        text = render(fitted)
    ids = [item["id"] for item in fitted]
    token = uuid.uuid4().hex
    if not digest_store.claim_ids(group_id, ids, token):
        logger.info("digest: items taken by another reply, skipping this time")
        return None
    logger.info("digest: claimed items=%d", len(ids))
    return DigestClaim(token=token, item_ids=ids, text=text)


def settle(claim: DigestClaim | None, outcome: str, reason: str = "") -> None:
    """記送出結果：sent、pending（確定沒送出）、uncertain、fenced、rejected。重複呼叫只算第一次。"""
    if claim is None or claim.settled:
        return
    if claim.wanted is None:
        # 第一次說的結果才算；寫不進 DB 時，之後再呼叫還是寫這個結果
        claim.wanted = (outcome, reason)
    outcome, reason = claim.wanted
    for attempt in range(SETTLE_ATTEMPTS):
        try:
            for item_id in claim.item_ids:
                digest_store.settle_item(item_id, claim.token, outcome, reason)
            break
        except sqlite3.OperationalError:
            # DB 鎖住：寫成功才算結算完，不然「確定沒送出」的會卡住、15 分鐘後永遠不送（QA 2026-12-23 N7）
            if attempt == SETTLE_ATTEMPTS - 1:
                logger.error("digest: settle not written items=%d outcome=%s", len(claim.item_ids), outcome)
                return
            time.sleep(0.2)
    claim.settled = True
    logger.info("digest: settled items=%d outcome=%s", len(claim.item_ids), outcome)
