"""An unquoted correction moves the one thing it describes, or nothing (2026-12-24)."""

import itertools
import json
import logging
import random
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import calendar_correction as cc
import calendar_db
import line_mentions
import main
import memory

TW = ZoneInfo("Asia/Taipei")
G = "G_CALCORR"
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=TW)  # a Friday


@pytest.fixture
def world(monkeypatch):
    """A fixed clock, the sent replies, and helpers to seed and read back."""
    box = SimpleNamespace(replies=[], kwargs=[], now=NOW, sent=None, stale=False)

    monkeypatch.setattr(main, "_calendar_correction_now", lambda _event: (box.now, box.sent or box.now, box.stale))
    monkeypatch.setattr(calendar_db, "_today_tw", lambda: box.now.date())
    monkeypatch.setattr("time.time", lambda: box.now.timestamp())
    monkeypatch.setattr(main.burst_filter, "cancel_burst", lambda _gid: [])

    def reply(_token, text, **kwargs):
        box.replies.append(str(text))
        box.kwargs.append(kwargs)
        return True

    monkeypatch.setattr(main, "_reply", reply)

    def event(title, day, clock="19:00", people=()):
        event_id = f"e{len(box.events)}"
        with calendar_db._conn() as c:
            c.execute(
                "INSERT INTO events(event_id, group_id, title, event_date, event_time, participants, created_at, status) "
                "VALUES (?,?,?,?,?,?,0,'active')",
                (event_id, G, title, day, clock, json.dumps(list(people), ensure_ascii=False)),
            )
        at = int(datetime.fromisoformat(f"{day}T{clock or '09:00'}").replace(tzinfo=TW).timestamp())
        with memory._conn() as c:
            c.execute(
                "INSERT INTO reminders(group_id, user_id, action, remind_at, created_at, status, source_kind, source_ref, "
                "source_text, mention_aliases) VALUES (?,?,?,?,?,'pending','calendar_event',?,?,?)",
                (G, "__bot__", title, at, 0, event_id, title, json.dumps(list(people), ensure_ascii=False)),
            )
        box.events.append(event_id)
        return event_id

    def plain(action, day, clock="10:00", user="U_X", people=()):
        at = int(datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=TW).timestamp())
        with memory._conn() as c:
            return c.execute(
                "INSERT INTO reminders(group_id, user_id, action, remind_at, created_at, status, source_text, mention_aliases) "
                "VALUES (?,?,?,?,?,'pending',?,?)",
                (G, user, action, at, 0, action, json.dumps(list(people), ensure_ascii=False)),
            ).lastrowid

    def say(text, user="U_X", message_id=None):
        box.count += 1
        ev = SimpleNamespace(
            reply_token="rt",
            source=SimpleNamespace(user_id=user, type="group", group_id=G),
            message=SimpleNamespace(id=message_id or f"m{box.count}", text=text, quoted_message_id=None, mention=None),
        )
        assert main._try_handle_calendar_correction(ev, G, text) is True
        return box.replies[-1]

    def shown(event_id):
        with calendar_db._conn() as c:
            return tuple(c.execute("SELECT title, event_date, event_time FROM events WHERE event_id=?", (event_id,)).fetchone())

    def at(reminder_id):
        with memory._conn() as c:
            action, when = c.execute("SELECT action, remind_at FROM reminders WHERE reminder_id=?", (reminder_id,)).fetchone()
        return action, datetime.fromtimestamp(when, TW).strftime("%Y-%m-%d %H:%M")

    def everything():
        with calendar_db._conn() as c:
            events = c.execute("SELECT event_id, title, event_date, event_time, participants, status FROM events").fetchall()
        with memory._conn() as c:
            reminders = c.execute("SELECT reminder_id, action, remind_at, status, mention_aliases FROM reminders").fetchall()
        return [tuple(r) for r in events], [tuple(r) for r in reminders]

    box.events, box.count = [], 0
    box.event, box.plain, box.say, box.shown, box.at, box.everything = event, plain, say, shown, at, everything
    return box


