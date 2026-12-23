"""每日重點整理的資料表（2026-12-22，Andrew：「我只要截取重要資訊」）。

三張表，都在 line_bot.db，用 memory 的連線與鎖：

* ``digest_runs``：每天一列。job 先插入這列（插不進去＝今天跑過了）才叫模型，
  所以同一天重跑、補跑只會整理一次。條目和「這次成功」在同一個交易寫入（PLAN_v3 E）。
* ``digest_items``：**一條重點一列**（PLAN_v3 A）。等下一則家人留言的回覆帶出去；
  送出時才排版，所以收回或暫停時可以只拿掉那一條。
* ``digest_unsent``：家人收回的訊息 id；整理與送出前都要排除。

條目狀態：pending → sending → sent，或回到 pending（確定沒送出），或 uncertain（LINE 可能收到
也可能沒有：不再送，避免群組看到兩次）、fenced（LINE 點名拒收）、rejected（送出前的檢查沒過）、
withdrawn（來源被收回、家長暫停等，送出前重查拿掉）。
sending 永遠不靠時間回收：卡住的一律轉 uncertain（同 reply 送的提醒認領規則）。

log 只記 id、數量與狀態，不記文字。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Iterable

import memory

logger = logging.getLogger(__name__)

PENDING = "pending"
SENDING = "sending"
SENT = "sent"
UNCERTAIN = "uncertain"
FENCED = "fenced"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
ITEM_STATES = (PENDING, SENDING, SENT, UNCERTAIN, FENCED, REJECTED, WITHDRAWN)

RUN_CLAIMED = "claimed"
RUN_PRODUCED = "produced"
RUN_NONE = "none"
RUN_FAILED = "failed"

# 送出中卡這麼久還沒結算，就當成結果不明（uncertain），不再送。
STALE_SENDING_SECONDS = 15 * 60
# job 被殺時執行紀錄會停在 claimed；超過這麼久就轉 failed（下次可重跑，並計入告警）。
STALE_RUN_SECONDS = 3600
# 結算完的列留 30 天，執行紀錄與收回紀錄留 90 天。
KEEP_SETTLED_SECONDS = 30 * 86400
KEEP_RUNS_SECONDS = 90 * 86400

_ITEM_FIELDS = (
    "cat", "text", "when_day", "when_time", "said_day",
    "labels", "src_ids", "quoted_ids", "parent_roles", "source_org",
)
_JSON_FIELDS = ("labels", "src_ids", "quoted_ids", "parent_roles")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS digest_runs (
    group_id      TEXT NOT NULL,
    run_day       TEXT NOT NULL,
    window_start  INTEGER NOT NULL,
    window_end    INTEGER NOT NULL,
    state         TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',
    n_items       INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    PRIMARY KEY (group_id, run_day)
);
CREATE TABLE IF NOT EXISTS digest_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id      TEXT NOT NULL,
    run_day       TEXT NOT NULL,
    cat           TEXT NOT NULL,
    text          TEXT NOT NULL,
    when_day      TEXT NOT NULL DEFAULT '',
    when_time     TEXT NOT NULL DEFAULT '',
    said_day      TEXT NOT NULL DEFAULT '',
    labels        TEXT NOT NULL DEFAULT '[]',
    src_ids       TEXT NOT NULL DEFAULT '[]',
    quoted_ids    TEXT NOT NULL DEFAULT '[]',
    parent_roles  TEXT NOT NULL DEFAULT '[]',
    source_org    TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL,
    claim_token   TEXT,
    claimed_at    INTEGER,
    sent_at       INTEGER,
    reason        TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_digest_items_state
    ON digest_items(group_id, state, run_day, id);
CREATE TABLE IF NOT EXISTS digest_meta (
    group_id         TEXT PRIMARY KEY,
    recording_since  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS digest_unsent (
    group_id    TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    unsent_at   INTEGER NOT NULL,
    PRIMARY KEY (group_id, message_id)
);
CREATE TABLE IF NOT EXISTS digest_late (
    group_id    TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    said_at     INTEGER NOT NULL,
    PRIMARY KEY (group_id, message_id)
);
"""
# raw_messages.created_at 是 bot 寫入的時間。bot 斷線時 LINE 會晚一點重送，寫入時間可能已經跨到隔天，
# 「明天」就會差一天。晚到超過 LATE_AFTER_S 的訊息，另外記下 LINE 事件上的說話時間（修完再審第 1 輪 CO-N4）。
LATE_AFTER_S = 60

