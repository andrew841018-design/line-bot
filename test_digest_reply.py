"""每日重點整理：跟在回覆後面送（main._reply 的搭車）與「咪寶不回時只送重點」。例句全是合成的。

結果對照（PLAN_v2 §3.4）：LINE 接受 -> sent；確定沒送出（token 失效、非內容的 4xx）-> pending；
含糊（逾時、5xx）-> uncertain；400 點名重點 -> fenced；送出前就結束 -> pending。備援 push 從不帶重點（D7）。
"""

import pytest

import digest_send as dsend
import digest_store as ds
import main
import memory
import reply_riders
from test_support_fake_line import BAD_TOKEN, BAD_UNNAMED, api_error, bad, install_fake_line, raw_bot_texts, texts

G = "G-family"
T = "TOKEN_DIGEST"
SAY = "好的，週六見"
ITEM = "週六社區大掃除，記得帶手套"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv(dsend.MODE_ENV, "on")
    monkeypatch.setattr(dsend, "paused_roles", lambda group: set())
    reply_riders.reset_counters()
    yield
    reply_riders.reset_counters()


@pytest.fixture()
def line(monkeypatch):
    fake = install_fake_line(monkeypatch)
    monkeypatch.setattr(main, "_inbound_ids_by_token", {})
    monkeypatch.setattr(main, "_inbound_token_first_seen", {})
    return fake


def store(text=ITEM, src="m1"):
    memory.log_raw_message(G, src, "U1", "週六社區大掃除，大家記得帶手套")
    assert ds.claim_run(G, "2026-12-22", 0, 2_000_000_000)
    ds.commit_run(G, "2026-12-22", [{
        "cat": "schedule", "text": text, "when_day": "2026-12-26", "when_time": "",
        "said_day": "2026-12-22", "labels": ["成員甲"], "src_ids": [src], "quoted_ids": [],
        "parent_roles": [], "source_org": "",
    }], model="claude")


def states():
    with memory._lock, memory._conn() as c:
        return [r[0] for r in c.execute("SELECT state FROM digest_items ORDER BY id")]


def say(text=SAY, token=T, **kwargs):
    return main._reply(token, text, group_id=G, **kwargs)


def open_event(message_id="M1", token=T):
    assert memory.begin_inbound_event(G, message_id) == "new"
    main._register_inbound_reply_token(token, G, message_id)


def digest_texts(batch):
    return [text for text in texts(batch) if text.startswith(dsend.HEADER)]


# ── 跟在回覆後面 ─────────────────────────────────────────────────────────────────────────────────


def test_rides_after_the_primary_and_is_marked_sent(line):
    store()

    assert say() is True

    batch = line.replies[0]
    assert texts(batch)[0] == SAY and len(digest_texts(batch)) == 1 and ITEM in digest_texts(batch)[0]
    assert states() == ["sent"]


def test_archive_keeps_only_the_fixed_line_out_of_recall(line, monkeypatch):
    store()
    logged = []
    real = memory.log_raw_message
    monkeypatch.setattr(main.memory, "log_raw_message", lambda *a, **k: logged.append((a[3], k)) or real(*a, **k))

    assert say() is True

    assert logged[-1] == (main.DIGEST_ARCHIVE_TEXT, {"index_for_recall": False})
    assert all(ITEM not in text for text, _ in logged)


def test_a_second_reply_does_not_send_it_again(line):
    store()

    assert say() is True
    assert say(token="TOKEN_2") is True

    assert [len(digest_texts(batch)) for batch in line.replies] == [1, 0]


def test_switch_off_means_no_db_and_no_import(line, monkeypatch):
    store()
    monkeypatch.setenv(dsend.MODE_ENV, "dry_run")
    touched = []
    monkeypatch.setattr(main, "_claim_digest_for_reply", lambda *a: touched.append(a) or (None, None))

    assert say() is True

    assert touched == [] and len(line.replies[0]) == 1 and states() == ["pending"]


@pytest.mark.parametrize("kwargs", [{"include_auxiliary": False}, {"menu_card": True}, {"large_menu_card": True}])
def test_replies_without_auxiliary_messages_do_not_carry_it(line, kwargs):
    store()

    assert say(**kwargs) is True

    assert len(line.replies[0]) == 1 and states() == ["pending"]


