"""2026-12-23 事後審查 BP1／BP11／BP18：沒有字可回時的補結案只結「還在處理中」的列。

用真的 memory 暫存 DB（conftest 每個測試一份）。

- BP1：主訊息被擋、到期提醒照搭車、LINE 回覆逾時（結果不明）→ 圍欄（reply_sending）要留著；補結案不能把它
  蓋成 completed_no_reply（批次 1 GP1 #8：蓋掉後，同一則晚到的重跑就沒有東西擋，可能再送一次）。
- BP18：登記表一個 token 對兩則訊息（引用影音合併的那種）→ 兩列都結案；再呼叫一次不改任何列。
- BP11：模型回覆被送出前檢查擋下，而 reply token 已不在登記表（處理超過 10 分鐘）→ 用這則訊息的 id 結案，
  不停在 processing。
- `_reply` 自己已經結案時，呼叫端不再重結一次（不印 bookkeeping incomplete 的假警告）。

例句、id 全是合成的。
"""

# privacy-safe-fixture（合成例句）

from __future__ import annotations

import logging
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import main
import memory

GROUP = "GRP-CLOSE-ACTIVE"
TOKEN = "TOKEN-SYNTHETIC-CLOSE-0001"
# 一般模型回覆會被「未查證的現況資料」擋下的合成句
BLOCKED_MODEL_REPLY = "依最新官方統計，補助是 3 萬元"


@pytest.fixture()
def line(monkeypatch):
    """假的 LINE API；登記表每個測試各自一份（照 test_inbound_send_fence.py）。"""
    api = MagicMock()
    api.__enter__ = MagicMock(return_value=api)
    api.__exit__ = MagicMock(return_value=False)
    messaging = MagicMock()
    messaging.reply_message.return_value = SimpleNamespace(sent_messages=[])
    messaging.push_message.return_value = SimpleNamespace(sent_messages=[])
    monkeypatch.setattr(main, "_inbound_reply_by_token", {})
    monkeypatch.setattr(main, "_inbound_ids_by_token", {})
    monkeypatch.setattr(main, "_INBOUND_FENCE_CLAIM_RETRY_SLEEP_SECONDS", (0, 0))
    monkeypatch.setattr(main.settings, "bot_muted", False)
    monkeypatch.setattr(main, "_reminder_reply_piggyback_enabled", lambda: False)
    with (
        patch("main.ApiClient", return_value=api),
        patch("main.MessagingApi", return_value=messaging),
        patch("main._load_pending_explicit", return_value={}),
    ):
        yield messaging


def _event(message_id: str, token: str = TOKEN, file_name: str = "synthetic.pdf"):
    return SimpleNamespace(
        reply_token=token,
        message=SimpleNamespace(id=message_id, file_name=file_name),
        source=SimpleNamespace(group_id=GROUP, user_id="Usynthetic", type="group"),
    )


def _status(message_id: str) -> str | None:
    return memory.get_inbound_event_status(GROUP, message_id)


def _server_error_503():
    from google.genai import errors

    return errors.ServerError(
        503, {"error": {"code": 503, "message": "synthetic overload", "status": "UNAVAILABLE"}}
    )


def _minute_429():
    from google.genai import errors

    return errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "message": "synthetic tokens per minute",
                "status": "RESOURCE_EXHAUSTED",
                "details": [{"quotaId": "GenerateContentInputTokensPerModelPerMinute-FreeTier"}],
            }
        },
    )


def _daily_429():
    from google.genai import errors

    return errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "message": "Quota exceeded",
                "status": "RESOURCE_EXHAUSTED",
                "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
            }
        },
    )