def reader(today=NOW.date(), names=None, speaker="", stale=False):
    return cc.Reader(
        today=today, names=names or {}, clock_re=main._QUOTED_CORRECTION_CLOCK_RE,
        parse_clock=main._parse_calendar_correction_time,
        nearest_year=lambda day, md: calendar_db.resolve_corrected_date(day, None, md), speaker=speaker, stale=stale,
    )


# ── the bug: somebody else's event ───────────────────────────────────────────


def test_a_shared_family_word_no_longer_moves_another_event(world):
    world.event("媽媽生日聚餐", "2026-11-29", "18:00", ["媽媽"])  # privacy-safe-fixture
    before = world.everything()
    assert "找不到" in world.say("媽媽看牙醫改到禮拜五下午3點")
    assert world.everything() == before


@pytest.mark.parametrize("text", [
    "爸爸看牙醫改到下午3點", "同學看牙醫改到下午3點", "舅媽看牙醫改到下午3點", "台大醫院改到下午3點",
    "明天看牙醫改到下午3點", "媽媽的蛋糕改到下午3點", "媽媽改到下午3點",
])
def test_a_description_that_does_not_fit_changes_nothing(world, text):
    world.event("媽媽看牙醫", "2026-11-25", "10:00", ["媽媽"])
    before = world.everything()
    world.say(text)
    assert world.everything() == before


def test_part_of_the_name_of_somebody_elses_event_is_not_enough(world):
    # D6: nobody named, 「聚餐」 is only part of the title, and it is 媽媽's
    event = world.event("媽媽生日聚餐", "2026-11-25", "18:00", ["媽媽"])  # privacy-safe-fixture
    world.say("聚餐改到晚上8點")
    assert world.shown(event)[2] == "18:00"
    world.say("生日聚餐改到晚上8點")
    assert world.shown(event)[2] == "20:00"


def test_the_one_whose_event_it_is_may_use_part_of_the_name(world):
    event = world.event("測試成員甲生日聚餐", "2026-11-25", "18:00", ["測試成員甲"])  # privacy-safe-fixture
    world.say("聚餐改到晚上8點", user="U_TEST_B")
    assert world.shown(event)[2] == "18:00"
    world.say("聚餐改到晚上8點", user="U_TEST_A")
    assert world.shown(event)[2] == "20:00"


def test_the_familys_dinner_is_not_one_persons(world):
    event = world.event("全家聚餐", "2026-11-25")
    world.say("媽媽聚餐改到晚上8點")
    assert world.shown(event)[2] == "19:00"


def test_mother_alone_is_not_the_aunt(world):
    aunt = world.event("舅媽生日聚餐", "2026-11-24", "18:00")  # privacy-safe-fixture
    world.say("媽的生日聚餐改到晚上7點")
    assert world.shown(aunt)[2] == "18:00"
    mother = world.event("媽媽生日聚餐", "2026-11-26", "18:00", ["媽媽"])  # privacy-safe-fixture
    world.say("媽的生日聚餐改到晚上7點")
    assert (world.shown(aunt)[2], world.shown(mother)[2]) == ("18:00", "19:00")


def test_a_role_and_the_members_own_name_are_one_person(world, monkeypatch):
    monkeypatch.setattr(line_mentions, "configured_family_alias_mapping", lambda **_k: {"媽媽": "測試成員甲", "測試成員甲": "測試成員甲"})
    event = world.event("回診", "2026-11-25", "10:00", ["測試成員甲"])  # privacy-safe-fixture
    world.say("爸爸回診改到下午2點")
    assert world.shown(event)[2] == "10:00"
    world.say("媽媽回診改到下午2點")
    assert world.shown(event)[2] == "14:00"