# 已經建過表的 DB 路徑（測試會換 DB，所以按路徑記，不用單一旗標）。
_schema_ready_path = None


def ensure_schema() -> None:
    """建表（已存在就不動）。每個 DB 路徑第一次用到時跑一次。"""
    global _schema_ready_path
    current_path = str(memory._DB_PATH)
    if _schema_ready_path == current_path:
        return
    with memory._lock, memory._conn() as c:
        c.executescript(_SCHEMA)
        # 第一次建表的時間＝開始記收回的時間（main 啟動時就建表，不管開關；計畫第 2 輪 P10）
        c.execute(
            "INSERT OR IGNORE INTO digest_meta(group_id, recording_since) VALUES ('*', ?)",
            (int(time.time()),),
        )
    _schema_ready_path = current_path


def schema_ready() -> bool:
    """四張表和開始記收回的時間都在（唯讀檢查，不建表）。job 的 dry_run 與 off 用它，不在正式 DB 建表
    （只有 bot 啟動時建表、寫 recording_since；事後審查安全席 F6）。"""
    try:
        with memory._lock, memory._conn() as c:
            names = {
                row[0]
                for row in c.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN "
                    "('digest_runs', 'digest_items', 'digest_meta', 'digest_unsent', 'digest_late')"
                )
            }
            if len(names) != 5:
                return False
            row = c.execute("SELECT recording_since FROM digest_meta WHERE group_id = '*'").fetchone()
    except Exception:
        return False
    return row is not None


def init_db() -> None:
    """給 conftest 用：換 DB 後重新建表。"""
    global _schema_ready_path
    _schema_ready_path = None
    ensure_schema()


# ── 執行紀錄 ─────────────────────────────────────────────────────────────


