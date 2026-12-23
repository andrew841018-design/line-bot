"""每日重點整理：QA 第 1 輪（2026-12-23，D13）找到的問題。每條都先在 6ec00a5 上確認會失敗。例句全是合成的。"""

import json
import sqlite3
from datetime import date

import pytest

import digest_send as dsend
import digest_store as ds
import jobs.daily_digest as dd
import memory
from test_daily_digest_job import (  # noqa: F401
    G, NAMES, NOW, _env, _stored, add, items_payload, model_returning, never, ts,
)


def check(raw_items, **kwargs):
    result = dd.Result()
    rows = dd.collect(G, ts(0), ts(21, 30))
    return dd.check_items(raw_items, rows, result, {}, NAMES, **kwargs), result


def one(text, cat="schedule", when=None, src=(1,), **extra):
    return {"cat": cat, "src": list(src), "when": when, "text": text, "public": False, **extra}


def two_step(items, health=None, calls=None):
    """挑重點回 items；健康那題回 health（None＝答不出來）。"""
    def fake(system, user, timeout_s=0):
        kind = "health" if system == getattr(dd, "HEALTH_SYSTEM", None) else "pick"
        if calls is not None:
            calls.append(kind)
        if kind == "pick":
            return json.dumps({"items": items}, ensure_ascii=False)
        if health is None:
            return "我不確定"
        return json.dumps({"health": health})

    return fake


# ── I1 時間 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("said, when, shown", [
    ("今晚7點吃火鍋", "2026-12-22 19:00", ("2026-12-22", "19:00")),
    ("明晚八點半吃火鍋", "2026-12-23 20:30", ("2026-12-23", "20:30")),
    ("晚餐7點吃火鍋", "2026-12-22 19:00", ("2026-12-22", "19:00")),
    ("明天3點吃火鍋", "2026-12-23 15:00", ("2026-12-23", "15:00")),
    ("週日一點吃火鍋", "2026-12-27 13:00", ("2026-12-27", "13:00")),
    ("25號晚上七點吃火鍋", "2026-12-25 19:00", ("2026-12-25", "19:00")),
    ("5號晚上七點吃火鍋", "2027-01-05 19:00", ("2027-01-05", "19:00")),
    ("元旦中午吃火鍋", "2027-01-01", ("2027-01-01", None)),
    ("這週末吃火鍋", "2026-12-26", ("2026-12-26", None)),
    ("三天後吃火鍋", "2026-12-25", ("2026-12-25", None)),
    ("下下週一吃火鍋", "2027-01-04", ("2027-01-04", None)),
    ("下個月5號吃火鍋", "2027-01-05", ("2027-01-05", None)),
    ("兩個禮拜後吃火鍋", "2027-01-05", ("2027-01-05", None)),
    ("今天半夜一點吃火鍋", "2026-12-23 01:00", ("2026-12-23", "01:00")),
    ("明天下午三點一刻吃火鍋", "2026-12-23 15:15", ("2026-12-23", "15:15")),
    ("明天3pm吃火鍋", "2026-12-23 15:00", ("2026-12-23", "15:00")),
    ("明天PM3:30吃火鍋", "2026-12-23 15:30", ("2026-12-23", "15:30")),
    ("明天1500集合吃火鍋", "2026-12-23 15:00", ("2026-12-23", "15:00")),
])
def test_common_time_phrases_are_kept(said, when, shown):
    add("m1", "U1", said, ts(9))
    items, _ = check([one("吃火鍋", when=when)])
    assert (items[0].when_day.isoformat(), items[0].when_time) == shown


@pytest.mark.parametrize("said, when", [
    ("今晚7點吃火鍋", "2026-12-22 07:00"),
    ("早上8點吃早午餐", "2026-12-22 20:00"),
    ("下下週一吃火鍋", "2026-12-28"),
    ("明天3點吃火鍋", "2026-12-23 03:00"),
    ("明天PM3:00吃火鍋", "2026-12-23 03:00"),
    ("明天下午三點一刻吃火鍋", "2026-12-23 15:00"),
])
def test_wrong_half_of_the_day_or_week_is_not_shown(said, when):
    add("m1", "U1", said, ts(9))
    items, _ = check([one(said[-3:], when=when)])
    clock = when[11:]
    assert not (items[0].when_time == clock and items[0].when_day == date.fromisoformat(when[:10]))


