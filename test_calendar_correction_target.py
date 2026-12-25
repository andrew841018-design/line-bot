"""An unquoted correction moves the one thing it describes, or nothing (2026-12-24)."""

import itertools
import json
import logging
import random
import re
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
    real_answer = main._calendar_correction_answer

    def answer(*args):
        box.status, box.why = "error", ""
        result = real_answer(*args)
        box.status, box.why = result[0], result[1]
        return result

    monkeypatch.setattr(main, "_calendar_correction_answer", answer)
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

    def say(text, user="U_X", message_id=None, broken=False):
        box.count += 1
        ev = SimpleNamespace(
            reply_token="rt",
            source=SimpleNamespace(user_id=user, type="group", group_id=G),
            message=SimpleNamespace(id=message_id or f"m{box.count}", text=text, quoted_message_id=None, mention=None),
        )
        assert main._try_handle_calendar_correction(ev, G, text) is True
        # "nothing changed" must be a decision, never a crash that also changes nothing
        assert broken == (box.status in {"error", "unavailable", "invalid"}), (text, box.status, box.why)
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
    days = cc.read_days(cc.nfkc(words), reader(today), event_day=today.isoformat())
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
        assert "這次沒有更改" in world.say(text, broken=True)
    assert world.everything() == before
    logged = caplog.text  # with any traceback
    assert "RuntimeError" in logged and not any(w in logged for w in ("羽球", "聚餐", "倒垃圾"))


@pytest.mark.parametrize("text", [
    "聚餐改到晚上8點", "聚餐改成吃火鍋", "羽球改到晚上8點", "回診改到晚上8點", "聚餐改到昨天", "倒垃圾改到晚上8點", "我媽的聚餐改到晚上8點",
])
def test_no_log_line_holds_the_words(world, caplog, text):
    world.event("全家聚餐", "2026-11-22"), world.event("全家打球", "2026-11-22"), world.event("全家打球", "2026-11-23")
    world.plain("倒垃圾", "2026-11-21", "20:00")
    with caplog.at_level(logging.DEBUG):
        world.say(text, user="U_TEST_A")
    logged = caplog.text  # with any traceback
    assert "calendar correction handled" in logged
    assert not any(w in logged for w in (text, "聚餐", "羽球", "打球", "火鍋", "倒垃圾", "回診", "測試成員", "U_TEST_A"))


# ── 2026-12-24 post-review: the new value is one clause of days, times and filler ──


@pytest.mark.parametrize("text", [
    "聚餐改到晚上8點，明天記得帶禮物", "聚餐改到晚上8點，週五前回覆我", "聚餐改到晚上8點，2/3的人可以", "聚餐改到週六，我6點去接媽媽",  # privacy-safe-fixture
    "聚餐改到週六，羽球改到晚上8點", "聚餐改到晚上8點\n羽球改到明天", "聚餐改到晚上8點 還有明天要倒垃圾", "聚餐改到11/24，看牙醫改到晚上8點",  # privacy-safe-fixture
    "聚餐改到明天早上晚上8點", "聚餐改到晚上零點", "聚餐改到明天半夜12點", "聚餐改到12/5-12/6", "聚餐改到12/5-6", "聚餐改到禮拜三點",  # privacy-safe-fixture
    "聚餐改到兩三天後", "聚餐改到十五六天後", "聚餐改到一百二十天後", "聚餐改到3-4天後", "聚餐改成一百天後", "聚餐改到幾天後",
    "聚餐改到三五天後", "聚餐改到晚上9點到7點", "聚餐改到晚上8點，改到明天",
    "聚餐改成六個人", "聚餐改成兩桌", "聚餐改成老地方", "聚餐改成照舊", "聚餐改成包廂", "聚餐改成大安運動中心", "聚餐改成你們決定", "聚餐改成平日",
    "中午的聚餐改到下午2點", "早上的聚餐改到晚上8點", "聚餐改到11點到下午2點",
])
def test_anything_mixed_or_unreadable_changes_nothing(world, text):
    world.event("全家聚餐", "2026-11-22")
    world.event("全家打球", "2026-11-23", "18:00")
    world.event("看牙醫", "2026-11-25", "10:00")
    before = world.everything()
    assert "沒有更改" in world.say(text) or "找不到" in world.replies[-1]
    assert world.everything() == before


