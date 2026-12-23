"""2026-12-23 事後審查 BP12：一次性回覆被送出前檢查擋成空字時，照「被拒的固定句」那支處理。

以前空字照樣組成 TextMessage(text="") 呼叫 LINE（LINE 會 400 拒收），失敗就把一次性回覆留著，之後每一則群組
訊息都再送一次。現在：清掉、記 log，不呼叫 LINE；不吃掉當下這則群組訊息（回 False，讓正常路徑回答，不結案）。
"""

# privacy-safe-fixture（合成例句）

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import main

GROUP = "Csyntheticgroup0004"
TOKEN = "synthetic-one-shot-token"
ONE_SHOT = "明天帶最新資料 3 份去辦事處"


def test_a_one_shot_blocked_to_nothing_is_cleared_without_calling_line(monkeypatch):
    # 前提：不是「被拒的固定句」（不然舊碼本來就會清掉），而且一般檢查會把它擋成空字
    assert not main._is_user_rejected_degraded_outbound(ONE_SHOT)
    assert main._prepare_outbound_text(ONE_SHOT, source="one_shot_reply") == ""

    saved: list = []
    closed: list = []
    monkeypatch.setattr(main, "_load_one_shot_replies", lambda: {GROUP: ONE_SHOT})
    monkeypatch.setattr(main, "_save_one_shot_replies", lambda data: saved.append(dict(data)))
    monkeypatch.setattr(
        main, "_mark_inbound_reply_completed_no_reply", lambda token, **_k: closed.append(token) or True
    )
    monkeypatch.setattr(main.settings, "bot_muted", False)
    api = MagicMock()
    api.__enter__ = MagicMock(return_value=api)
    api.__exit__ = MagicMock(return_value=False)
    messaging = MagicMock()
    messaging.reply_message.return_value = SimpleNamespace(sent_messages=[])
    event = SimpleNamespace(reply_token=TOKEN, message=SimpleNamespace(id="MONESHOT1"))

    with patch("main.ApiClient", return_value=api), patch("main.MessagingApi", return_value=messaging):
        assert main._try_one_shot_reply(event, GROUP) is False  # 當下這則照正常路徑回答

    messaging.reply_message.assert_not_called()
    assert saved == [{}]  # 一次性回覆清掉了
    assert closed == []  # 不把家人這則標成不回


def test_a_blocked_one_shot_that_cannot_be_cleared_does_not_consume_the_message(monkeypatch):
    closed: list = []
    monkeypatch.setattr(main, "_load_one_shot_replies", lambda: {GROUP: ONE_SHOT})

    def fail_save(_data):
        raise OSError("synthetic disk error")

    monkeypatch.setattr(main, "_save_one_shot_replies", fail_save)
    monkeypatch.setattr(
        main, "_mark_inbound_reply_completed_no_reply", lambda token, **_k: closed.append(token) or True
    )
    messaging = MagicMock()
    event = SimpleNamespace(reply_token=TOKEN, message=SimpleNamespace(id="MONESHOT2"))
    with patch("main.MessagingApi", return_value=messaging):
        assert main._try_one_shot_reply(event, GROUP) is False
    messaging.reply_message.assert_not_called()
    assert closed == []