def test_a_time_that_cannot_be_matched_shows_the_original_words():
    add("m1", "U1", "月底要繳管理費，順便買牛奶", ts(9))
    items, _ = check([one("繳管理費", cat="ask"), one("買牛奶", cat="ask")])
    rows = {row.n: row for row in dd.collect(G, ts(0), ts(21, 30))}
    texts = [dd.to_store(item, rows)["text"] for item in items]
    assert texts == ["繳管理費（原文：月底要繳管理費）", "買牛奶"]


# ── I2、N9、90 天：時間窗 ──────────────────────────────────────────────────


def test_failures_before_the_first_success_are_collected_later():
    run_day, start, end = dd.window(G, NOW)
    assert ds.claim_run(G, run_day, start, end)
    ds.fail_run(G, run_day)
    _day, start2, end2 = dd.window(G, NOW + 86400)
    assert (start2, end2) == (start, end + 86400)


def test_first_success_after_many_failures_still_stops_at_seven_days():
    run_day, start, end = dd.window(G, NOW)
    assert ds.claim_run(G, run_day, start, end)
    ds.fail_run(G, run_day)
    _day, start2, end2 = dd.window(G, NOW + 20 * 86400)
    assert end2 - start2 == dd.MAX_CATCHUP_SECONDS


def test_a_run_dated_in_the_future_does_not_block_the_days_before_it():
    future = NOW + 30 * 86400
    run_day, start, end = dd.window(G, future)
    assert ds.claim_run(G, run_day, start, end)
    ds.commit_run(G, run_day, [], model="claude")
    add("m1", "U1", "明天下午三點回診", ts(9))
    outcome = dd.run(NOW, claude=two_step([one("回診", cat="health", when="2026-12-23 15:00")], []), gemini=never, search=never)  # privacy-safe-fixture
    assert outcome["status"] == ds.RUN_PRODUCED


def test_last_success_survives_the_ninety_day_purge():
    run_day, start, end = dd.window(G, NOW)
    assert ds.claim_run(G, run_day, start, end, now=NOW)
    ds.commit_run(G, run_day, [], model="claude", now=NOW)
    ds.purge(now=NOW + 120 * 86400)
    assert ds.last_window_end(G) == end


# ── I3 引用 ───────────────────────────────────────────────────────────────


def test_words_only_from_a_quoted_forward_must_be_verified():
    add("m0", "U2", "【養生】每天早上空腹喝檸檬水可以清除血管垃圾", ts(8, day=21))
    add("m1", "U1", "這個大家要注意", ts(9), quoted="m0")
    items, _ = check([one("每天早上空腹喝檸檬水可以清除血管垃圾", cat="decision")])
    assert [item.must_verify for item in items] == [True]


def test_words_only_from_mibao_are_not_listed_as_the_family_members():
    add("m0", dd.BOT_USER_ID, "週六早上要去大賣場補貨", ts(8))
    add("m1", "U1", "好", ts(9), quoted="m0")
    items, result = check([one("週六早上要去大賣場補貨")])
    assert items == [] and result.dropped["content_from_bot"] == 1


def test_quoting_another_family_member_still_works():
    add("m0", "U2", "週六早上要去大賣場補貨", ts(8))
    add("m1", "U1", "好，我開車", ts(9), quoted="m0")
    items, _ = check([one("去大賣場補貨，開車", src=(2,))])
    assert len(items) == 1 and not items[0].must_verify


# ── I4 連結分享、指令、佔位字 ─────────────────────────────────────────────


def test_article_shares_are_marked_forwarded_but_plans_with_a_link_are_not():
    add("m1", "U1", "台北最好吃的十家牛肉麵 https://example.com/a", ts(9))
    add("m2", "U1", "週六聚餐在這間 https://example.com/b", ts(9, 1))
    add("m3", "U1", "〔記者王小明／台北報導〕物價又漲了", ts(9, 2))  # privacy-safe-fixture
    add("m4", "U1", "你不能不知道的十個收納習慣 https://example.com/c", ts(9, 3))
    add("m5", "U1", "快訊 物價又漲了", ts(9, 4))
    rows = dd.collect(G, ts(0), ts(21, 30))
    assert [row.forwarded for row in rows] == [False, False, True, False, True]
    # 帶連結的字表分不出來，改由判斷模型看（第 2 輪 J5）
    assert [row.maybe_shared for row in rows] == [True, True, False, True, False]


@pytest.mark.parametrize("text", ["@咪寶 /健康 暫停 爸爸", "咪寶 /盤勢", "咪寶，／help", "\u200b/健康 刪除 今天的紀錄"])
def test_addressed_commands_are_not_collected(text):
    add("m1", "U1", text, ts(9))
    assert dd.collect(G, ts(0), ts(21, 30)) == []