def last_window_end(group_id: str) -> int | None:
    """上次整理成功（有產出或確定沒重點）的截止時間；從沒成功過回 None。

    失敗（模型都不能用、被殺）的那次不算，下次會從更早的地方接著收。
    """
    ensure_schema()
    with memory._lock, memory._conn() as c:
        row = c.execute(
            "SELECT MAX(window_end) FROM digest_runs "
            "WHERE group_id = ? AND state IN (?, ?)",
            (group_id, RUN_PRODUCED, RUN_NONE),
        ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def first_window_start(group_id: str) -> int | None:
    """從沒成功過時，最早那次執行要從哪裡開始收；沒跑過回 None（QA 2026-12-23 I2）。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        row = c.execute(
            "SELECT MIN(window_start) FROM digest_runs WHERE group_id = ?", (group_id,)
        ).fetchone()
    if row is None or row[0] is None:
        return None
    return int(row[0])


def listed_source_ids(group_id: str) -> set[str]:
    """已經列成條目的訊息 id（不管送出沒有）。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        rows = c.execute("SELECT src_ids FROM digest_items WHERE group_id = ?", (group_id,)).fetchall()
    found: set[str] = set()
    for (value,) in rows:
        found.update(str(message_id) for message_id in json.loads(value or "[]"))
    return found


def fail_future_runs(group_id: str, end: int) -> int:
    """截止時間比現在晚一小時以上的執行紀錄（時鐘曾跳到未來）不算成功，不然到那天之前都收不到訊息。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        cursor = c.execute(
            "UPDATE digest_runs SET state = ? WHERE group_id = ? AND window_end > ? AND state <> ?",
            (RUN_FAILED, group_id, end + 3600, RUN_FAILED),
        )
        changed = cursor.rowcount
    if changed:
        logger.warning("digest: %d run(s) dated in the future marked failed", changed)
    return changed


def fail_stale_runs(group_id: str, now: float | None = None) -> int:
    """停在 claimed 超過一小時的執行紀錄（job 被殺）轉 failed。回傳轉了幾列。"""
    ensure_schema()
    if now is None:
        now = time.time()
    cutoff = int(now) - STALE_RUN_SECONDS
    with memory._lock, memory._conn() as c:
        cursor = c.execute(
            "UPDATE digest_runs SET state = ? WHERE group_id = ? AND state = ? AND created_at < ?",
            (RUN_FAILED, group_id, RUN_CLAIMED, cutoff),
        )
        changed = cursor.rowcount
    if changed:
        logger.warning("digest: %d stale claimed run(s) marked failed", changed)
    return changed


def claim_run(
    group_id: str, run_day: str, window_start: int, window_end: int, now: float | None = None
) -> bool:
    """插入今天的執行紀錄；已經有了（今天跑過或正在跑）回 False。

    失敗的那天可以再跑：先把 failed 的那列刪掉再插。
    """
    ensure_schema()
    if now is None:
        now = time.time()
    with memory._lock, memory._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute(
                "DELETE FROM digest_runs WHERE group_id = ? AND run_day = ? AND state = ?",
                (group_id, run_day, RUN_FAILED),
            )
            cursor = c.execute(
                "INSERT OR IGNORE INTO digest_runs"
                "(group_id, run_day, window_start, window_end, state, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (group_id, run_day, window_start, window_end, RUN_CLAIMED, int(now)),
            )
            inserted = cursor.rowcount == 1
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return inserted


def fail_run(group_id: str, run_day: str) -> None:
    ensure_schema()
    with memory._lock, memory._conn() as c:
        c.execute(
            "UPDATE digest_runs SET state = ? WHERE group_id = ? AND run_day = ? AND state = ?",
            (RUN_FAILED, group_id, run_day, RUN_CLAIMED),
        )


def commit_run(
    group_id: str,
    run_day: str,
    items: Iterable[dict],
    *,
    model: str,
    now: float | None = None,
    _before_commit=None,
) -> int:
    """在同一個交易裡：寫入這次的條目、把執行紀錄改成 produced（有條目）或 none（沒有）。

    寫到一半出錯（或程序被殺）就整個不算：沒有條目、窗不前進，下次重收。
    每個 item 是 dict，鍵見 _ITEM_FIELDS；state 只能是 pending、rejected 或 withdrawn（整理時家長暫停中）。
    ``_before_commit`` 只給測試注入例外用。回傳寫了幾列。
    """
    ensure_schema()
    if now is None:
        now = time.time()
    rows = list(items)
    if rows:
        run_state = RUN_PRODUCED
    else:
        run_state = RUN_NONE
    with memory._lock, memory._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            for item in rows:
                state = item.get("state", PENDING)
                if state not in (PENDING, REJECTED, WITHDRAWN):
                    raise ValueError(f"commit_run: unexpected state {state!r}")
                values = []
                for name in _ITEM_FIELDS:
                    value = item.get(name)
                    if name in _JSON_FIELDS:
                        value = json.dumps(list(value or []), ensure_ascii=False)
                    elif value is None:
                        value = ""
                    values.append(value)
                columns = ", ".join(_ITEM_FIELDS)
                placeholders = ", ".join("?" for _ in _ITEM_FIELDS)
                c.execute(
                    f"INSERT INTO digest_items(group_id, run_day, {columns}, state, reason, created_at) "
                    f"VALUES (?, ?, {placeholders}, ?, ?, ?)",
                    (group_id, run_day, *values, state, item.get("reason", ""), int(now)),
                )
            cursor = c.execute(
                "UPDATE digest_runs SET state = ?, model = ?, n_items = ? "
                "WHERE group_id = ? AND run_day = ? AND state = ?",
                (run_state, model, len(rows), group_id, run_day, RUN_CLAIMED),
            )
            if cursor.rowcount != 1:
                # 執行紀錄已不是 claimed（例如被當成卡住轉 failed）：這次的結果整個不算
                raise RuntimeError("digest run is no longer claimed")
            if _before_commit is not None:
                _before_commit()
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return len(rows)


def run_window(group_id: str, run_day: str) -> tuple[int, int] | None:
    """那一次整理收了哪段時間的訊息（送出時比對之後才收回的訊息用）。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        row = c.execute(
            "SELECT window_start, window_end FROM digest_runs WHERE group_id = ? AND run_day = ?",
            (group_id, run_day),
        ).fetchone()
    if row is None:
        return None
    return int(row[0]), int(row[1])


def recording_since() -> int:
    """從什麼時候開始記收回（第一次建表的時間）。第一個窗不能早於它：之前收回的訊息沒有紀錄。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        row = c.execute("SELECT recording_since FROM digest_meta WHERE group_id = '*'").fetchone()
    return int(row[0])


# ── 待送條目 ─────────────────────────────────────────────────────────────


def _row_to_item(row) -> dict:
    keys = ("id", "run_day", *_ITEM_FIELDS, "created_at")
    item = dict(zip(keys, row))
    for name in _JSON_FIELDS:
        item[name] = json.loads(item[name] or "[]")
    return item


def has_pending(group_id: str) -> bool:
    """有沒有等著送的條目（搭回覆前先問這個，沒有就不必認領）。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        row = c.execute(
            "SELECT 1 FROM digest_items WHERE group_id = ? AND state = ? LIMIT 1",
            (group_id, PENDING),
        ).fetchone()
    return row is not None


def fence_stale_sending(group_id: str, now: float | None = None) -> int:
    """送出中卡太久的條目轉成 uncertain（不再送）。回傳轉了幾列。"""
    ensure_schema()
    if now is None:
        now = time.time()
    cutoff = int(now) - STALE_SENDING_SECONDS
    with memory._lock, memory._conn() as c:
        cursor = c.execute(
            "UPDATE digest_items SET state = ?, reason = 'stale_sending' "
            "WHERE group_id = ? AND state = ? AND claimed_at < ?",
            (UNCERTAIN, group_id, SENDING, cutoff),
        )
        changed = cursor.rowcount
    if changed:
        logger.warning("digest: %d stale sending item(s) fenced as uncertain", changed)
    return changed


def claim_ids(group_id: str, item_ids: list[int], claim_token: str, now: float | None = None) -> bool:
    """一次認領指定的幾條（全部還是 pending 才算成功）；有任何一條被別人拿走就整批不認領。

    同一秒兩則留言：兩邊都先唯讀選出同樣最舊的那幾條，只有一邊認領得到，另一邊這次不搭重點，
    群組不會同時出現兩則重點（計畫第 2 輪 P13）。
    """
    ensure_schema()
    if not item_ids:
        return False
    if now is None:
        now = time.time()
    placeholders = ",".join("?" for _ in item_ids)
    with memory._lock, memory._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            cursor = c.execute(
                f"UPDATE digest_items SET state = ?, claim_token = ?, claimed_at = ? "
                f"WHERE group_id = ? AND state = ? AND id IN ({placeholders})",
                (SENDING, claim_token, int(now), group_id, PENDING, *item_ids),
            )
            if cursor.rowcount != len(item_ids):
                c.execute("ROLLBACK")
                return False
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return True


def close_pending(item_id: int, state: str, reason: str) -> bool:
    """還沒認領的條目直接轉 withdrawn 或 rejected（送出前重查用；只改還在 pending 的）。"""
    if state not in (WITHDRAWN, REJECTED):
        raise ValueError(f"close_pending: unexpected state {state!r}")
    ensure_schema()
    with memory._lock, memory._conn() as c:
        cursor = c.execute(
            "UPDATE digest_items SET state = ?, reason = ? WHERE id = ? AND state = ?",
            (state, reason, item_id, PENDING),
        )
        changed = cursor.rowcount == 1
    return changed


def settle_item(item_id: int, claim_token: str, state: str, reason: str = "") -> bool:
    """結算一條已認領的條目。只有還在 sending、而且是同一個認領的才改。

    state：sent、pending（確定沒送出，放回）、uncertain、fenced、rejected、withdrawn。
    回傳有沒有改到（False＝已經被別人結算過，例如卡太久被轉成 uncertain）。
    """
    if state not in (SENT, PENDING, UNCERTAIN, FENCED, REJECTED, WITHDRAWN):
        raise ValueError(f"settle_item: unexpected state {state!r}")
    ensure_schema()
    now = int(time.time())
    with memory._lock, memory._conn() as c:
        if state == PENDING:
            cursor = c.execute(
                "UPDATE digest_items SET state = ?, claim_token = NULL, claimed_at = NULL, "
                "reason = ? WHERE id = ? AND state = ? AND claim_token = ?",
                (PENDING, reason, item_id, SENDING, claim_token),
            )
        else:
            if state == SENT:
                sent_at = now
            else:
                sent_at = None
            cursor = c.execute(
                "UPDATE digest_items SET state = ?, sent_at = ?, reason = ? "
                "WHERE id = ? AND state = ? AND claim_token = ?",
                (state, sent_at, reason, item_id, SENDING, claim_token),
            )
        changed = cursor.rowcount == 1
    if not changed:
        logger.warning("digest: settle skipped item=%s state=%s (not ours any more)", item_id, state)
    return changed


def preview_pending(group_id: str) -> list[dict]:
    """目前待送的條目（不認領，給監控用）。"""
    ensure_schema()
    columns = ", ".join(_ITEM_FIELDS)
    with memory._lock, memory._conn() as c:
        rows = c.execute(
            f"SELECT id, run_day, {columns}, created_at FROM digest_items "
            "WHERE group_id = ? AND state = ? ORDER BY run_day, id",
            (group_id, PENDING),
        ).fetchall()
    return [_row_to_item(row) for row in rows]


# ── 收回 ────────────────────────────────────────────────────────────────


def record_unsent(group_id: str, message_id: str) -> None:
    if not group_id or not message_id:
        return
    ensure_schema()
    with memory._lock, memory._conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO digest_unsent(group_id, message_id, unsent_at) VALUES (?, ?, ?)",
            (group_id, message_id, int(time.time())),
        )


