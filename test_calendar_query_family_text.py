"""2026-12-22 行事曆查詢的直送路徑（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md Bug 1 第 2、4 點）。

- 行事曆內容是家人自己寫的：「帶完整資料」這類字照原文送出，不換成被擋下句。
- 送出前檢查把整則擋成空字時不呼叫 LINE（空訊息會被拒收 400、事件停在 processing），改成結案。

例句全是合成的。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest


GROUP = "Csyntheticgroup0002"


@pytest.fixture
def calendar_harness(monkeypatch):
    import calendar_db
    import main

    today = datetime.now(ZoneInfo("Asia/Taipei")).date()
    event_date = today + timedelta(days=3)
    events = [
        {
            "event_id": "synthetic-1",
            "group_id": GROUP,
            "title": "去辦事處交完整資料 3 份",
            "event_date": event_date.isoformat(),
            "event_time": "09:00",
            "location": "",
            "participants": "[]",
            "status": "active",
        }
    ]
    monkeypatch.setattr(calendar_db, "list_upcoming", lambda *_a, **_k: events)
    monkeypatch.setattr(calendar_db, "list_upcoming_by_title_keyword", lambda *_a, **_k: events, raising=False)
    monkeypatch.setattr(calendar_db, "search_by_keyword", lambda *_a, **_k: events, raising=False)
    monkeypatch.setattr(main.memory, "list_generic_reminders_between", lambda *_a, **_k: [], raising=False)
    monkeypatch.setattr(main.memory, "append_turn", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_append_bot_turn", lambda *_a, **_k: None)
    monkeypatch.setattr(main.settings, "bot_muted", False, raising=False)

    captured: dict = {"sent": [], "closed": [], "closed_nonactive": []}

    class FakeMessagingApi:
        def __init__(self, _api_client):
            pass

        def reply_message(self, request):
            captured["sent"].append([getattr(m, "text", None) for m in request.messages])
            return SimpleNamespace(sent_messages=[])

    class FakeApiClient:
        def __init__(self, _cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_close(group_id, message_ids):
        captured["closed"].append((group_id, list(message_ids)))
        return len(message_ids)

    monkeypatch.setattr(main, "MessagingApi", FakeMessagingApi)
    monkeypatch.setattr(main, "ApiClient", FakeApiClient)
    monkeypatch.setattr(main, "_get_line_config", lambda: object())
    monkeypatch.setattr(main, "_mark_inbound_reply_succeeded", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_archive_sent_texts", lambda *_a, **_k: None)
    def fake_close_nonactive(group_id, message_ids):
        captured["closed_nonactive"].append((group_id, list(message_ids)))
        return len(message_ids)

    monkeypatch.setattr(main.memory, "mark_inbound_events_completed_no_reply", fake_close_nonactive)
    monkeypatch.setattr(main.memory, "mark_active_inbound_events_completed_no_reply", fake_close)

    event = SimpleNamespace(
        reply_token="synthetic-calendar-token",
        message=SimpleNamespace(id="MSGCAL0001"),
        source=SimpleNamespace(group_id=GROUP, user_id="Usynthetic", type="group"),
    )
    return SimpleNamespace(main=main, captured=captured, event=event)


def test_family_calendar_text_goes_out_unchanged(calendar_harness):
    main = calendar_harness.main
    main._handle_calendar_query(calendar_harness.event, GROUP, "接下來有什麼行程？")

    sent = calendar_harness.captured["sent"]
    assert len(sent) == 1
    text = sent[0][0]
    assert "交完整資料 3 份" in text
    assert "送出前被擋下" not in text


def test_an_empty_calendar_reply_is_not_sent_and_the_event_is_closed(calendar_harness, monkeypatch):
    main = calendar_harness.main
    monkeypatch.setattr(main, "_prepare_outbound_text", lambda *_a, **_k: "")
    main._handle_calendar_query(calendar_harness.event, GROUP, "接下來有什麼行程？")

    assert calendar_harness.captured["sent"] == []
    assert calendar_harness.captured["closed"] == [(GROUP, ["MSGCAL0001"])]
    assert calendar_harness.captured["closed_nonactive"] == []