def test_a_full_reply_leaves_it_for_the_next_one(line):
    for n in range(4):
        memory.enqueue_reminder_confirmation(G, f"pending_reminder:{n}", f"已新增提醒\n事項：事項{n}")
    store()

    assert say() is True

    assert len(line.replies[0]) == 5 and not digest_texts(line.replies[0]) and states() == ["pending"]


def test_muted_claims_nothing(line, monkeypatch):
    store()
    monkeypatch.setattr(main.settings, "bot_muted", True)

    assert say() is False

    assert not line.replies and states() == ["pending"]


def test_a_suppressed_primary_never_carries_it(line):
    store()

    assert say("Gemini 暫時忙不過來") is False

    assert not line.replies and states() == ["pending"]


# ── 送出結果 ───────────────────────────────────────────────────────────────────────────────────


def test_ambiguous_send_marks_uncertain_and_never_resends(line):
    store()
    line.script = [TimeoutError("read timed out")]

    assert say() is False
    assert states() == ["uncertain"]
    assert say(token="TOKEN_2") is True
    assert not digest_texts(line.replies[-1])


def test_dead_token_puts_it_back_and_the_push_carries_the_primary_only(line):
    store()
    open_event()
    line.script = [BAD_TOKEN]

    assert say() is True

    assert len(line.pushes) == 1 and texts(line.pushes[0][0]) == [SAY]
    assert states() == ["pending"]


@pytest.mark.parametrize("code", [413, 429])
def test_a_refusal_that_is_not_about_content_puts_it_back(line, code):
    store()
    line.script = [api_error(code, {"message": "no"}, "No")]

    assert say() is False

    assert states() == ["pending"]


def test_a_named_digest_is_fenced_and_the_primary_goes_alone(line):
    store()
    line.script = [bad(1)]

    assert say() is True

    assert texts(line.replies[1]) == [SAY] and states() == ["fenced"]


def test_a_named_primary_puts_the_digest_back(line):
    store()
    line.script = [bad(0)]

    assert say() is True

    assert not digest_texts(line.replies[1]) and states() == ["pending"]


def test_three_unnamed_refusals_in_a_row_fence_it(line):
    store()
    for n in range(3):
        line.script = [BAD_UNNAMED, None]
        say(token=f"TOKEN_{n}")
    assert states() == ["fenced"]


def test_the_fence_taken_by_another_run_puts_it_back(line):
    store()
    open_event()
    assert memory.claim_inbound_reply(G, ["M1"]) == ("claimed", False)

    assert say() is False

    assert not line.replies and states() == ["pending"]


def test_request_not_built_puts_it_back(line, monkeypatch):
    store()

    def boom(**_kwargs):
        raise ValueError("cannot build")

    monkeypatch.setattr(main, "ReplyMessageRequest", boom)

    assert say() is False

    assert not line.replies and states() == ["pending"]


def test_a_digest_emptied_by_the_mention_check_is_rejected_and_not_sent(line, monkeypatch):
    store()
    real = main._text_message_with_mentions

    def blank_digest(text, **kwargs):
        if kwargs.get("validation_source") == "daily_digest_mentions":
            return "", None
        return real(text, **kwargs)

    monkeypatch.setattr(main, "_text_message_with_mentions", blank_digest)

    assert say() is True

    assert len(line.replies[0]) == 1 and states() == ["rejected"]


# ── 咪寶不回時只送重點 ──────────────────────────────────────────────────────────────────────────


def silent_explicit(token=T, message_id="M1"):
    open_event(message_id, token)
    event = type("E", (), {})()
    event.reply_token = token
    event.message = type("Msg", (), {"id": message_id})()
    main._finish_explicit_without_reply(event, G, "嗯", "嗯", "U1")


@pytest.fixture()
def quiet_memory(monkeypatch):
    monkeypatch.setattr(main, "_remember_silent_turn", lambda *a, **k: None)
    monkeypatch.setattr(main, "_record_silent_burst", lambda *a, **k: None)