@pytest.mark.parametrize("text", [
    "我媽的回診改到下午2點", "我媽更正：回診是下午2點", "我媽的回診更正：回診改到下午2點", "更正：我媽的回診是下午2點",
    "我老公的回診改到下午2點", "我的回診改到下午2點", "我回診改到下午2點", "媽媽剛剛打錯了，更正：回診是下午2點",
    "測試成員乙更正：回診是下午2點",
])
@pytest.mark.parametrize("user", ["U_TEST_A", "U_TEST_B", "U_X"])
def test_the_first_person_and_a_named_speaker_stop_the_message(world, text, user):  # D10
    world.event("回診", "2026-11-25", "10:00", ["測試成員甲"])  # privacy-safe-fixture
    world.event("媽媽回診", "2026-11-26", "10:00", ["媽媽"])  # privacy-safe-fixture
    before = world.everything()
    assert "不確定是哪一位" in world.say(text, user=user)
    assert world.everything() == before


@pytest.mark.parametrize("text", [
    "我把聚餐改到晚上8點了", "我剛剛打錯了，更正：聚餐是晚上8點", "幫我把聚餐改到晚上8點", "請幫我們把聚餐改到晚上8點",
    "我們的聚餐改到晚上8點", "@咪寶 聚餐改到晚上8點", "聚餐就先改到晚上8點吧", "更正：聚餐改到晚上8點", "聚餐時間更改到晚上8點",
    "更正，聚餐晚上8點", "不好意思，聚餐改到晚上8點", "原本後天的聚餐改到晚上8點",
    "跟大家說一下，聚餐改到晚上8點", "各位，後天的聚餐改到晚上8點喔！", "聚餐，改到晚上8點", "餐廳說的聚餐，聚餐改到晚上8點",
])
def test_everyday_ways_to_say_it_still_work(world, text):
    event = world.event("全家聚餐", "2026-11-22")
    assert world.say(text).startswith("已更正：")
    assert world.shown(event) == ("全家聚餐", "2026-11-22", "20:00")  # privacy-safe-fixture


def test_two_people_in_one_description(world):
    event = world.event("媽媽爸爸回診", "2026-11-25", "10:00", ["媽媽", "爸爸"])  # privacy-safe-fixture
    world.say("媽媽和爸爸的回診改到下午2點")
    assert world.shown(event)[2] == "14:00"


def test_who_called_is_not_part_of_the_name(world):
    event = world.event("看牙醫", "2026-11-25", "10:00")
    world.say("牙醫說要改到下午3點")
    assert world.shown(event)[2] == "15:00"


@pytest.mark.parametrize("text", ["媽媽，聚餐改到晚上8點", "我問過了，聚餐改到晚上8點", "昨天那場沒去成，聚餐改到晚上8點"])
def test_a_person_or_a_day_before_the_comma_still_counts(world, text):
    event = world.event("全家聚餐", "2026-11-22")
    world.say(text)
    assert world.shown(event)[2] == "19:00"


# ── more than one ────────────────────────────────────────────────────────────


def test_two_that_fit_are_listed_and_neither_moves(world):
    world.event("全家打球", "2026-11-21", "18:00")
    world.event("全家打球", "2027-01-09", "18:00")
    before = world.everything()
    reply = world.say("羽球改到晚上7點")
    assert "• 11/21 18:00 全家打球\n• 2027/1/9 18:00 全家打球" in reply
    assert world.everything() == before
    assert not isinstance(reply, line_mentions.AllowsMemberMention)


def test_a_day_picks_one_of_two(world):
    first, second = world.event("全家打球", "2026-11-21", "18:00"), world.event("全家打球", "2026-11-28", "18:00")
    world.say("明天的羽球改到晚上7點")
    assert (world.shown(first)[2], world.shown(second)[2]) == ("19:00", "18:00")


def test_said_on_that_weekday_both_weeks_count(world):  # D7
    first, second = world.event("全家打球", "2026-11-20", "18:00"), world.event("全家打球", "2026-11-27", "18:00")
    assert "不只一個" in world.say("禮拜五的羽球改到晚上7點")
    assert (world.shown(first)[2], world.shown(second)[2]) == ("18:00", "18:00")