def record_said_at(group_id: str, message_id: str, said_at: float, now: float | None = None) -> bool:
    """晚到的訊息記下說話時間（晚不到 LATE_AFTER_S 的不記）。回傳有沒有記。"""
    if not group_id or not message_id:
        return False
    current = time.time() if now is None else now
    try:
        said = int(said_at)
    except (TypeError, ValueError):
        return False
    if said <= 0 or current - said < LATE_AFTER_S:
        return False
    ensure_schema()
    with memory._lock, memory._conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO digest_late(group_id, message_id, said_at) VALUES (?, ?, ?)",
            (group_id, message_id, said),
        )
    return True


def said_times(group_id: str) -> dict[str, int]:
    """{晚到的訊息 id: 說話時間}。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        rows = c.execute(
            "SELECT message_id, said_at FROM digest_late WHERE group_id = ?", (group_id,)
        ).fetchall()
    return {row[0]: int(row[1]) for row in rows}


def unsent_ids(group_id: str) -> set[str]:
    ensure_schema()
    with memory._lock, memory._conn() as c:
        rows = c.execute(
            "SELECT message_id FROM digest_unsent WHERE group_id = ?", (group_id,)
        ).fetchall()
    return {row[0] for row in rows}


def unsent_records(group_id: str) -> dict[str, int]:
    """{收回的訊息 id: 收回時間}。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        rows = c.execute(
            "SELECT message_id, unsent_at FROM digest_unsent WHERE group_id = ?", (group_id,)
        ).fetchall()
    return {row[0]: int(row[1]) for row in rows}