def test_silent_turn_sends_the_digest_alone(line, quiet_memory):
    store()

    silent_explicit()

    assert len(line.replies) == 1 and len(line.replies[0]) == 1 and digest_texts(line.replies[0])
    assert states() == ["sent"]
    assert memory.get_inbound_event_status(G, "M1") == "completed_no_reply"


def test_silent_burst_sends_the_digest_alone(line, quiet_memory):
    store()
    open_event("M1", T)

    main._finish_burst_without_reply(G, "嗯", T, ["M1"])

    assert len(line.replies) == 1 and digest_texts(line.replies[0]) and states() == ["sent"]


def test_dropped_reply_sends_the_digest_alone(line, monkeypatch):
    store()
    open_event()
    monkeypatch.setattr(main.reply_provenance, "dropped", lambda: True)

    assert say("") is False

    assert len(line.replies) == 1 and digest_texts(line.replies[0]) and states() == ["sent"]


def test_dropped_reply_that_asked_for_no_extras_sends_nothing(line, monkeypatch):
    store()
    open_event()
    monkeypatch.setattr(main.reply_provenance, "dropped", lambda: True)

    assert say("", include_auxiliary=False) is False

    assert not line.replies and states() == ["pending"]


def test_digest_only_skips_an_old_message(line, quiet_memory, monkeypatch):
    store()
    open_event()
    group, ids, seen_at = main._inbound_ids_by_token[T]
    main._inbound_ids_by_token[T] = (group, ids, seen_at - main._DIGEST_ONLY_MAX_AGE_SECONDS - 1)
    event = type("E", (), {"reply_token": T, "message": type("Msg", (), {"id": "M1"})()})()

    main._finish_explicit_without_reply(event, G, "嗯", "嗯", "U1")

    assert not line.replies and states() == ["pending"]


def test_digest_only_when_muted_claims_nothing(line, quiet_memory, monkeypatch):
    store()
    monkeypatch.setattr(main.settings, "bot_muted", True)

    silent_explicit()

    assert not line.replies and states() == ["pending"]


def test_digest_only_with_nothing_stored_sends_nothing(line, quiet_memory):
    silent_explicit()

    assert not line.replies


def test_digest_only_not_sent_when_the_silent_mark_failed(line, quiet_memory, monkeypatch):
    store()
    monkeypatch.setattr(main, "_mark_inbound_reply_completed_no_reply", lambda *a, **k: False)

    silent_explicit()

    assert not line.replies and states() == ["pending"]


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (BAD_TOKEN, "pending"),
        (bad(0), "fenced"),
        (api_error(429, {"message": "no"}, "No"), "pending"),
        (TimeoutError("read timed out"), "uncertain"),
    ],
)
def test_digest_only_outcomes(line, quiet_memory, error, state):
    store()
    line.script = [error]

    silent_explicit()

    assert states() == [state] and not line.pushes


def test_digest_only_archives_the_fixed_line(line, quiet_memory):
    store()

    silent_explicit()

    assert raw_bot_texts() == [main.DIGEST_ARCHIVE_TEXT]


def test_switch_off_digest_only_does_nothing(line, quiet_memory, monkeypatch):
    store()
    monkeypatch.setenv(dsend.MODE_ENV, "off")
    touched = []
    monkeypatch.setattr(ds, "has_pending", lambda *a: touched.append(a) or True)

    silent_explicit()

    assert not line.replies and touched == []


# ── 收回與建表 ─────────────────────────────────────────────────────────────────────────────────


def test_a_recall_is_recorded_even_with_the_switch_off(monkeypatch):
    monkeypatch.setenv(dsend.MODE_ENV, "off")
    monkeypatch.setattr(main.settings, "allowed_group_ids_raw", "")
    monkeypatch.setattr(main.settings, "allowed_group_id", "")
    event = type("E", (), {})()
    event.source = main.GroupSource(type="group", group_id=G, user_id="U1")
    event.unsend = type("U", (), {"message_id": "m9"})()

    main._forget_unsent_digest(event)

    assert "m9" in ds.unsent_ids(G)



# ── 事後審查補的測試（替代席 I6、N2） ─────────────────────────────────────────────────────────────