# ── days ─────────────────────────────────────────────────────────────────────

SUN, THU = date(2026, 11, 29), date(2026, 12, 31)


@pytest.mark.parametrize(("today", "words", "expected"), [
    (SUN, "這週日", "2026-11-29"), (SUN, "週日", "2026-12-06"), (SUN, "下週日", "2026-12-06"), (SUN, "下下週一", "2026-12-07"),
    (THU, "這週五", "2027-01-01"), (THU, "下週一", "2027-01-04"), (THU, "禮拜四", "2027-01-07"), (THU, "星期天", "2027-01-03"),
    (THU, "明天", "2027-01-01"), (THU, "大後天", "2027-01-03"), (THU, "十天後", "2027-01-10"), (THU, "3天後", "2027-01-03"),
    (THU, "2027年1月9日", "2027-01-09"), (THU, "2027/1/9(六)", "2027-01-09"), (THU, "1/9 週六", "2027-01-09"),
    (THU, "1月9號", "2027-01-09"), (THU, "2027.1.9", "2027-01-09"),
])
def test_new_days_by_hand(today, words, expected):
    days = cc.read_days(cc.nfkc(words), reader(today), event_day="2027-01-02")
    assert (days.status, [d.isoformat() for d in days.days]) == ("ok", [expected])


@pytest.mark.parametrize("words", [
    "12號", "下個月5號", "月底", "週末", "這週", "下禮拜", "後天，不是明天", "2/30", "1/9(日)", "每週三", "兩週後", "早一點", "下次", "13/1",
    "十二月五號", "昨天", "上週五", "上禮拜", "3天前", "11/19", "明後天", "過年", "500天後", "跨年",
])
def test_a_new_day_that_cannot_be_told_changes_nothing_not_even_the_time(world, words):
    world.event("全家聚餐", "2026-11-22")
    before = world.everything()
    reply = world.say(f"聚餐改到{words}晚上8點")
    assert world.everything() == before
    assert "沒有更改" in reply


@pytest.mark.parametrize("words", ["上禮拜", "上週五", "昨天", "下禮拜", "12號", "每週三", "2/30", "3天前"])
def test_a_described_day_that_does_not_fit_moves_nothing(world, words):
    world.event("全家聚餐", "2026-11-22")
    before = world.everything()
    world.say(f"{words}的聚餐改到晚上8點")
    assert world.everything() == before


@pytest.mark.parametrize(("event_day", "text", "expected"), [
    ("2027-01-08", "1/8的旅行改成1/9", "2027-01-09"),
    ("2027-08-20", "旅行改成6/1", "2027-06-01"),
    ("2027-06-01", "2027年6月1日的旅行改成6月2日", "2027-06-02"),
    ("2027-06-01", "2027/6/1的旅行改成6/2", "2027-06-02"),
    ("2026-12-31", "旅行改成1/1", "2027-01-01"),
    ("2026-12-25", "12/25(五)的旅行改到12/26(六)", "2026-12-26"),
])
def test_the_year_nobody_wrote(world, event_day, text, expected):  # D8
    event = world.event("旅行", event_day, "08:00")
    world.say(text)
    assert world.shown(event)[1] == expected


def test_too_far_without_a_year_is_refused(world):
    event = world.event("旅行", "2027-08-20", "08:00")
    assert "太遠" in world.say("旅行改到12/1")
    assert world.shown(event)[1] == "2027-08-20"


def test_the_day_of_the_message_counts_not_the_day_it_is_read(world):
    event = world.event("全家聚餐", "2027-01-01")
    world.sent, world.now = datetime(2026, 12, 31, 23, 59, 30, tzinfo=TW), datetime(2027, 1, 1, 0, 0, 30, tzinfo=TW)
    world.say("明天的聚餐改到晚上8點")
    assert world.shown(event)[2] == "20:00"