def test_placeholders_are_never_shown():
    add("m1", "U1", "幫我匯到 0900000000 謝謝", ts(9))  # privacy-safe-fixture
    items, _ = check([one("幫我匯到 [號碼] 謝謝", cat="ask")])
    assert items[0].text == "幫我匯到 （號碼見原文） 謝謝"


# ── I5 健康暫停 ───────────────────────────────────────────────────────────

PAUSED = {"爸爸": {"status": "paused", "on_since": 0}}


def _run_with_states(monkeypatch, states, claude):
    monkeypatch.setattr(dd, "_consent_states", lambda group: states)
    return dd.run(NOW, claude=claude, gemini=never, search=never)


def test_an_unlisted_illness_filed_as_schedule_is_withheld_while_paused(monkeypatch):
    add("m1", "U2", "爸爸明天早上九點要裝心臟支架", ts(9))
    add("m2", "U2", "週六全家去大賣場", ts(9, 1))
    items = [one("要裝心臟支架", when="2026-12-23 09:00"), one("全家去大賣場", when="2026-12-26", src=(2,))]
    _run_with_states(monkeypatch, PAUSED, two_step(items, [1]))
    assert [(text, state) for text, state, _d, _t in _stored()] == [
        ("要裝心臟支架", ds.WITHDRAWN), ("全家去大賣場", ds.PENDING),
    ]


def test_no_answer_while_paused_fails_the_run_instead_of_sending_or_losing(monkeypatch):
    add("m1", "U2", "週六全家去大賣場", ts(9))
    outcome = _run_with_states(monkeypatch, PAUSED, two_step([one("全家去大賣場", when="2026-12-26")], None))
    assert outcome["status"] == "failed" and _stored() == []
    assert ds.last_window_end(G) is None


def test_no_answer_when_nobody_is_paused_is_kept_but_obeys_a_later_pause(monkeypatch):
    add("m1", "U2", "週六全家去大賣場", ts(9))
    outcome = _run_with_states(monkeypatch, {}, two_step([one("全家去大賣場", when="2026-12-26")], None))
    assert outcome["status"] == ds.RUN_PRODUCED
    monkeypatch.setattr(dsend, "paused_roles", lambda group: {"爸爸"})
    assert dsend.take(G) is None


@pytest.mark.parametrize("answer", ['{"health": [9]}', '{"health": ["一"]}', '{"health": [true]}', "[]", "{}", "[" * 5000])
def test_odd_health_answers_count_as_no_answer(answer):
    assert dd.health_numbers(answer, 2) is None


# ── I6 變形的號碼與網址；I7 沒單位的金額 ───────────────────────────────────

DISGUISED = [
    "0912.345.678", "0912_345_678", "0912~345~678", "零九一二三四五六七八", "09一二345678", "23456789",
    "帳號12345678", "012/345/678/901", "驗證碼 482913", "統編 12345678", "example點com", "example dot com",
    "example。com", "line://ti/p/abc", "LINE ID abcxyz", "零 九 一 二 三 四 五 六 七 八", "密 碼 8 5 2 0",
]


@pytest.mark.parametrize("value", DISGUISED)
def test_disguised_contacts_are_neither_listed_nor_sent_to_gemini(value):  # privacy-safe-fixture
    text = f"幫我聯絡 {value} 謝謝"
    add("m1", "U1", text, ts(9))
    items, _ = check([one(text, cat="ask")])
    for item in items:
        assert "見原文" in item.text and value not in item.text
    assert dd.gemini_private(text)


@pytest.mark.parametrize("text", [
    "12/26 14:30 集合，記得帶傘", "2026/12/26 到 2026/12/28 去宜蘭", "12/23、12/24、12/25 都在家", "買 3 箱水、2 包米",
    "頭期款 1500000 元要不要付", "下午2點到4點打掃", "三四個人一起去", "一二月去日本玩",
    "有沒有 ideas 要給我", "12/26 14:30 到 12/27 15:30",
])
def test_ordinary_dates_and_amounts_are_not_contacts(text):
    assert not dd.hidden_contact(text)