def _due_reminder_rides_along(monkeypatch) -> dict:
    """一則到期提醒搭這次回覆（主訊息被擋也會搭）；結算函式換成記錄器。"""
    import calendar_db
    import reminder_push

    settled: dict = {"uncertain": [], "released": []}
    rider = main.TextMessage(text="⏰ 提醒（明天）\n2099-07-20 08:00 繳水費")
    monkeypatch.setattr(main, "_reminder_reply_piggyback_enabled", lambda: True)
    monkeypatch.setattr(main, "_pending_reply_enabled", lambda: False)
    monkeypatch.setattr(calendar_db, "REMINDER_OFFSETS", [])
    monkeypatch.setattr(
        reminder_push,
        "due_reminders_for_reply",
        lambda *a, **kw: [
            {
                "reminder_id": 7,
                "stage": "1d",
                "text": rider.text,
                "message": rider,
                "action": "繳水費",
                "remind_at": 4_087_000_000,
                "weekly_count": 0,
            }
        ],
    )
    monkeypatch.setattr(main.memory, "is_reminder_pending", lambda *_a, **_k: True)
    monkeypatch.setattr(
        main.memory,
        "claim_natural_reminder_delivery",
        lambda *_a, **_k: {"reminder_id": 7, "claim_token": "claim-7"},
    )
    monkeypatch.setattr(
        main.memory,
        "mark_reminder_delivery_claims_uncertain",
        lambda claims: settled["uncertain"].extend(claims) or len(claims),
    )
    monkeypatch.setattr(
        main.memory,
        "release_reminder_delivery_claims",
        lambda claims: settled["released"].extend(claims) or len(claims),
    )
    return settled


# ── BP1：結果不明的送出留下的圍欄不能被補結案蓋掉 ─────────────────────────────────────────


def test_a_suppressed_failure_text_with_a_rider_keeps_the_fence_after_a_timeout(line, monkeypatch):
    import requests

    settled = _due_reminder_rides_along(monkeypatch)
    assert memory.begin_inbound_event(GROUP, "MPDF1") == "new"
    main._register_inbound_reply_token(TOKEN, GROUP, "MPDF1")
    line.reply_message.side_effect = requests.exceptions.ReadTimeout("read timed out")

    main._reply_gemini_failure(_event("MPDF1"), GROUP, _server_error_503(), "synthetic.pdf")

    # 前提：主訊息（斷線句）被擋，搭車提醒真的送出去了、結果不明
    assert line.reply_message.call_count == 1
    [sent] = line.reply_message.call_args.args[0].messages
    assert "繳水費" in sent.text
    assert settled["uncertain"] and not settled["released"]
    assert _status("MPDF1") == "reply_sending"
    line.push_message.assert_not_called()


# ── BP18：登記表一個 token 對兩則訊息 ─────────────────────────────────────────────────────


def test_a_registered_batch_closes_together_and_a_second_close_changes_nothing(line):
    for message_id in ("MQ1", "MQ2"):
        assert memory.begin_inbound_event(GROUP, message_id) == "new"
    main._register_inbound_reply_batch(TOKEN, GROUP, ["MQ1", "MQ2"])

    main._reply_gemini_failure(_event("MQ2"), GROUP, _minute_429())

    assert [_status(m) for m in ("MQ1", "MQ2")] == ["completed_no_reply"] * 2
    assert TOKEN not in main._inbound_reply_by_token  # 結案成功後才從登記表拿掉
    line.reply_message.assert_not_called()

    main._reply_gemini_failure(_event("MQ2"), GROUP, _minute_429())  # 同一則再來一次

    assert [_status(m) for m in ("MQ1", "MQ2")] == ["completed_no_reply"] * 2
    line.reply_message.assert_not_called()


def test_the_close_leaves_a_replied_row_alone(line):
    assert memory.begin_inbound_event(GROUP, "MR1") == "new"
    main._register_inbound_reply_token(TOKEN, GROUP, "MR1")
    assert main._reply(TOKEN, "好的", group_id=GROUP, include_auxiliary=False) is True
    assert _status("MR1") == "replied"

    main._complete_inbound_without_reply(_event("MR1"), GROUP, reason="synthetic late close")

    assert _status("MR1") == "replied"