def test_an_old_message_no_longer_knows_tomorrow(world):
    event = world.event("全家聚餐", "2026-11-21")
    world.stale = True
    world.say("明天的聚餐改到晚上8點")
    world.say("聚餐改到明天晚上8點")
    assert world.shown(event) == ("全家聚餐", "2026-11-21", "19:00")  # privacy-safe-fixture
    world.say("11/21的聚餐改到晚上8點")  # privacy-safe-fixture
    assert world.shown(event)[2] == "20:00"


def test_an_event_timestamp_decides_what_is_old():
    now = datetime.now(TW)
    for hours, stale in ((1, False), (25, True)):
        sent = int((now - timedelta(hours=hours)).timestamp() * 1000)
        assert main._calendar_correction_now(SimpleNamespace(timestamp=sent))[2] is stale
    assert main._calendar_correction_now(SimpleNamespace())[2] is False


# ── times ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("text", "expected"), [
    ("聚餐改到明晚8點", ("2026-11-21", "20:00")), ("聚餐改到今晚8點", ("2026-11-20", "20:00")),  # privacy-safe-fixture
    ("聚餐改到明早8點", ("2026-11-21", "08:00")), ("聚餐改到晚上7點到9點", ("2026-11-22", "19:00")),  # privacy-safe-fixture
    ("8點的聚餐改到明天", ("2026-11-21", "19:00")), ("聚餐改到明天晚上", ("2026-11-21", "19:00")),  # privacy-safe-fixture
    ("聚餐，更正為1830", ("2026-11-22", "18:30")), ("聚餐改成18:30", ("2026-11-22", "18:30")),  # privacy-safe-fixture
])
def test_times(world, text, expected):
    event = world.event("全家聚餐", "2026-11-22")
    world.say(text)
    assert world.shown(event)[1:] == expected


@pytest.mark.parametrize("text", [
    "聚餐改在101", "聚餐改到201教室", "聚餐改成7點，不是8點", "聚餐改到明天下午", "聚餐改早一點，改成早一點", "聚餐改到今天早上8點",
    "聚餐改到晚上12點",
])
def test_times_that_are_not_clear_change_nothing(world, text):
    event = world.event("全家聚餐", "2026-11-22")
    world.say(text)
    assert world.shown(event) == ("全家聚餐", "2026-11-22", "19:00")  # privacy-safe-fixture


# ── names ────────────────────────────────────────────────────────────────────


def test_a_new_name_keeps_the_people(world):
    event = world.event("全家打球", "2026-11-22", "18:00", ["測試成員甲", "測試成員乙"])
    assert "全家羽球" in world.say("更正：打球是羽球")
    events, reminders = world.everything()
    assert world.shown(event) == ("全家羽球", "2026-11-22", "18:00")
    assert json.loads(events[0][4]) == ["測試成員甲", "測試成員乙"] == json.loads(reminders[0][4])


@pytest.mark.parametrize("name", [
    "取消", "線上", "視訊", "在家吃", "外帶", "下次", "別家了", "這個", "時間", "下次再說", "媽媽請客", "不去了", "延期", "3號場", "台北，記得帶傘",
])
def test_these_are_no_names(world, name):
    event = world.event("全家聚餐", "2026-11-22")
    world.say(f"聚餐改成{name}")
    assert world.shown(event)[0] == "全家聚餐"


def test_a_time_change_never_changes_the_name(world):  # D9
    event = world.event("全家打球", "2026-11-21", "18:00")
    world.say("明天羽球，更正為1600")
    assert world.shown(event) == ("全家打球", "2026-11-21", "16:00")


# ── plain reminders: exactly one (Andrew 2026-12-24) ─────────────────────────


def test_the_only_plain_reminder_that_fits_moves(world):
    one, other = world.plain("倒垃圾", "2026-11-21", "20:00"), world.plain("繳電費", "2026-11-21", "20:00")
    reply = world.say("倒垃圾改到晚上9點")
    assert reply.startswith("已更新提醒") and "倒垃圾" in reply
    assert world.at(one) == ("倒垃圾", "2026-11-21 21:00") and world.at(other)[1] == "2026-11-21 20:00"
    assert world.kwargs[-1]["primary_reminder_ref"] == {"reminder_id": one}