# ── 清理與狀態 ───────────────────────────────────────────────────────────


def purge(now: float | None = None) -> None:
    """刪掉結算完超過 30 天的條目、超過 90 天的執行紀錄與收回紀錄。待送與送出中的不刪。"""
    ensure_schema()
    if now is None:
        now = time.time()
    settled_cutoff = int(now) - KEEP_SETTLED_SECONDS
    runs_cutoff = int(now) - KEEP_RUNS_SECONDS
    with memory._lock, memory._conn() as c:
        c.execute(
            "DELETE FROM digest_items WHERE state NOT IN (?, ?) AND created_at < ?",
            (PENDING, SENDING, settled_cutoff),
        )
        # 每個群組最後一次成功的留著：開關關超過 90 天再打開，才知道從哪裡接著收（最多 7 天）
        c.execute(
            "DELETE FROM digest_runs WHERE created_at < ? AND NOT (state IN (?, ?) AND window_end = "
            "(SELECT MAX(r.window_end) FROM digest_runs r WHERE r.group_id = digest_runs.group_id AND r.state IN (?, ?)))",
            (runs_cutoff, RUN_PRODUCED, RUN_NONE, RUN_PRODUCED, RUN_NONE),
        )
        c.execute("DELETE FROM digest_unsent WHERE unsent_at < ?", (runs_cutoff,))
        c.execute("DELETE FROM digest_late WHERE said_at < ?", (runs_cutoff,))


def counts(group_id: str) -> dict:
    """各狀態的列數、最舊待送是哪天、最近連續失敗次數、殘留 claimed（給 outcome 檔與監控，不含文字）。"""
    ensure_schema()
    with memory._lock, memory._conn() as c:
        rows = c.execute(
            "SELECT state, COUNT(*) FROM digest_items WHERE group_id = ? GROUP BY state",
            (group_id,),
        ).fetchall()
        oldest = c.execute(
            "SELECT MIN(run_day) FROM digest_items WHERE group_id = ? AND state = ?",
            (group_id, PENDING),
        ).fetchone()
        recent_runs = c.execute(
            "SELECT state FROM digest_runs WHERE group_id = ? ORDER BY run_day DESC LIMIT 10",
            (group_id,),
        ).fetchall()
    result = {state: int(n) for state, n in rows}
    if oldest and oldest[0]:
        result["oldest_pending_day"] = oldest[0]
    else:
        result["oldest_pending_day"] = ""
    failed_streak = 0
    for (state,) in recent_runs:
        if state != RUN_FAILED:
            break
        failed_streak += 1
    result["failed_streak"] = failed_streak
    claimed_runs = 0
    for (state,) in recent_runs:
        if state == RUN_CLAIMED:
            claimed_runs += 1
    result["claimed_runs"] = claimed_runs
    return result