@pytest.mark.parametrize(("text", "expected"), [
    ("聚餐改到明天下午大約3點", ("2026-11-21", "15:00")), ("聚餐改到明天下午，3點", ("2026-11-21", "15:00")),  # privacy-safe-fixture
    ("聚餐改到明天晚上大概8點", ("2026-11-21", "20:00")), ("聚餐改到晚上的8點", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("聚餐改到8點晚上", ("2026-11-22", "20:00")), ("聚餐改到7點半到晚上9點", ("2026-11-22", "19:30")),  # privacy-safe-fixture
    ("聚餐改到晚上8點 10個人", ("2026-11-22", "20:00")), ("聚餐改到晚上8點2個人", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("聚餐改到明天晚上8點線上聊", ("2026-11-21", "20:00")), ("聚餐改到明天晚上8點人都要到", ("2026-11-21", "20:00")),  # privacy-safe-fixture
    ("聚餐改到明天晚上7點 2樓包廂", ("2026-11-21", "19:00")), ("聚餐改到晚上8點路口見", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("聚餐改到明天，晚上8點見", ("2026-11-21", "20:00")), ("聚餐改到11/28晚上6點，地點鼎泰豐", ("2026-11-28", "18:00")),  # privacy-safe-fixture
    ("聚餐改到晚上8點，地點改在鼎泰豐", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("聚餐改到十二天後", ("2026-12-02", "19:00")), ("晚上的聚餐改到明天", ("2026-11-21", "19:00")),  # privacy-safe-fixture
    ("聚餐提前改到晚上6點", ("2026-11-22", "18:00")), ("聚餐延後改到晚上8點", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("聚餐延期改到11/28", ("2026-11-28", "19:00")), ("聚餐臨時改到晚上8點", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("聚餐確定改到晚上8點", ("2026-11-22", "20:00")), ("聚餐由星期日改到星期六", ("2026-11-21", "19:00")),  # privacy-safe-fixture
    ("通知：聚餐改到晚上8點", ("2026-11-22", "20:00")), ("聚餐時間有變，改到晚上8點", ("2026-11-22", "20:00")),  # privacy-safe-fixture
    ("我們家聚餐改到晚上8點", ("2026-11-22", "20:00")), ("更正一下 聚餐晚上8點", ("2026-11-22", "20:00")),  # privacy-safe-fixture
])
def test_the_same_thing_said_in_other_ways(world, text, expected):
    event = world.event("全家聚餐", "2026-11-22")
    assert world.say(text).startswith(f"已更正：{expected[0]} {expected[1]} ")
    assert world.shown(event) == ("全家聚餐", *expected)


def test_a_weekday_that_could_be_two_weeks_is_not_guessed(world):
    event = world.event("全家聚餐", "2026-12-12")
    world.say("12/12(六)的聚餐改到週日")
    assert world.shown(event)[1] == "2026-12-12"
    world.say("12/12(六)的聚餐改到12/13(日)")
    assert world.shown(event)[1] == "2026-12-13"
    near = world.event("看牙醫", "2026-11-25", "10:00")
    world.say("看牙醫改到禮拜五")
    assert world.shown(near)[1] == "2026-11-27"


@pytest.mark.parametrize("text", [
    "幫我媽把看牙醫改到下午3點", "幫我媽的看牙醫改到下午3點", "請幫我爸看牙醫改到下午3點", "請幫我老公看牙醫改到下午3點", "我先生看牙醫改到下午3點",
])
@pytest.mark.parametrize("user", ["U_TEST_A", "U_TEST_B", "U_X"])
def test_helping_my_mother_still_says_my(world, text, user):  # D10
    for n, who in enumerate(("媽媽", "爸爸", "老公")):
        world.event(f"{who}看牙醫", f"2026-11-{25 + n}", "10:00", [who])
    world.event("看牙醫", "2026-11-29", "10:00")
    before = world.everything()
    assert "不確定是哪一位" in world.say(text, user=user)
    assert world.everything() == before


@pytest.mark.parametrize("who", ["全家", "我們的", "大家的"])
def test_ours_is_not_the_classmates(world, who):
    classmates = world.event("同學聚餐", "2026-11-24", "18:00")  # privacy-safe-fixture
    world.say(f"{who}聚餐改到晚上8點")
    assert world.shown(classmates)[2] == "18:00"
    ours = world.event("全家聚餐", "2026-11-22")
    world.say(f"{who}聚餐改到晚上8點")
    assert (world.shown(classmates)[2], world.shown(ours)[2]) == ("18:00", "20:00")


def test_the_name_in_the_title_comes_before_who_takes_part(world):
    event = world.event("媽媽生日聚餐", "2026-11-25", "18:00", ["媽媽", "爸爸"])  # privacy-safe-fixture
    world.say("爸爸生日聚餐改到晚上8點")
    assert world.shown(event)[2] == "18:00"
    world.say("媽媽生日聚餐改到晚上8點")
    assert world.shown(event)[2] == "20:00"


def test_two_people_are_not_one_of_them(world):
    event = world.event("爸爸回診", "2026-11-25", "10:00", ["爸爸"])  # privacy-safe-fixture
    world.say("爸媽回診改到下午2點")
    assert world.shown(event)[2] == "10:00"


def test_the_half_of_the_day_picks_one_of_two(world):
    noon, night = world.event("全家聚餐", "2026-11-22", "12:00"), world.event("全家聚餐", "2026-11-22", "19:00")  # privacy-safe-fixture
    world.say("中午的聚餐改到下午1點")
    assert (world.shown(noon)[2], world.shown(night)[2]) == ("13:00", "19:00")


def test_the_same_message_twice_does_not_go_on_to_a_reminder(world):
    event, plain = world.event("看牙醫", "2026-11-21", "19:00"), world.plain("看牙醫", "2026-11-21", "18:00")
    world.say("明天看牙醫改到後天", message_id="same")
    after = world.everything()
    assert "沒辦法確定是哪一筆" in world.say("明天看牙醫改到後天", message_id="same")
    assert world.everything() == after
    assert world.shown(event)[1] == "2026-11-22" and world.at(plain)[1] == "2026-11-21 18:00"


def test_a_plain_reminder_keeps_its_words(world):
    one = world.plain("吃藥", "2026-11-21")
    world.say("吃藥改成飯後")
    world.say("更正：吃藥是量血壓")
    assert world.at(one)[0] == "吃藥"


def test_a_plain_reminder_is_found_with_the_reading_that_works(world):
    one = world.plain("倒垃圾", "2026-11-21", "20:00")
    world.say("倒垃圾更正：時間是晚上9點")
    assert world.at(one)[1] == "2026-11-21 21:00"


def test_an_event_without_a_time_does_not_swallow_the_afternoon(world):
    event = world.event("旅行", "2026-11-25", None)
    assert "沒有更改" in world.say("旅行改到明天下午")
    assert world.shown(event) == ("旅行", "2026-11-25", None)
    world.say("旅行改到明天")
    assert world.shown(event) == ("旅行", "2026-11-21", None)


def test_past_midnight_without_a_time(world):
    event = world.event("旅行", "2027-01-05", None)
    world.sent, world.now = datetime(2026, 12, 31, 23, 59, tzinfo=TW), datetime(2027, 1, 1, 0, 1, tzinfo=TW)
    world.say("旅行改到今天")
    assert world.shown(event)[1] == "2027-01-05"


@pytest.mark.parametrize(("status", "words"), [
    ("terminal", "已經送出或結束"), ("conflict", "會和另一筆行程重複"), ("ambiguous", "提醒對不起來"), ("mirror_missing", "提醒對不起來"),
    ("busy", "正在推送中"), ("invalid", "請稍後再試"), ("not_found", "請稍後再試"), ("unavailable", "請稍後再試"),
])
def test_every_way_a_write_is_refused_has_its_own_words(world, monkeypatch, status, words):
    world.event("全家聚餐", "2026-11-22")
    monkeypatch.setattr(calendar_db, "correct_event_and_reminder_by_id", lambda *_a, **_k: {"status": status})
    assert words in world.say("聚餐改到晚上8點", broken=status in {"invalid", "unavailable"})


def test_a_badminton_event_whose_reminder_went_out_says_so(world):
    event = world.event("全家打球", "2026-11-22", "18:00")
    with memory._conn() as c:
        c.execute("UPDATE reminders SET status='expired' WHERE source_ref=?", (event,))
    assert "已經送出或結束" in world.say("羽球改到晚上7點")
    assert world.shown(event)[2] == "18:00"


def test_the_list_that_goes_out_is_never_dropped_or_logged(world, caplog):
    world.event("帶最新資料開會", "2026-11-25"), world.event("帶最新資料開會", "2026-11-26")
    with caplog.at_level(logging.DEBUG):
        reply = world.say("開會改到晚上8點")
        assert main._prepare_outbound_text(reply) == reply
    assert "不只一個行程" in reply and "最新資料" not in reply
    assert "最新資料" not in caplog.text


def test_a_very_long_message_is_not_read(world):
    world.event("全家聚餐", "2026-11-22")
    before = world.everything()
    world.say("聚餐" + "1" * 4900 + "改到晚上8點")
    assert world.everything() == before
    assert cc.cuts("聚餐" + "啊" * 300 + "改到晚上8點", reader()) == []


def test_names_that_look_like_dates(world):
    japan, repair = world.event("日本料理", "2026-11-22"), world.plain("車子維修", "2026-11-24")
    meeting = world.event("線上週會", "2026-11-25", "10:00")
    world.say("11/22日本料理改到晚上8點")
    world.say("車子維修改到下午3點")
    world.say("線上週會改到下午2點")
    assert (world.shown(japan)[2], world.at(repair)[1], world.shown(meeting)[2]) == ("20:00", "2026-11-24 15:00", "14:00")


def test_a_reminder_of_the_day_before_stays_with_its_task(world):
    world.plain("看牙醫", "2026-11-25"), world.plain("看牙醫（前一天提醒）", "2026-11-24")
    before = world.everything()
    world.say("11/25看牙醫改到下午3點")
    world.say("11/24看牙醫改到下午3點")
    assert world.status == "plain_guarded" and world.everything() == before


def test_the_events_own_reminder_is_not_a_second_one(world):
    event = world.event("聚餐", "2026-11-22")
    world.say("媽媽聚餐改到晚上8點")
    assert world.shown(event)[2] == "20:00"


def test_the_events_reminder_moves_with_it(world):
    world.event("全家聚餐", "2026-11-28")
    before = world.everything()[1][0][2]
    world.say("聚餐改到12/5晚上8點")  # privacy-safe-fixture
    assert world.everything()[1][0][2] - before >= 6 * 86400


def test_little_words_before_a_task(world):
    one = world.plain("記得繳電費", "2026-11-24")
    world.say("繳電費改到下午3點")
    assert world.at(one) == ("記得繳電費", "2026-11-24 15:00")


def test_a_receipt_that_cannot_be_shown_writes_nothing(world, monkeypatch):
    one = world.plain("倒垃圾", "2026-11-21", "20:00")
    monkeypatch.setattr(main, "_reschedule_receipt_displayable", lambda *_a, **_k: False)
    world.say("倒垃圾改到晚上9點")
    assert world.status == "display_unsafe" and world.at(one)[1] == "2026-11-21 20:00"


@pytest.mark.parametrize("status", ["busy", "conflict", "duplicate", "terminal", "not_found"])
def test_a_plain_reminder_that_cannot_move_is_explained(world, monkeypatch, status):
    import reminder_reschedule as rr

    world.plain("倒垃圾", "2026-11-21", "20:00")
    monkeypatch.setattr(memory, "reschedule_generic_reminder", lambda *_a, **_k: {"status": status})
    assert world.say("倒垃圾改到晚上9點") == rr.refusal_text(status)


@pytest.mark.parametrize(("day", "text", "moved"), [
    ("2026-11-22", "明天更正：聚餐是晚上8點", False), ("2026-11-21", "明天更正：聚餐是晚上8點", True),  # privacy-safe-fixture
    ("2026-11-22", "明天更正：後天的聚餐是晚上8點", False), ("2026-11-28", "下週末的聚餐改到晚上8點", True),  # privacy-safe-fixture
    ("2026-11-22", "下週末的聚餐改到晚上8點", False), ("2026-11-22", "這週的聚餐改到晚上8點", True),  # privacy-safe-fixture
    ("2026-11-24", "下週的聚餐改到晚上8點", True), ("2026-11-24", "這週的聚餐改到晚上8點", False),  # privacy-safe-fixture
    ("2026-11-22", "更正：這週末聚餐晚上8點", True), ("2026-11-22", "那個活動改到晚上8點", False),  # privacy-safe-fixture
    ("2026-11-22", "剛剛寫太快，更正：聚餐是晚上8點", True),  # privacy-safe-fixture
])
def test_which_day_is_described(world, day, text, moved):
    event = world.event("全家聚餐", day)
    world.say(text)
    assert world.shown(event)[1:] == (day, "20:00" if moved else "19:00")


@pytest.mark.parametrize(("title", "text", "moved"), [
    ("姊姊回診", "姐姐回診改到下午4點", True), ("媽媽回診", "老媽回診改到下午4點", True), ("爸媽結婚紀念日", "爸媽結婚紀念日改到下午4點", True),
    ("下午茶", "下午茶改到下午4點", True), ("下午茶", "上午茶會改到下午4點", False), ("生日聚餐", "媽媽聚餐改到下午4點", False),
])
def test_names_of_people_and_of_times(world, title, text, moved):
    event = world.event(title, "2026-11-24", "14:00")
    world.say(text)
    assert world.shown(event) == (title, "2026-11-24", "16:00" if moved else "14:00")


def test_who_takes_part(world):
    event = world.event("聚餐", "2026-11-24", "18:00", ["all"])  # privacy-safe-fixture
    world.say("媽媽聚餐改到晚上8點")
    assert world.shown(event)[2] == "18:00"
    visitor = world.event("喝茶", "2026-11-25", "14:00", ["王小明"])
    world.say("媽媽喝茶改到下午4點")
    assert world.shown(visitor)[2] == "14:00"


def test_the_one_that_names_the_person_is_preferred(world):
    hers, nobodys = world.event("媽媽聚餐", "2026-11-24", "18:00", ["媽媽"]), world.event("聚餐", "2026-11-25", "18:00")  # privacy-safe-fixture
    world.say("媽媽聚餐改到晚上8點")
    assert (world.shown(hers)[2], world.shown(nobodys)[2]) == ("20:00", "18:00")


@pytest.mark.parametrize("text", ["聚餐改成火鍋", "生日聚餐改成聚餐", "生日聚餐改成下午茶"])
def test_no_new_name_from_part_of_the_name_or_a_time(world, text):
    event = world.event("測試成員甲生日聚餐", "2026-11-25", "18:00", ["測試成員甲"])  # privacy-safe-fixture
    world.say(text, user="U_TEST_A")
    assert world.shown(event)[0] == "測試成員甲生日聚餐"


@pytest.mark.parametrize(("event_day", "clock", "text", "why"), [
    ("2026-11-25", "10:00", "聚餐改到今天", "past"), ("2026-11-25", "19:00", "聚餐改到450天後", "far"),  # privacy-safe-fixture
    ("2026-11-25", "19:00", "聚餐改到401天後", "far"), ("2026-11-25", "19:00", "聚餐改到1201教室", "none"),  # privacy-safe-fixture
    ("2026-11-25", "19:00", "聚餐改到2/30", "bad"), ("2026-11-25", "19:00", "聚餐改到13/1", "bad"),  # privacy-safe-fixture
])
def test_why_nothing_changed(world, event_day, clock, text, why):
    world.event("全家聚餐", event_day, clock)
    world.say(text)
    assert (world.status, world.why) == ("nothing_to_change", why)


def test_the_real_clock_uses_the_time_of_the_message():
    now = datetime.now(TW)
    sent = now - timedelta(hours=20)
    at, message, stale = main._calendar_correction_now(SimpleNamespace(timestamp=int(sent.timestamp() * 1000)))
    assert abs((message - sent).total_seconds()) < 1 and abs((at - now).total_seconds()) < 60 and not stale


def test_a_long_list_says_there_are_more(world):
    for n in range(7):
        world.event("全家打球" + "很長的說明" * 8, f"2026-11-{22 + n}", "18:00")
    lines = world.say("羽球改到晚上7點").split("\n")
    assert lines[6] == "• 還有 2 筆" and all(len(line) <= 45 for line in lines[1:6])


def test_my_mothers_in_the_second_half_stops_everything(world):
    one = world.plain("回診", "2026-11-25")
    assert "不確定是哪一位" in world.say("回診更正：我媽的回診是下午3點")
    assert world.at(one)[1] == "2026-11-25 10:00"


def test_everyones_is_preferred_to_a_nameless_one(world):
    ours, nameless = world.event("全家聚餐", "2026-11-22"), world.event("聚餐", "2026-11-24")
    world.say("全家聚餐改到晚上8點")
    assert (world.shown(ours)[2], world.shown(nameless)[2]) == ("20:00", "19:00")


def test_the_activity_is_no_name(world):
    event = world.event("社區活動", "2026-11-24", "10:00")
    world.say("活動改到下午3點")
    assert world.shown(event)[2] == "10:00"


def test_a_reminder_ahead_of_its_day_never_moves_alone(world):
    import reminder_intent

    action = "（前一天提醒）看牙醫"
    assert reminder_intent.has_reminder_offset_marker(action)
    row = {"action": action, "reminder_id": 1}
    parts = cc.cuts("看牙醫改到下午3點", reader())[0]
    assert not main._plain_reminder_is_safe_to_move(row, G, parts, reader())


def value_of(text, clock="19:00", title="全家聚餐", day="2026-11-22"):  # privacy-safe-fixture
    """(day, time, name) the message would write, or the reason it writes nothing."""
    parts = next((p for p in cc.cuts(text, reader()) if not p.stop), None)
    if parts is None:
        return "stop"
    value = cc.new_value(parts, title=title, day=day, clock=clock, reader=reader(), now=NOW)
    return (value.day, value.clock, value.title) if value.status == "ok" else value.status


@pytest.mark.parametrize("new", [
    # a place or a name first, then a day or a time about something else
    "鼎泰豐，明天我先去訂位", "媽媽家，明天記得帶禮物", "鼎泰豐，我6點去接媽媽", "鼎泰豐，每人1500", "鼎泰豐，羽球明天晚上8點", "線上，密碼1234",
    "線上，分機1205", "不是明天", "除了明天", "再下週六", "鼎泰豐，羽球照舊，明天晚上8點",
    # words after the day or the time that change it
    "11/28以後再說", "11/28之後", "11/28前", "11/28的前一天", "11/28隔天", "11/28那週", "明天不行", "明天沒空", "明天可能不行，要再約", "12/1之前",
    "晚上8點以後", "晚上十點前結束", "明天 8pm", "2027年", "明天或後天", "明天還是後天", "晚上8點多", "週六，不行的話週日",
    # numbers after the hour that are no minutes
    "晚上8點 10幾個人", "週六公司1930", "晚上8點週日休息", "下午3點 3診", "明天早上9點 8點先出門", "晚上8點 20分鐘前要到",
])
def test_no_part_of_these_is_written(new):
    assert value_of(f"聚餐改到{new}") in {"bad", "none", "past"}


@pytest.mark.parametrize(("new", "expected"), [
    ("晚上8點一起去", (None, "20:00", None)), ("明天晚上8點一定要到", ("2026-11-21", "20:00", None)),
    ("晚上8點一樣在鼎泰豐", (None, "20:00", None)), ("晚上8點 2F包廂", (None, "20:00", None)), ("晚上8點 3家人", (None, "20:00", None)),
    ("晚上8點 5大2小", (None, "20:00", None)), ("晚上8點2面場", (None, "20:00", None)), ("下午3點一刻", (None, "15:15", None)), ("下午3點三刻", (None, "15:45", None)),
    ("晚上8點零五分", (None, "20:05", None)), ("晚上8點05", (None, "20:05", None)), ("晚上8點30", (None, "20:30", None)),
    ("晚上8點30分", (None, "20:30", None)), ("晚上八點四十五", (None, "20:45", None)), ("晚上8點半", (None, "20:30", None)),
    ("早上9點到12點", (None, "09:00", None)), ("下午5點到8點", (None, "17:00", None)), ("早上11點到1點", (None, "11:00", None)),
    ("傍晚5點到8點", (None, "17:00", None)), ("中午12點到3點", (None, "12:00", None)), ("晚上10點到12點", (None, "22:00", None)),
    ("上午10:00-12:00", (None, "10:00", None)), ("禮拜六，時間晚上8點", ("2026-11-21", "20:00", None)),
    ("週六喔，晚上8點", ("2026-11-21", "20:00", None)), ("禮拜六好了，晚上8點", ("2026-11-21", "20:00", None)),
    ("禮拜六，地點鼎泰豐，晚上8點", ("2026-11-21", "20:00", None)), ("鼎泰豐，禮拜六晚上8點", ("2026-11-21", "20:00", None)),
    ("下午2點，會議室201", (None, "14:00", None)), ("下午2點 會議室1201", (None, "14:00", None)),
    ("明天晚上8點，預算1500元", ("2026-11-21", "20:00", None)), ("晚上8點，地址中山路12號", (None, "20:00", None)),
    ("12/3下午3點，掛號15號", ("2026-12-03", "15:00", None)), ("晚上8點（原本7點）", (None, "20:00", None)),
    ("12/25聖誕節晚上8點", ("2026-12-25", "20:00", None)), ("為1830", (None, "18:30", None)),
])
def test_these_are_read_in_full(new, expected):
    assert value_of(f"聚餐改到{new}") == expected


@pytest.mark.parametrize("name", [
    "等通知", "再約", "有空再約", "都可以", "先看狀況", "各自付錢", "開車去", "搭計程車", "打包", "打電話", "看情況", "隨便", "新地方",
])
def test_only_an_activity_becomes_the_name(name):
    assert value_of(f"聚餐改成{name}") in {"none", "bad"}


def test_minutes_are_right_or_nothing_whatever_follows():
    """The minutes × what is written right after them × a gap.  Written from the words, not from the code: a number glued to 「點」 is
    never dropped as a count, and a count is never minutes."""
    after = [
        "", "大家準時", "樓下見", "家裡集合", "大門口見", "大安站見", "家人都到", "人都到", "個人", "位", "樓", "F", "桌", "小朋友先吃", "號出口", "張太太先到",
        "吃火鍋", "報到", "出發", "鼎泰豐", "開始", "左右", "到", "見", "整", "分", "分鐘前到", "多人", "幾個人", "歲以下免費", "元", "到12個人", "-12人", "~15人",
        "至12人", "(含小孩)", "（六個大人）", "到九點", "-21:00", "一起去", "日本料理", "天母", "前鎮", "後面那家", "大2小", "天", "度", "棟", "月",
    ]
    counts = {"個人", "位", "樓", "F", "桌", "人都到", "大2小"}
    applied = 0
    for hour, number, tail, gap, gap2 in itertools.product(["晚上6", "晚上8", "下午3"], ["05", "10", "12", "15", "20", "30", "45", "十五", "三十", "五十"], after, ["", " "], ["", " "]):
        start = {"晚上6": 18, "晚上8": 20, "下午3": 15}[hour]
        minute = int(number) if number.isdigit() else {"十五": 15, "三十": 30, "五十": 50}[number]
        new = f"{hour}點{gap}{number}{gap2}{tail}"
        got = value_of(f"聚餐改到{new}")
        if isinstance(got, str):
            continue
        applied += 1
        day, clock, name = got
        allowed = {f"{start:02d}:{minute:02d}"}
        if gap and tail in counts:
            allowed = {f"{start:02d}:00"}
        if tail in {"到12個人", "-12人", "~15人", "至12人", "(含小孩)", "（六個大人）", "多人", "幾個人", "歲以下免費", "元", "分鐘前到", "月"}:
            allowed = set()
        assert day is None and name is None and clock in allowed, (new, got)
    assert applied > 1200


@pytest.mark.parametrize(("new", "expected"), [
    ("晚上6點45大家準時", "18:45"), ("晚上6點30家裡集合", "18:30"), ("晚上6點30 鼎泰豐", "18:30"), ("晚上6點30吃火鍋", "18:30"),
    ("下午3點20報到", "15:20"), ("早上9點15出發", "09:15"), ("早上9點30樓下見", "09:30"), ("晚上8點，不要遲到喔", "20:00"), ("晚上8點 日本料理", "20:00"),
    ("晚上8點 前鎮那家", "20:00"), ("晚上8點，原本7點", "20:00"), ("晚上8點三個人", "20:00"), ("晚上8點二樓", "20:00"), ("晚上8點鐘", "20:00"), ("晚上6點三十一起去", "18:30"),
])
def test_everyday_times_are_read(new, expected):
    assert value_of(f"聚餐改到{new}") == (None, expected, None)


@pytest.mark.parametrize("new", [
    "晚上8點 10到12個人", "明天晚上8點 10-12人", "晚上8點10~15人", "晚上8點 15(含小孩)", "禮拜五下班後", "明天放學後", "明天，提早一小時", "明天早半小時",
    "明天，時間再通知", "明天，時間未定", "明天，幾點再喬", "晚上8點太晚了", "晚上8點會不會太晚", "明天太趕了", "明天的話我就沒辦法去", "禮拜六幾點", "晚上8點好不好",
    "晚上8點，不是7點", "1010餐廳", "1200吃到飽", "晚上8點12/5",
])
def test_nothing_is_written_when_it_is_not_settled(new):
    assert value_of(f"聚餐改到{new}") in {"bad", "none"}


@pytest.mark.parametrize("name", ["吃什麼", "某某醫師", "改吃燒肉"])
def test_these_are_no_new_names(name):
    assert value_of(f"聚餐改成{name}") == "none"


@pytest.mark.parametrize("rest", ["先拿蛋糕", "請幫忙拿蛋糕", "先打球", "鼎泰豐", "地點鼎泰豐", "謝謝", "記得帶禮物", "明天先拿蛋糕"])
@pytest.mark.parametrize("lead", ["更正：聚餐晚上8點", "更正：聚餐是晚上8點", "聚餐改到晚上8點", "更正一下，聚餐晚上8點喔"])
def test_what_is_said_afterwards_never_picks_another_event(world, lead, rest):
    dinner = world.event("全家聚餐", "2026-11-22")
    others = [world.event("拿蛋糕", "2026-11-22", "15:00"), world.event("全家打球", "2026-11-23", "16:00")]
    before = [world.shown(e) for e in others]
    world.say(f"{lead}，{rest}")
    assert [world.shown(e) for e in others] == before
    assert world.shown(dinner)[1:] == ("2026-11-22", "19:00" if "明天" in rest else "20:00")


def test_a_day_said_after_the_time_is_not_dropped(world):
    dinner = world.event("全家聚餐", "2026-11-22")
    world.say("更正：聚餐晚上8點，12/5")  # privacy-safe-fixture
    assert world.shown(dinner)[1:] in {("2026-12-05", "20:00"), ("2026-11-22", "19:00")}


@pytest.mark.parametrize(("title", "text"), [
    ("公司說明會", "學校說明會改到下午3點"), ("看故事書", "老師說故事改到下午3點"), ("媽媽接爸爸", "接媽媽改到晚上7點"), ("妹妹接弟弟", "接妹妹改到下午5點"),
    ("爸爸接媽媽", "接爸爸改到晚上7點"),
])
def test_a_name_that_only_looks_alike_is_left(world, title, text):
    event = world.event(title, "2026-11-25", "18:00")
    before = world.shown(event)
    world.say(text)
    assert world.shown(event) == before


@pytest.mark.parametrize(("title", "text"), [
    ("媽媽接爸爸", "接爸爸改到晚上7點"), ("接妹妹放學", "接妹妹改到晚上7點"), ("記得接妹妹", "接妹妹改到晚上7點"), ("學校說明會", "學校說明會改到晚上7點"),
    ("全家聚餐", "聚餐改時間，改到晚上7點"), ("全家聚餐", "聚餐改期，改到晚上7點"),
])
def test_the_same_thing_said_shorter_is_found(world, title, text):
    event = world.event(title, "2026-11-25", "18:00")
    world.say(text)
    assert world.shown(event)[2] == "19:00"


def test_new_names_still_work():
    assert value_of("聚餐改成吃火鍋") == (None, None, "全家吃火鍋")
    assert value_of("更正：聚餐是桌遊") == (None, None, "全家桌遊")


def test_every_way_of_putting_it_is_right_or_nothing():
    """days × times × what else is said, before and after, with and without a comma: the value itself, or no change."""
    days = {"": None, "明天": "2026-11-21", "11/28": "2026-11-28", "週六": "2026-11-21", "12/5(六)": "2026-12-05", "三天後": "2026-11-23"}
    times = {
        "": None, "晚上8點": "20:00", "下午3點半": "15:30", "18:30": "18:30", "晚上七點十五分": "19:15", "早上9點到11點": "09:00",
        "下午大約4點": "16:00", "晚上9點20": "21:20", "1930": "19:30",
    }
    others = [
        "", "鼎泰豐", "公司", "10個人", "3大2小", "2樓", "5F", "201室", "一起去", "一定要到", "密碼1234", "每人500", "1小時", "記得帶傘", "媽媽家",
        "明天要訂位", "我6點先到", "羽球照舊", "羽球改到後天", "早上要上班", "週日休息", "11/30前回覆", "以後再說", "之前", "不行", "多", "地址中山路12號",
        "一刻鐘", "20分鐘", "半小時", "10-12人", "大家準時", "樓下見", "家裡集合", "大門口見", "零食自備", "五個人", "二樓", "十人", "三號桌",
    ]
    applied = wrong = 0
    for (day, day_value), (clock, clock_value), other, gap in itertools.product(days.items(), times.items(), others, ["", " ", "，", "\n"]):
        value = day + clock
        if not value:
            continue
        for new in (value + gap + other, other + gap + value, day + gap + other + gap + clock):
            if re.search(r"\d{5}", new):
                continue  # two numbers glued together: nobody writes that
            got = value_of(f"聚餐改到{new}")
            if isinstance(got, str):
                continue
            applied += 1
            if got != (day_value, clock_value, None):
                wrong += 1
                print(repr(new), got, (day_value, clock_value))
    assert wrong == 0 and applied > 1500


def test_a_plain_value_is_never_refused():
    days = {"": None, "明天": "2026-11-21", "11/28": "2026-11-28", "週六": "2026-11-21", "12/5(六)": "2026-12-05", "三天後": "2026-11-23"}
    parts = {"早上": 0, "上午": 0, "下午": 12, "晚上": 12}
    hours = {"早上": range(6, 12), "上午": range(8, 12), "下午": range(1, 7), "晚上": range(6, 12)}
    minutes = {"點": 0, "點半": 30, "點15分": 15, "點十分": 10, ":45": 45, "點左右": 0}
    zh = "零一二三四五六七八九十"
    for (day, day_value), part in itertools.product(days.items(), parts):
        for hour, (tail, minute) in itertools.product(hours[part], minutes.items()):
            for said in {str(hour), zh[hour] if hour <= 10 and not tail.startswith(":") else str(hour)}:
                text = f"聚餐改到{day}{part}{said}{tail}"
                assert value_of(text) == (day_value, f"{hour + parts[part]:02d}:{minute:02d}", None), text


@pytest.mark.parametrize("text", ["接媽媽改到晚上7點", "11/25接媽媽改到晚上7點", "接媽媽的時間改到晚上7點", "去接媽媽改到晚上7點"])
def test_picking_up_mother_is_a_task(world, text):
    event = world.event("接媽媽", "2026-11-25", "18:00")
    world.say(text)
    assert world.shown(event) == ("接媽媽", "2026-11-25", "19:00")


def test_picking_up_mother_is_not_picking_up_father(world):
    event = world.event("接爸爸", "2026-11-25", "18:00")
    one = world.plain("接媽媽", "2026-11-26", "18:00")
    world.say("接媽媽改到晚上7點")
    assert world.shown(event)[2] == "18:00" and world.at(one)[1] == "2026-11-26 19:00"


@pytest.mark.parametrize("text", ["幫媽媽把看牙醫改到下午3點", "診所通知看牙醫改到下午3點", "診所打來說看牙醫改到下午3點"])
def test_who_told_us_is_no_part_of_the_name(world, text):
    event = world.event("媽媽看牙醫", "2026-11-25", "10:00", ["媽媽"])
    world.say(text)
    assert world.shown(event)[2] == "15:00"


def test_the_marker_words_are_the_gates():
    assert cc.MARKER_RE.pattern == main._CALENDAR_CORRECTION_MARKER_RE.pattern.strip("(?:)")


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
