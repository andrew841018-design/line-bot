"""2026-12-22 提醒回條被送出前檢查擋成空字時不搭車（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md，FINDINGS B4）。

以前空字的回條照樣放進同一批 reply：LINE 拒收整批（含主回覆），回條每輪重領、重試到過期。
現在空字的回條不放進這批，主回覆照送，那筆回條標成放棄（failed），不再領取。
"""

from __future__ import annotations

import output_validator

BLOCK_MARK = "SYNTHETIC-BLOCKED-RECEIPT"


def _patch_fast_path(main, monkeypatch):
    monkeypatch.setattr(main, "_PENDING_REPLY_ENABLED", True)
    monkeypatch.setattr(main.settings, "bot_muted", False)
    monkeypatch.setattr(main, "_quota_exhausted", lambda: False)
    monkeypatch.setattr(main, "_drop_stale_pending", lambda *a, **kw: 0)
    monkeypatch.setattr(main, "_llm_chat", lambda *a, **kw: "pending reply")
    monkeypatch.setattr(main, "_get_persona_notes", lambda group_id: [])
    monkeypatch.setattr(main.memory, "get_context", lambda group_id: [])
    monkeypatch.setattr(main.memory, "top_facts", lambda group_id: [])
    monkeypatch.setattr(main.memory, "log_raw_message", lambda *a, **kw: None)
    monkeypatch.setattr(main.memory, "is_reminder_pending", lambda *a, **kw: True)

    import calendar_db
    import reminder_push

    monkeypatch.setattr(calendar_db, "list_due_for_reminder", lambda *a, **kw: [])
    monkeypatch.setattr(reminder_push, "due_reminders_for_reply", lambda *a, **kw: [])


def test_blocked_receipt_does_not_ride_along_and_is_given_up(monkeypatch):
    import main
    import pending_store

    pending_store.save_full({})
    _patch_fast_path(main, monkeypatch)

    real_validate = output_validator.validate_outbound_text

    def fake_validate(text, **kwargs):
        if BLOCK_MARK in (text or ""):
            return output_validator.ValidationResult(ok=False, text="", reason="synthetic_block")
        return real_validate(text, **kwargs)

    monkeypatch.setattr(output_validator, "validate_outbound_text", fake_validate)
    monkeypatch.setattr(
        main.memory,
        "claim_reminder_confirmations",
        lambda group_id, limit: [
            {
                "confirmation_id": 52,
                "source_ref": "pending_reminder:9",
                "text": f"已新增提醒\n時間：2026-07-16 09:00\n事項：{BLOCK_MARK}",
                "created_at": 1,
                "claim_token": "claim-52",
            }
        ],
    )
    deleted: list = []
    released: list = []
    given_up: list = []
    monkeypatch.setattr(
        main.memory,
        "delete_sent_reminder_confirmations",
        lambda group_id, ids: deleted.extend(ids) or len(ids),
    )
    monkeypatch.setattr(
        main.memory,
        "release_reminder_confirmations",
        lambda group_id, ids: released.extend(ids) or len(ids),
    )
    monkeypatch.setattr(
        main.memory,
        "give_up_reminder_confirmations",
        lambda group_id, ids: given_up.extend(ids) or len(ids),
        raising=False,
    )
    captured: dict = {}

    class _FakeMessagingApi:
        def __init__(self, _):
            pass

        def reply_message(self, req):
            captured["messages"] = req.messages

            class _Resp:
                sent_messages = []

            return _Resp()

        def push_message(self, req):
            raise AssertionError("confirmation must not use push_message")

    class _FakeApiClient:
        def __init__(self, _cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(main, "ApiClient", _FakeApiClient)
    monkeypatch.setattr(main, "MessagingApi", _FakeMessagingApi)
    monkeypatch.setattr(main, "_get_line_config", lambda: None)

    main._reply("fake_token", "primary reply", group_id="G1")

    texts = [getattr(message, "text", "") for message in captured["messages"]]
    assert texts == ["primary reply"]
    assert given_up == [(52, "claim-52")]
    assert deleted == []
    assert released == []


def test_a_receipt_whose_message_cannot_be_built_is_released_at_once(monkeypatch):
    """事後審查 BP13（2026-12-23）：組回條訊息丟例外時，這一筆領取要馬上交回（不等領取逾時才晚送）。"""
    import main
    import pending_store

    pending_store.save_full({})
    _patch_fast_path(main, monkeypatch)
    monkeypatch.setattr(
        main.memory,
        "claim_reminder_confirmations",
        lambda group_id, limit: [
            {
                "confirmation_id": 53,
                "source_ref": "pending_reminder:10",
                "text": "已新增提醒\n時間：2026-07-16 09:00\n事項：合成事項",
                "created_at": 1,
                "claim_token": "claim-53",
            }
        ],
    )
    released: list = []
    monkeypatch.setattr(
        main.memory,
        "release_reminder_confirmations",
        lambda group_id, ids: released.extend(ids) or len(ids),
    )
    monkeypatch.setattr(
        main.memory, "give_up_reminder_confirmations", lambda group_id, ids: len(ids), raising=False
    )
    real_build = main._text_message_with_mentions

    def build(text, **kwargs):
        if kwargs.get("validation_source") == "reminder_confirmation_mentions":
            raise RuntimeError("synthetic formatter bug")
        return real_build(text, **kwargs)

    monkeypatch.setattr(main, "_text_message_with_mentions", build)
    captured: dict = {}

    class _FakeMessagingApi:
        def __init__(self, _):
            pass

        def reply_message(self, req):
            captured["messages"] = req.messages

            class _Resp:
                sent_messages = []

            return _Resp()

    class _FakeApiClient:
        def __init__(self, _cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(main, "ApiClient", _FakeApiClient)
    monkeypatch.setattr(main, "MessagingApi", _FakeMessagingApi)
    monkeypatch.setattr(main, "_get_line_config", lambda: None)

    main._reply("fake_token", "primary reply", group_id="G1")

    assert [getattr(message, "text", "") for message in captured["messages"]] == ["primary reply"]
    assert released == [(53, "claim-53")]