def test_silent_research_exit_sends_the_digest_alone(line, quiet_memory, monkeypatch):
    store()
    open_event()
    monkeypatch.setattr(main.memory, "append_turn", lambda *a, **k: None)
    event = type("E", (), {})()
    event.reply_token = T
    event.message = type("Msg", (), {"id": "M1"})()

    main._finish_research_without_reply(event, G, "嗯")

    assert len(line.replies) == 1 and digest_texts(line.replies[0]) and states() == ["sent"]


@pytest.mark.parametrize("registered_group", [None, "G-other"])
def test_digest_only_needs_the_token_registered_for_this_group(line, quiet_memory, registered_group):
    store()
    if registered_group:
        main._register_inbound_reply_token(T, registered_group, "M1")

    main._send_digest_only(T, G)

    assert not line.replies and states() == ["pending"]


def test_burst_age_counts_from_the_first_registration(line, quiet_memory, monkeypatch):
    """替代席 N2：burst 在 flush 時重登記 token，50 秒要從第一次登記算。"""
    store()
    clock = [1_000_000.0]
    monkeypatch.setattr(main.time, "time", lambda: clock[0])
    assert memory.begin_inbound_event(G, "M1") == "new"
    main._register_inbound_reply_token(T, G, "M1")
    clock[0] += 45
    main._register_inbound_reply_batch(T, G, ["M1"])
    clock[0] += 10

    main._send_digest_only(T, G)

    assert not line.replies and states() == ["pending"]


def test_digest_only_is_called_only_from_the_four_silent_exits():
    """替代席 I6：只送重點的路徑只能接在不回出口後面（之後不會再用同一個 token）。"""
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(main.__file__).read_text(encoding="utf-8"))
    callers = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call) and getattr(inner.func, "id", "") == "_send_digest_only":
                callers.add(node.name)
    assert callers == {
        "_reply", "_finish_explicit_without_reply", "_finish_burst_without_reply", "_finish_research_without_reply",
    }


def test_a_recall_through_handle_event_is_recorded(monkeypatch):
    from linebot.v3.webhooks import GroupSource, UnsendDetail, UnsendEvent

    monkeypatch.setenv(dsend.MODE_ENV, "off")
    for name in ("_forget_unsent_health_records", "_forget_unsent_complaint", "_forget_unsent_family_extract"):
        monkeypatch.setattr(main, name, lambda event: None)
    event = UnsendEvent(
        type="unsend",
        source=GroupSource(type="group", groupId=G, userId="U_MEMBER"),
        timestamp=1_791_700_000_000,
        mode="active",
        webhookEventId="WEBHOOK_TEST",
        deliveryContext={"isRedelivery": False},
        unsend=UnsendDetail(messageId="m-gone"),
    )

    main._handle_event(event)

    assert "m-gone" in ds.unsent_ids(G)


def test_startup_creates_the_digest_tables():
    import inspect

    source = inspect.getsource(main._app_lifespan)
    assert "digest_store.ensure_schema()" in source


def test_a_redelivered_text_records_when_it_was_said(monkeypatch):
    """正確性席 N4：LINE 晚重送的文字訊息，記下事件上的說話時間（raw_messages 只有寫入時間）。"""
    import inspect
    import time as time_module

    class Event:
        timestamp = int((time_module.time() - 3600) * 1000)

    main._record_digest_said_at(Event(), G, "m-late")
    assert ds.said_times(G) == {"m-late": int(Event.timestamp / 1000)}
    source = inspect.getsource(main._handle_event)
    assert "if is_redelivery:\n            _record_digest_said_at(event, group_id, msg.id)" in source


def test_said_at_record_failure_never_breaks_the_webhook(monkeypatch):
    monkeypatch.setattr(ds, "record_said_at", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))

    class Event:
        timestamp = 1

    main._record_digest_said_at(Event(), G, "m-x")


def test_said_at_is_only_recorded_for_the_family_group(monkeypatch):
    """修完再審第 2 輪 B6：別的群組、一對一聊天的重送不記。"""
    import time as time_module

    monkeypatch.setattr(main.settings, "family_group_id", G)

    class Event:
        timestamp = int((time_module.time() - 3600) * 1000)

    main._record_digest_said_at(Event(), "G-other", "m-other")
    main._record_digest_said_at(Event(), G, "m-family")
    assert list(ds.said_times(G)) == ["m-family"] and ds.said_times("G-other") == {}