@pytest.mark.parametrize("text", [
    "學費 52000 繳了嗎", "管理費3200幫我繳", "報價 85000 要不要", "電費 850 繳了沒", "媽媽要做心導管", "確定陽性",
    "帶狀皰疹", "攝護腺肥大", "去看骨科", "膝蓋又腫了", "爸 爸 要 開 刀", "心 律 不 整", "管 理 費 3 2 0 0 幫 我 繳",
])
def test_money_without_a_unit_and_plain_illness_names_stay_off_gemini(text):
    assert dd.gemini_private(text)


@pytest.mark.parametrize("text", ["12/26 14:30 集合，記得帶傘", "2027年要不要去宜蘭玩", "週六誰可以幫忙載貨", "幫我買 3 箱水"])
def test_ordinary_plans_still_go_to_gemini(text):
    assert not dd.gemini_private(text)


# ── I8、N1～N4、N11、N12：模型亂回 ─────────────────────────────────────────


def test_line_breaks_cannot_fake_a_second_item_or_heading():
    add("m1", "U1", "週六社區大掃除，還有決定全家搬家", ts(9))
    items, _ = check([one("社區大掃除\n📢 決定與警示\n・全家搬家\u200b\u202e\u0007")])
    assert "\n" not in items[0].text
    assert not any(ch in items[0].text for ch in "\u200b\u202e\u0007")


def test_text_that_is_not_a_string_is_dropped():
    add("m1", "U1", "社區大掃除，記得帶手套", ts(9))
    items, result = check([one(["社區大掃除", "記得帶手套"])])
    assert items == [] and result.dropped["bad_text"] == 1


@pytest.mark.parametrize("text", ["0", "！", "12", ""])
def test_text_without_words_is_dropped(text):
    add("m1", "U1", "12 月 0 元大掃除！", ts(9))
    items, result = check([one(text)])
    assert items == [] and result.dropped["empty_text"] == 1


def test_half_an_emoji_does_not_fail_the_day():
    add("m1", "U1", "週六社區大掃除", ts(9))
    outcome = dd.run(NOW, claude=two_step([one("社區大掃除\ud83d", when="2026-12-26")], []), gemini=never, search=never)
    assert outcome["status"] == ds.RUN_PRODUCED and _stored()[0][0] == "社區大掃除"


@pytest.mark.parametrize("value", ["true", "True", 1, "yes"])
def test_public_written_another_way_is_still_verified(value):
    add("m1", "U1", "週六社區大掃除", ts(9))
    items, _ = check([one("社區大掃除", public=value)])
    assert items[0].must_verify


def test_a_list_without_any_item_objects_is_a_failure_not_a_quiet_day():
    assert dd.parse_output('{"items": ["社區大掃除", null]}') is None
    assert dd.parse_output('{"items": []}') == []
    assert dd.parse_output('{"items": ' + "[" * 100000) is None


@pytest.mark.parametrize("said, text", [
    ("修理費一百零五元，要不要修", "修理費105元，要不要修"),
    ("冷氣報價2萬5，要不要修", "冷氣報價25000，要不要修"),
    ("社區大掃除下午三點開始", "社區大掃除15:00開始"),
])
def test_the_same_number_written_differently_matches(said, text):
    add("m1", "U1", said, ts(9))
    items, _ = check([one(text, cat="ask")])
    assert len(items) == 1


def test_one_hundred_and_five_is_not_one_hundred_and_fifty():
    add("m1", "U1", "修理費一百零五元，要不要修", ts(9))
    items, _ = check([one("修理費150元，要不要修", cat="ask")])
    assert items == []


def test_an_at_sign_is_removed_not_the_whole_item():
    add("m1", "U1", "@成員乙 記得帶傘", ts(9))
    items, _ = check([one("@成員乙 記得帶傘", cat="ask")])
    assert items[0].text == "成員乙 記得帶傘"


def test_not_cancelled_cannot_become_cancelled():
    add("m1", "U1", "週六的聚餐沒有取消喔", ts(9))
    items, result = check([one("週六聚餐取消")])
    assert items == [] and result.dropped["negation_flipped"] == 1


# ── I9 上限 ───────────────────────────────────────────────────────────────


def test_public_claims_do_not_push_out_family_plans():
    for index in range(15):
        add(f"p{index:02d}", "U1", f"聽說第{index + 1}區要停水", ts(9, index))
    add("plan", "U1", "週六全家去看阿姨", ts(10))
    raw = [one(f"第{index + 1}區要停水", cat="decision", src=(index + 1,)) for index in range(15)]
    items, result = check(raw + [one("全家去看阿姨", when="2026-12-26", src=(16,))])
    assert "全家去看阿姨" in [item.text for item in items]
    assert len(items) == dd.ITEMS_MAX and result.dropped["over_limit"] == 1