def test_two_plain_reminders_that_fit_stay(world):
    world.plain("倒垃圾", "2026-11-21", "20:00"), world.plain("倒垃圾", "2026-11-24", "20:00")
    before = world.everything()
    assert "沒辦法確定是哪一筆" in world.say("倒垃圾改到晚上9點")
    assert world.everything() == before


@pytest.mark.parametrize(("actions", "text"), [
    (["午餐後吃藥"], "午餐改到下午2點"),
    (["看牙醫", "看牙醫（前一天提醒）"], "看牙醫改到下午3點"),
    (["看牙醫（前一天提醒）"], "看牙醫改到下午3點"),
    (["媽媽看牙醫"], "爸爸看牙醫改到下午3點"),
    (["媽媽看牙醫"], "我媽看牙醫改到下午3點"),
])
def test_a_plain_reminder_that_is_not_quite_it_stays(world, actions, text):
    for n, action in enumerate(actions):
        world.plain(action, f"2026-11-{25 - n}")
    before = world.everything()
    world.say(text)
    assert world.everything() == before


def test_an_event_is_preferred_and_its_mirror_is_no_plain_reminder(world):
    event, plain = world.event("看牙醫", "2026-11-25", "10:00"), world.plain("看牙醫", "2026-11-26")
    world.say("看牙醫改到下午3點")
    assert world.shown(event)[2] == "15:00" and world.at(plain)[1] == "2026-11-26 10:00"


def test_a_nameless_event_next_to_that_persons_own_reminder_is_not_guessed(world):
    world.event("聚餐", "2026-11-22"), world.plain("媽媽聚餐", "2026-11-23", "18:00")  # privacy-safe-fixture
    before = world.everything()
    assert "沒辦法確定" in world.say("媽媽聚餐改到晚上8點")
    assert world.everything() == before


def test_the_same_message_delivered_twice_changes_once(world):
    one = world.plain("倒垃圾", "2026-11-21", "20:00")
    world.say("明天倒垃圾改到後天晚上9點", message_id="same")
    first = world.everything()
    assert world.say("明天倒垃圾改到後天晚上9點", message_id="same").startswith("已更新提醒")
    assert world.everything() == first and world.at(one)[1] == "2026-11-22 21:00"


def test_reading_the_reminders_never_cleans_them_up(world):
    world.plain("澆花", "2026-11-21"), world.plain("澆花", "2026-11-21")
    before = world.everything()
    world.say("回診改到下午2點")
    assert world.everything() == before


# ── failures and the log ─────────────────────────────────────────────────────


@pytest.mark.parametrize("broken", [
    (calendar_db, "list_upcoming"), (memory, "list_pending_reminders_full"), (calendar_db, "event_shown_title"),
    (line_mentions, "configured_family_alias_mapping"), (memory, "get_reminder_reschedule_log"),
    (calendar_db, "correct_event_and_reminder_by_id"), (memory, "reschedule_generic_reminder"),
])
def test_anything_that_breaks_writes_nothing_and_still_answers(world, monkeypatch, caplog, broken):
    world.event("全家打球", "2026-11-22"), world.event("全家打球", "2026-11-23"), world.event("全家聚餐", "2026-11-22")
    world.plain("倒垃圾", "2026-11-21", "20:00")
    before = world.everything()

    def boom(*_a, **_k):
        raise RuntimeError("羽球 聚餐 倒垃圾")

    text = {"event_shown_title": "羽球改到晚上8點", "correct_event_and_reminder_by_id": "聚餐改到晚上8點"}.get(broken[1], "倒垃圾改到晚上8點")
    monkeypatch.setattr(*broken, boom)
    with caplog.at_level(logging.DEBUG):
        assert "這次沒有更改" in world.say(text)
    assert world.everything() == before
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "RuntimeError" in logged and not any(w in logged for w in ("羽球", "聚餐", "倒垃圾"))


