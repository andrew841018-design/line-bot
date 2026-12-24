"""A reminder whose at-time push never went out rides once on a reply the same day (Andrew 2026-12-24).

LINE's monthly push quota runs out mid-month; before this, a refused reminder was deleted an hour later.
Every "is not resent" test keeps a control row that is, so it cannot pass because nothing was sent.
All content is made up; the clock is frozen at 18:00 (Asia/Taipei).
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest

import main
import memory
import reminder_push
from test_reminder_once_per_moment import G, TZ, _fake_line, _insert, _row, _status, _texts

DAY = datetime.now(TZ).date()
CONTROL = "繳水費"


def _at(hour: int, minute: int = 0, day: int = 0) -> int:
    d = DAY + timedelta(days=day)
    return int(datetime(d.year, d.month, d.day, hour, minute, tzinfo=TZ).timestamp())


def _clock(monkeypatch, moment: int) -> None:
    monkeypatch.setattr(time, "time", lambda: float(moment))
    monkeypatch.setattr(reminder_push, "_now_ts", lambda: int(moment))


@pytest.fixture(autouse=True)
def _six_pm(monkeypatch, tmp_path):
    aliases = tmp_path / "aliases.json"
    aliases.write_text('{"U_A": "成員甲", "U_B": "成員乙"}', encoding="utf-8")
    monkeypatch.setenv("LINE_USER_ALIASES_PATH", str(aliases))
    monkeypatch.setenv("LINE_FAMILY_ROLE_ALIASES_PATH", str(tmp_path / "no_roles.json"))
    _clock(monkeypatch, _at(18))


def _control() -> int:
    return _insert(CONTROL, _at(9), user="U_B")


def _reply(monkeypatch, text: str = "嗨", **kwargs) -> list[str]:
    batches = _fake_line(monkeypatch)
    main._reply("tok", text, group_id=G, **kwargs)
    assert len(batches) == 1
    return _texts(batches[0])


def _quota_push(monkeypatch, *errors: Exception) -> None:
    """Every push fails: with ``errors`` in turn, the last one repeated."""
    left = list(errors)

    class Api:
        def __init__(self, _client):
            pass

        def push_message(self, *_a, **_k):
            raise left.pop(0) if len(left) > 1 else left[0]

    class Client:
        def __init__(self, _cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(reminder_push, "ApiClient", Client)
    monkeypatch.setattr(reminder_push, "MessagingApi", Api)
    monkeypatch.setattr(reminder_push, "_line_access_token", lambda: "x")
    monkeypatch.setattr(reminder_push.time, "sleep", lambda _s: None)


def _http_error(status: int) -> Exception:
    from linebot.v3.messaging.exceptions import ApiException

    return ApiException(status=status, reason="synthetic")


def test_a_reminder_refused_for_quota_rides_once_on_a_later_reply(monkeypatch):
    rid = _insert("繳電費", _at(15))
    _quota_push(monkeypatch, _http_error(429))
    _clock(monkeypatch, _at(15))
    assert reminder_push.push_reminders() == 0
    _clock(monkeypatch, _at(16, 15))
    reminder_push.push_reminders()  # the cleanup that used to delete it
    assert _status(rid) == "pending"

    _clock(monkeypatch, _at(18))
    texts = _reply(monkeypatch)

    assert texts[0] == "嗨" and len(texts) == 2
    assert "繳電費" in texts[1] and "補送" in texts[1] and " 15:00 " in texts[1]
    assert (_status(rid), _row(rid)["pushed_now"]) == ("done", 1)
    assert _reply(monkeypatch) == ["嗨"]


@pytest.mark.parametrize(
    "errors",
    [
        [_http_error(500)],
        [TimeoutError("synthetic")],
        [TimeoutError("synthetic"), _http_error(429)],
    ],
    ids=["5xx", "timeout", "timeout-then-quota"],
)
def test_a_push_that_may_have_arrived_is_not_sent_again(monkeypatch, errors):
    rid = _insert("打給牙醫", _at(15))
    _quota_push(monkeypatch, *errors)
    _clock(monkeypatch, _at(15))
    reminder_push.push_reminders()
    _clock(monkeypatch, _at(18))
    _control()

    texts = _reply(monkeypatch)

    assert len(texts) == 2 and CONTROL in texts[1]
    assert _row(rid)["pushed_now"] == 0


def test_the_push_itself_may_still_retry_after_an_unknown_outcome(monkeypatch):
    rid = _insert("打給牙醫", _at(15))
    _quota_push(monkeypatch, _http_error(500))
    _clock(monkeypatch, _at(14, 50))
    reminder_push.push_reminders()
    monkeypatch.setattr(reminder_push, "_push_to_group", lambda *_a, **_k: True)
    _clock(monkeypatch, _at(15, 5))

    assert reminder_push.push_reminders() == 1
    assert _status(rid) == "done"


@pytest.mark.parametrize(
    ("moment", "flags"),
    [
        pytest.param(_at(15), {"pushed_now": 1, "status": "done"}, id="already-sent"),
        pytest.param(_at(15), {"status": "cancelled"}, id="cancelled"),
        pytest.param(_at(15), {"pushed_now": 1}, id="sent-but-not-closed"),
        pytest.param(
            _at(15), {"source_kind": "contextual_date_once", "source_ref": "C1:lead:0"}, id="own-same-day-resend"
        ),
        pytest.param(_at(17, 45), {}, id="push-window-still-open"),
        pytest.param(_at(23, 30, -1), {}, id="yesterday"),
        pytest.param(
            _at(15),
            {"push_keep_stage": "1hr", "pushed_1hr": 1, "last_pushed_at": _at(14)},
            id="the-one-push-they-kept-arrived",
        ),
        pytest.param(_at(15), {"source_kind": "calendar_event", "source_ref": "e1"}, id="calendar-mirror"),
    ],
)
def test_not_resent(monkeypatch, moment, flags):
    _insert("打給牙醫", moment, **{k: v for k, v in flags.items() if k in ("source_kind", "source_ref")},
            **{k: v for k, v in flags.items() if k not in ("source_kind", "source_ref")})
    _control()

    items = reminder_push.late_reminders_for_reply(G, 5)

    assert [item["action"] for item in items] == [CONTROL]


def test_the_edges_of_the_window(monkeypatch):
    midnight = _insert("看日出", _at(0))
    just_closed = _insert("收衣服", _at(18) - 901)
    assert [i["reminder_id"] for i in reminder_push.late_reminders_for_reply(G, 5)] == [midnight, just_closed]
    _clock(monkeypatch, _at(0, 0, 1))
    assert reminder_push.late_reminders_for_reply(G, 5) == []


@pytest.mark.parametrize("source_kind", ["schedule_line", "contextual_create_once"])
def test_reminders_from_a_list_or_a_quote_are_resent_too(monkeypatch, source_kind):
    _insert("領藥", _at(10), source_kind=source_kind, source_ref="m1:0")
    _clock(monkeypatch, _at(12))
    memory.delete_stale_pending_reminders()

    assert "領藥" in _reply(monkeypatch)[1]


def test_a_reminder_cancelled_after_its_time_is_not_resent(monkeypatch):
    rid = _insert("拿藥", _at(15))
    _clock(monkeypatch, _at(16, 15))
    memory.delete_stale_pending_reminders()
    assert memory.is_reminder_pending(G, rid)  # the cancel paths read pending rows
    with memory._conn() as c:
        c.execute("UPDATE reminders SET status='cancelled' WHERE reminder_id=?", (rid,))
    _control()

    assert [i["action"] for i in reminder_push.late_reminders_for_reply(G, 5)] == [CONTROL]


@pytest.mark.parametrize("became", ["pending", "done", "cancelled"])
@pytest.mark.parametrize("clock", [(17, 0), (20, 0), (15, 0)], ids=["17:00", "20:00", "tomorrow"])
def test_asking_again_after_the_missed_time_replaces_it(monkeypatch, became, clock):
    """Whatever became of the newer one, the old one never comes back."""
    _insert("拿包裹", _at(15))
    day = 1 if clock == (15, 0) else 0
    _insert("拿包裹", _at(*clock, day), created_at=_at(16, 30), status=became, pushed_now=int(became == "done"))
    _control()
    _clock(monkeypatch, _at(20, 30))

    times = [i["remind_at"] for i in reminder_push.late_reminders_for_reply(G, 5)]
    assert _at(9) in times and _at(15) not in times  # a newer one still unsent is owed itself


def test_a_row_the_fold_absorbed_does_not_speak_for_its_primary(monkeypatch):
    """14:50 refused; 「下午去看牙醫」 (15:00) is folded into it, then 15:00 is refused too."""
    first = _insert("看牙醫", _at(14, 50), kind="clock", created_at=_at(9))
    _quota_push(monkeypatch, _http_error(429))
    _clock(monkeypatch, _at(14, 50))
    reminder_push.push_reminders()
    second = _insert("去看牙醫", _at(15), kind="none", created_at=_at(14, 55), source="下午去看牙醫")
    _clock(monkeypatch, _at(15))
    reminder_push.push_reminders()
    assert (_status(first), _status(second)) == ("pending", "cancelled")

    _clock(monkeypatch, _at(18))
    assert [i["reminder_id"] for i in reminder_push.late_reminders_for_reply(G, 5)] == [first]


def test_next_months_reminder_does_not_replace_todays(monkeypatch):
    _insert("繳電費", _at(15))
    _insert("繳電費", _at(15, 0, 30), created_at=_at(16))
    assert len(reminder_push.late_reminders_for_reply(G, 5)) == 1


def test_a_missed_reminder_never_swallows_a_later_one(monkeypatch):
    """13:00 missed, asked again as 「下午」 (15:00 by default): the 15:00 push still goes out."""
    _insert("倒垃圾", _at(13), kind="clock")
    later = _insert("倒垃圾", _at(15), kind="none", created_at=_at(14, 20))
    pushed = []
    monkeypatch.setattr(reminder_push, "_push_to_group", lambda _g, text, **_k: pushed.append(text) or True)
    _clock(monkeypatch, _at(15))
    reminder_push.push_reminders()

    assert len(pushed) == 1 and " 15:00 " in pushed[0]
    assert _status(later) == "done"


def test_different_errands_at_one_clock_are_all_owed(monkeypatch):
    actions = ["繳電費", "買牛奶", "打給水電師傅"]
    for action in actions:
        _insert(action, _at(9))
    assert [i["action"] for i in reminder_push.late_reminders_for_reply(G, 5)] == actions


def test_a_calendar_mirror_or_another_person_does_not_speak_for_it(monkeypatch):
    _insert("繳電費", _at(15))
    _insert("繳電費", _at(20), created_at=_at(16), user="U_B")
    _insert("繳電費", _at(19), created_at=_at(16), source_kind="calendar_event", source_ref="e9")
    assert len(reminder_push.late_reminders_for_reply(G, 5)) == 1


def test_an_unknown_earlier_stage_does_not_cancel_the_resend(monkeypatch):
    """The two-hour push timed out, the at-time one was refused for quota."""
    _insert("繳電費", _at(15))
    _quota_push(monkeypatch, _http_error(500))
    _clock(monkeypatch, _at(13))
    reminder_push.push_reminders()
    _quota_push(monkeypatch, _http_error(429))
    _clock(monkeypatch, _at(15))
    reminder_push.push_reminders()
    _clock(monkeypatch, _at(18))
    assert "繳電費" in _reply(monkeypatch)[1]


def test_a_reminder_moved_after_an_unknown_push_is_owed_again(monkeypatch):
    rid = _insert("繳電費", _at(12))
    _quota_push(monkeypatch, _http_error(500))
    _clock(monkeypatch, _at(12))
    reminder_push.push_reminders()
    with memory._conn() as c:
        c.execute("UPDATE reminders SET remind_at=? WHERE reminder_id=?", (_at(16), rid))
    _quota_push(monkeypatch, _http_error(429))
    _clock(monkeypatch, _at(16))
    reminder_push.push_reminders()
    _clock(monkeypatch, _at(18))
    assert "繳電費" in _reply(monkeypatch)[1]


def test_a_failed_note_does_not_stop_the_run_and_does_not_resend(monkeypatch):
    for action, user in (("繳電費", "U_A"), ("買牛奶", "U_B")):
        _insert(action, _at(15), user=user)
    _quota_push(monkeypatch, _http_error(500))
    monkeypatch.setattr(memory, "note_push_outcome_unknown", lambda _c: 1 / 0)
    _clock(monkeypatch, _at(15))
    reminder_push.push_reminders()
    _clock(monkeypatch, _at(18))
    _control()
    assert [i["action"] for i in reminder_push.late_reminders_for_reply(G, 5)] == [CONTROL]


def test_a_refused_reply_keeps_it_for_the_next_one(monkeypatch):
    from linebot.v3.messaging.exceptions import ApiException

    _control()
    error = ApiException(status=400, reason="Bad Request")
    error.body = '{"message": "Invalid reply token"}'
    batches = _fake_line(monkeypatch, fail=error)
    try:
        main._reply("tok", "嗨", group_id=G)
    except Exception:
        pass
    assert batches

    assert CONTROL in _reply(monkeypatch)[1]


def test_nothing_is_resent_when_the_answer_itself_is_held_back(monkeypatch):
    rid = _control()
    batches = _fake_line(monkeypatch)
    blocked = "明天帶最新資料 3 份去辦事處"  # the last outbound check empties it
    assert not main._prepare_outbound_text(blocked, source="reply").strip()
    main._reply("tok", blocked, group_id=G)
    assert all(CONTROL not in text for batch in batches for text in _texts(batch))
    assert _status(rid) == "pending"


def test_a_resend_leaves_one_count_in_the_log(monkeypatch, caplog):
    import logging

    _control()
    _insert("接小孩", _at(18))
    # its own older same-day resend is not counted here
    _insert("帶健保卡", _at(12), source_kind="contextual_date_once", source_ref="C1:lead:0")
    with caplog.at_level(logging.INFO):
        _reply(monkeypatch)
    lines = [r.getMessage() for r in caplog.records if "late reminders" in r.getMessage()]
    assert lines == ["late reminders delivered with a reply count=1"]


def test_two_reminders_written_ahead_are_both_owed(monkeypatch):
    _insert("吃藥", _at(8), created_at=_at(7))
    _insert("吃藥", _at(20), created_at=_at(7))

    items = reminder_push.late_reminders_for_reply(G, 5)
    assert [(i["action"], i["remind_at"]) for i in items] == [("吃藥", _at(8))]


def test_two_wordings_of_one_event_are_resent_once(monkeypatch):
    _insert("看牙醫", _at(15))
    _insert("去看牙醫", _at(15), user="U_A", source="下午三點去看牙醫")
    assert len(reminder_push.late_reminders_for_reply(G, 5)) == 1


def test_uncertain_rows_do_not_take_the_places(monkeypatch):
    for index in range(5):
        rid = _insert(f"事項{index}號", _at(8, index), user="U_A")
        item = reminder_push.late_reminders_for_reply(G, 9)[-1]
        assert item["reminder_id"] == rid
        claim = memory.claim_natural_reminder_delivery(
            G, rid, "now", expected_action=item["action"], expected_remind_at=item["remind_at"],
            transport="reply",
        )
        memory.mark_reminder_delivery_claim_uncertain(claim)
    _control()

    assert [i["action"] for i in reminder_push.late_reminders_for_reply(G, 1)] == [CONTROL]


def test_due_now_goes_first_and_a_reply_holds_five_messages(monkeypatch):
    for index, action in enumerate(["買米", "寄信", "澆花", "倒垃圾", "洗車"]):
        _insert(action, _at(8 + index))
    _insert("接小孩", _at(18))

    texts = _reply(monkeypatch)

    assert len(texts) == 5
    assert "接小孩" in texts[1] and "補送" not in texts[1]
    assert all("補送" in text for text in texts[2:])


def test_the_fast_path_never_spends_the_reply_on_late_reminders(monkeypatch):
    _control()
    batches = _fake_line(monkeypatch)

    assert main._try_piggyback_reminders_fast_path("tok", G) is False
    assert batches == []


def test_a_broken_late_lookup_keeps_the_reminders_due_now(monkeypatch):
    _insert("接小孩", _at(18))
    monkeypatch.setattr(memory, "reminders_maybe_delivered", lambda *_a: 1 / 0)
    _control()

    texts = _reply(monkeypatch)
    assert len(texts) == 2 and "接小孩" in texts[1]


def test_the_cleanup_leaves_a_delivery_in_flight(monkeypatch):
    """Claimed at 23:59, cleaned at 00:00, accepted after: marked done, never sent twice."""
    rid = _insert("倒垃圾", _at(15))
    _clock(monkeypatch, _at(23, 59))
    claim = memory.claim_natural_reminder_delivery(
        G, rid, "now", expected_action="倒垃圾", expected_remind_at=_at(15), transport="reply"
    )
    other = _control()
    _clock(monkeypatch, _at(0, 1, 1))
    memory.delete_stale_pending_reminders()
    assert _status(other) == "expired"

    assert memory.finalize_natural_reminder_delivery(claim)
    assert _status(rid) == "done"


def test_the_day_after_it_is_a_record_without_the_message(monkeypatch):
    rid = _insert("繳電費", _at(15), source="家人原話在這裡")
    _clock(monkeypatch, _at(0, 5, 1))
    assert memory.delete_stale_pending_reminders() == 1
    row = _row(rid)
    assert (row["status"], row["action"], row["source_text"]) == ("expired", "繳電費", None)
    # not shown as a plan, and its todo is not taken as already reminded
    assert memory.list_generic_reminders_between(G, _at(0), _at(0, 0, 1)) == []
    assert memory.reminders_between(G, _at(0), _at(0, 0, 1)) == []

    _clock(monkeypatch, _at(16, 0, memory.EXPIRED_GENERIC_KEEP_DAYS))
    memory.delete_stale_pending_reminders()
    with memory._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM reminders WHERE reminder_id=?", (rid,)).fetchone()[0] == 0


def test_a_calendar_mirror_still_expires_after_an_hour():
    rid = _insert("家族聚餐", _at(15), source_kind="calendar_event", source_ref="e1")
    memory.delete_stale_pending_reminders()
    assert _status(rid) == "expired"


def test_a_new_reminder_at_another_clock_is_its_own_row(monkeypatch):
    old = _insert("繳電費", _at(15))
    new = memory.add_reminder(G, "U_A", "繳電費", _at(20))
    assert new != old and _row(new)["remind_at"] == _at(20) and _row(old)["remind_at"] == _at(15)


def test_a_reminder_near_midnight_keeps_its_push_window(monkeypatch):
    rid = _insert("關瓦斯", _at(23, 50))
    _clock(monkeypatch, _at(0, 1, 1))
    memory.delete_stale_pending_reminders()
    assert _status(rid) == "pending"
    _clock(monkeypatch, _at(0, 51, 1))
    memory.delete_stale_pending_reminders()
    assert _status(rid) == "expired"


def test_old_expired_rows_are_left_alone(monkeypatch):
    rid = _insert("很久以前", _at(9, 0, -90), source="舊原話", status="expired")
    memory.delete_stale_pending_reminders()
    assert _status(rid) == "expired"