def test_when_reply_already_closed_the_event_the_caller_does_not_close_again(line, monkeypatch, caplog):
    """最常見的路徑：日額度句被擋、token 有登記、沒有搭車 → `_reply` 用登記表結案。"""
    monkeypatch.setattr(main, "_quota_exhausted_message", lambda: "Gemini 免費層今日請求額度已用完（合成）")
    assert memory.begin_inbound_event(GROUP, "MD1") == "new"
    main._register_inbound_reply_token(TOKEN, GROUP, "MD1")

    with caplog.at_level(logging.INFO):
        main._reply_gemini_failure(_event("MD1"), GROUP, _daily_429(), "synthetic.pdf")

    assert _status("MD1") == "completed_no_reply"
    line.reply_message.assert_not_called()
    assert "bookkeeping incomplete" not in caplog.text
    assert "count mismatch" not in caplog.text


# ── BP11：被擋的模型回覆、token 已不在登記表 ────────────────────────────────────────────────


def _pdf_bytes(text: str) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def test_a_blocked_claude_pdf_reply_closes_by_message_id(line, monkeypatch):
    import claude_client

    monkeypatch.setattr(claude_client, "chat", lambda *_a, **_k: BLOCKED_MODEL_REPLY)
    monkeypatch.setattr(main, "_guard_generated_reply", lambda text, *_a, **_k: text)
    monkeypatch.setattr(main, "_thinking_indicator", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(main, "_maybe_extract_facts", lambda *_a, **_k: None)
    monkeypatch.setattr(main.memory, "log_raw_message_meta", lambda *_a, **_k: None)
    assert memory.begin_inbound_event(GROUP, "MPDF3") == "new"  # token 沒登記（已超過 10 分鐘被汰掉）
    msg = SimpleNamespace(id="MPDF3", file_name="synthetic.pdf")

    main._reply_pdf_via_claude(
        _event("MPDF3"), GROUP, msg, _pdf_bytes("Synthetic subsidy notice"), "synthetic.pdf",
        "application/pdf", [], [], [],
    )

    line.reply_message.assert_not_called()
    assert _status("MPDF3") == "completed_no_reply"


def test_a_blocked_text_file_reply_closes_by_message_id(line, monkeypatch):
    monkeypatch.setattr(main, "_download_content", lambda _mid: "合成的會議紀錄：三件事".encode("utf-8"))
    monkeypatch.setattr(main, "_quota_exhausted", lambda: False)
    monkeypatch.setattr(main, "_llm_chat", lambda *_a, **_k: BLOCKED_MODEL_REPLY)
    monkeypatch.setattr(main, "_thinking_indicator", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(main, "_maybe_extract_facts", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_get_persona_notes", lambda *_a, **_k: [])
    monkeypatch.setattr(main.memory, "log_raw_message_meta", lambda *_a, **_k: None)
    assert memory.begin_inbound_event(GROUP, "MTXT3") == "new"

    main._handle_file_message(_event("MTXT3", file_name="synthetic.txt"), GROUP)

    line.reply_message.assert_not_called()
    assert _status("MTXT3") == "completed_no_reply"


# ── 修完再審第 1 輪 N4（2026-12-23，舊碼同類）：市場圖沒有圖檔、固定句送出結果不明 ───────────────────


def test_market_chart_fixed_text_timeout_keeps_the_fence(line, monkeypatch):
    """市場圖沒有圖檔時送固定句；`_reply` 領了圍欄後 LINE 逾時（結果不明）→ 圍欄（reply_sending）要留著，
    不能被結案蓋成 completed_no_reply（同 BP1：蓋掉後晚到的重跑就沒有東西擋）。"""
    import requests

    assert memory.begin_inbound_event(GROUP, "MCHART1") == "new"
    main._register_inbound_reply_token(TOKEN, GROUP, "MCHART1")
    line.reply_message.side_effect = requests.exceptions.ReadTimeout("read timed out")
    monkeypatch.setattr(main, "_market_chart_urls", lambda _files: [])

    main._reply_market_chart(
        _event("MCHART1"), GROUP, [], "合成市場圖", fallback_text=main._MARKET_CHART_FAILURE_TEXT
    )

    assert line.reply_message.call_count == 1
    assert _status("MCHART1") == "reply_sending"