def test_five_days_of_catching_up_keep_every_day():
    run_day, start, end = dd.window(G, NOW - 5 * 86400)
    assert ds.claim_run(G, run_day, start, end)
    ds.commit_run(G, run_day, [], model="claude")
    raw = []
    for index in range(30):
        add(f"m{index:02d}", "U1", f"記得買第{index + 1}樣東西", end + 60 + index * 14000)
        raw.append(one(f"買第{index + 1}樣東西", cat="ask", src=(index + 1,)))
    dd.run(NOW, claude=two_step(raw, []), gemini=never, search=never)
    assert len(_stored()) == 30


# ── N8 重送、N10 依據、N5～N7 送出 ─────────────────────────────────────────


def test_a_redelivered_message_is_not_listed_twice():
    add("m1", "U1", "週六社區大掃除", ts(9))
    dd.run(NOW, claude=two_step([one("社區大掃除", when="2026-12-26")], []), gemini=never, search=never)
    with memory._lock, memory._conn() as c:
        c.execute("UPDATE raw_messages SET created_at = ? WHERE message_id = 'm1'", (NOW + 3600,))
    assert dd.collect(G, int(NOW), int(NOW) + 86400) == []


@pytest.mark.parametrize("text, evidence, failure", [
    ("明天台中停水", "12/23 高雄停水公告", "verify_place_not_in_evidence"),
    ("明天停水", "12/23 高雄停水公告", ""),
    ("明天台中停水", "12/23 台中恢復供水", "verify_outage_reversed"),
    ("明天台中停班停課", "12/23 台中不停班不停課", "verify_outage_reversed"),
    ("明天台中停水", "12/23 臺中停水，12/24 恢復供水", ""),
    ("明天台中停水", "原定 12/23 台中停水取消，工程提前完工", "verify_outage_reversed"),
])
def test_other_cities_and_reversed_notices_are_not_evidence(text, evidence, failure):
    item = dd.Item(cat="decision", src=[1], text=text, when_day=date(2026, 12, 23))
    assert dd.evidence_row_failure(item, evidence) == failure


def _pending(count=1):
    items = [{
        "cat": "ask", "text": f"買第{index}樣東西", "when_day": "", "when_time": "", "said_day": "2026-12-22",
        "labels": ["成員甲"], "src_ids": [f"m{index}"], "quoted_ids": [], "parent_roles": [], "source_org": "",
        "state": ds.PENDING,
    } for index in range(count)]
    assert ds.claim_run(G, "2026-12-22", 0, 2_000_000_000)
    ds.commit_run(G, "2026-12-22", items, model="claude")


def _item_states():
    with memory._lock, memory._conn() as c:
        return [row[0] for row in c.execute("SELECT state FROM digest_items ORDER BY id")]


def test_a_message_unsent_while_being_claimed_is_not_sent(monkeypatch):
    _pending()
    real = ds.claim_ids

    def claim_then_unsend(*args, **kwargs):
        done = real(*args, **kwargs)
        ds.record_unsent(G, "m0")
        return done

    monkeypatch.setattr(ds, "claim_ids", claim_then_unsend)
    assert dsend.take(G) is None
    assert _item_states() == [ds.WITHDRAWN]


def test_a_locked_database_does_not_lose_an_item_that_was_not_sent(monkeypatch):
    _pending()
    claim = dsend.take(G)
    real = ds.settle_item
    failures = [sqlite3.OperationalError("database is locked")] * 3

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    monkeypatch.setattr(ds, "settle_item", flaky)
    dsend.settle(claim, ds.PENDING)
    dsend.settle(claim, ds.UNCERTAIN)  # _reply 的 finally 會再叫一次：仍寫第一次的結果
    assert _item_states() == [ds.PENDING]


def test_unsent_messages_are_read_once_per_reply(monkeypatch):
    _pending(20)
    for index in range(5):
        ds.record_unsent(G, f"other{index}")
        with memory._lock, memory._conn() as c:
            c.execute(
                "INSERT INTO raw_messages(group_id, message_id, user_id, text, created_at) VALUES (?, ?, ?, ?, ?)",
                (G, f"other{index}", "U1", "完全無關的話題", 1_000),
            )
    reads = []
    real = memory.get_raw_message_record
    monkeypatch.setattr(memory, "get_raw_message_record", lambda *a: reads.append(a) or real(*a))
    assert dsend.take(G) is not None
    assert len(reads) == 5