@pytest.mark.parametrize("text", [
    "聚餐改到晚上8點", "聚餐改成吃火鍋", "羽球改到晚上8點", "回診改到晚上8點", "聚餐改到昨天", "倒垃圾改到晚上8點", "我媽的聚餐改到晚上8點",
])
def test_no_log_line_holds_the_words(world, caplog, text):
    world.event("全家聚餐", "2026-11-22"), world.event("全家打球", "2026-11-22"), world.event("全家打球", "2026-11-23")
    world.plain("倒垃圾", "2026-11-21", "20:00")
    with caplog.at_level(logging.DEBUG):
        world.say(text, user="U_TEST_A")
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "calendar correction handled" in logged
    assert not any(w in logged for w in (text, "聚餐", "羽球", "打球", "火鍋", "倒垃圾", "回診", "測試成員", "U_TEST_A"))


# ── every combination: who × what × when × new ───────────────────────────────


def test_no_combination_moves_anything_but_the_one_described(world):
    """Seeded once; whatever is said, at most the described thing changes, and only to the value said."""
    ids = {
        ("媽媽", "牙"): world.event("媽媽看牙醫", "2026-11-24", "10:00", ["媽媽"]),
        ("爸爸", "牙"): world.event("爸爸看牙醫", "2026-11-25", "10:00", ["爸爸"]),
        ("媽媽", "餐"): world.event("媽媽生日聚餐", "2026-11-28", "18:00", ["媽媽"]),  # privacy-safe-fixture
        ("全家", "餐"): world.event("全家聚餐", "2026-11-22", "19:00"),  # privacy-safe-fixture
        ("阿姨", "餐"): world.event("阿姨聚餐", "2026-11-26", "19:00"),  # privacy-safe-fixture
        ("全家", "球"): world.event("全家打球", "2026-11-23", "18:00"),
    }
    whos = ["", "媽媽", "爸爸", "媽的", "姊姊", "阿姨", "同學", "全家", "我媽的", "我們的"]
    whats = {"看牙醫": "牙", "洗牙": "牙", "聚餐": "餐", "生日聚餐": "餐", "羽球": "球", "回診": "", "蛋糕": ""}
    whens = ["", "明天", "11/24的", "下週三", "上週的", "這週日的"]
    news = [("改到晚上9點", "21:00", None), ("改到12/3晚上9點", "21:00", "2026-12-03"), ("改成昨天", None, None), ("改到公司", None, None)]
    rng = random.Random(20261224)
    combos = list(itertools.product(whens, whos, whats, news))
    rng.shuffle(combos)
    start = {i: world.shown(i) for i in ids.values()}
    moved = 0
    for when, who, what, (new, clock, day) in combos[:700]:
        with calendar_db._conn() as c:
            for i, (title, event_day, event_clock) in start.items():
                c.execute("UPDATE events SET title=?, event_date=?, event_time=? WHERE event_id=?", (title, event_day, event_clock, i))
        text = f"{when}{who}{what}{new}"
        world.say(text)
        changed = [i for i in start if world.shown(i) != start[i]]
        assert len(changed) <= 1, text
        if not changed:
            continue
        moved += 1
        (owner, kind), = [key for key, i in ids.items() if i == changed[0]]
        title, event_day, event_clock = start[changed[0]]
        assert clock and world.shown(changed[0]) == (title, day or event_day, clock), text
        assert whats[what] == kind and not who.startswith("我媽"), text
        named = {"媽的": "媽媽", "我們的": "全家"}.get(who, who)
        assert named in ("", owner), text
        assert not when or date.fromisoformat(event_day) in {
            "明天": {date(2026, 11, 21)}, "11/24的": {date(2026, 11, 24)}, "下週三": {date(2026, 11, 25)}, "上週的": set(),
            "這週日的": {date(2026, 11, 22)},
        }[when], text
    assert moved > 15
