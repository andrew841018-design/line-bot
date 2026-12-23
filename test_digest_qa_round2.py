"""每日重點整理：QA 第 2 輪（2026-12-23，8c040a8）找到的問題。例句全是合成的。"""

import itertools
import json
import re

import pytest

import digest_send as dsend
import digest_store as ds
import jobs.daily_digest as dd
from test_daily_digest_job import G, NAMES, NOW, _env, _stored, add, never, ts  # noqa: F401
from test_digest_qa_findings import PAUSED, check, one


# ── J1、J2、N8、N11 時間 ───────────────────────────────────────────────────


@pytest.mark.parametrize("before, said, when", [
    ("週六要交屋", "你搭6:46的高鐵上來", "2026-12-26 06:46"),
    ("下週三家長會", "晚上7點開始在學校", "2026-12-30 19:00"),
])
def test_a_date_from_an_earlier_message_never_becomes_today(before, said, when):
    add("m1", "U1", before, ts(9))
    add("m2", "U1", said, ts(9, 1))
    items, _ = check([one(said, when=when, src=(2,))])
    assert (items[0].when_day, items[0].when_time) == (None, None)


@pytest.mark.parametrize("said, text, when", [
    ("明天下午兩點四十集合", "集合", "2026-12-23 14:40"),
    ("明早七點四十五出門", "出門", "2026-12-23 07:45"),
    ("今晚7點餐廳見", "餐廳見", "2026-12-22 19:00"),
    ("明天2點數學課", "數學課", "2026-12-23 14:00"),
    ("明天3點心算課", "心算課", "2026-12-23 15:00"),
    ("明晚7點名人堂", "名人堂", "2026-12-23 19:00"),
    ("明晚7點頭份交流道會合", "頭份交流道會合", "2026-12-23 19:00"),
    ("明天05:30出發", "出發", "2026-12-23 05:30"),
    ("12月30號吃火鍋", "吃火鍋", "2026-12-30"),
])
def test_more_time_phrases_are_kept(said, text, when):
    add("m1", "U1", said, ts(9))
    items, _ = check([one(text, when=when)])
    shown = items[0].when_day.isoformat() + (f" {items[0].when_time}" if items[0].when_time else "")
    assert shown == when


@pytest.mark.parametrize("said, text, when", [
    ("明天下午兩點四十集合", "集合", "2026-12-23 14:00"),
    ("今晚7點餐廳見", "餐廳見", "2026-12-22 07:00"),
    ("明天05:30出發", "出發", "2026-12-23 17:30"),
])
def test_a_wrong_reading_of_the_time_is_not_shown(said, text, when):
    add("m1", "U1", said, ts(9))
    items, _ = check([one(text, when=when)])
    assert items[0].when_time is None


def test_the_attached_words_always_carry_the_whole_time():
    days = ["今天", "明天", "週六", "25號", "12/26 "]
    parts = ["", "早上", "下午", "晚上"]
    hours = ["7點", "10點", "12點", "十一點", "兩點"]
    minutes = ["", "半", "四十", "四十五", "20分"]
    phrases = ["".join(p) for p in itertools.product(days, parts, hours, minutes)]
    phrases += ["今晚" + "".join(p) for p in itertools.product(hours, minutes)]
    wrong = []
    for phrase in phrases:
        row = dd.Row(1, "m", "U1", "成員甲", int(NOW), phrase + "吃火鍋", False)
        note = dd.when_note("吃火鍋", [row], False)
        if phrase.strip() not in note or note.rstrip("…") not in row.text:
            wrong.append((phrase, note))
    assert wrong == []


def test_a_later_time_is_not_one_oclock():
    row = dd.Row(1, "m", "U1", "成員甲", int(NOW), "明天早一點吃火鍋", False)
    assert dd.when_note("吃火鍋", [row], False, sure_clock=True) == ""


def test_a_missing_clock_is_attached():
    add("m1", "U1", "今晚7點吃火鍋", ts(9))
    items, _ = check([one("吃火鍋", when="2026-12-22")])
    assert items[0].when_note == "今晚7點吃火鍋"


# ── J3、N1、N10 數字 ───────────────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    "12/26-1/11在台中", "12/25-12/28去日本", "訂了301、302、305三間房", "床墊尺寸182*188*25",
    "冷氣報價32000、35000選哪家", "高鐵座位12、13、14、15號", "社區游泳池0600-2200開放",
    "早上10點app要更新", "記得存到帳戶5000塊", "買台積電代碼2330",
])
def test_ordinary_numbers_do_not_lose_the_item(text):
    add("m1", "U1", text, ts(9))
    items, _ = check([one(text, cat="decision")])
    assert len(items) == 1


@pytest.mark.parametrize("text", [
    "打0900—000—000", "打0900:000:000", "打0900+000+000", "看 example[.]com",  # privacy-safe-fixture
])
def test_more_disguised_contacts_are_blocked(text):
    assert dd.hidden_contact(text)


def test_mixed_ten_thousand_matches():
    add("m1", "U1", "冷氣要1萬2500", ts(9))
    items, _ = check([one("冷氣要12500", cat="decision")])
    assert len(items) == 1


# ── J4 健康：說話的是媽媽，講的是別人 ─────────────────────────────────────

MOTHER = {"媽媽": {"U2"}, "爸爸": {"U1"}}


@pytest.mark.parametrize("said", ["他明天早上回診", "老公明天開刀", "我陪他去拿藥", "我公公明天開刀", "爸爸明天回診", "我明天回診"])
def test_a_parent_talking_about_someone_else_is_not_only_that_parent(said):
    row = dd.Row(1, "m", "U2", "媽媽", int(NOW), said, False)
    roles = dd.health_roles(said, [row], MOTHER, NAMES)
    assert dsend.ANY_PARENT in roles or set(roles) == {"爸爸", "媽媽"}  # QA 第 4 輪起不分辨講誰，一律等


# ── J5、J8 分享或自己的事：問判斷模型 ─────────────────────────────────────


def _judge(answer):
    return lambda system, user, timeout_s=0: answer


@pytest.mark.parametrize("said", ["冰箱決定買這台 https://example.com/a", "交屋要帶的東西很多" * 40, "【重要】週六搬家"])
@pytest.mark.parametrize("answer, verify", [
    ('{"health": [], "own": [1]}', False), ('{"health": [], "own": []}', True), ('{"health": []}', True),
    ('{"health": [], "own": [7]}', True), ("我不確定", True),
])
def test_the_model_decides_whether_a_link_is_a_share(said, answer, verify):
    add("m1", "U1", said, ts(9))
    items, result = check([one(dd._scrub(said).replace("[連結]", "")[:20], cat="decision")])
    rows = {row.n: row for row in dd.collect(G, ts(0), ts(21, 30))}
    assert items[0].must_verify
    assert dd.mark_health(items, rows, result, dd.Deadline(100), judge=_judge(answer), consent_ids={}, names=NAMES, states={})
    assert items[0].must_verify is verify


def test_a_shared_warning_is_verified_even_if_the_model_says_it_is_their_own():
    add("m1", "U1", "明天停水記得儲水 https://example.com/a", ts(9))
    items, result = check([one("明天停水記得儲水", cat="decision")])
    rows = {row.n: row for row in dd.collect(G, ts(0), ts(21, 30))}
    dd.mark_health(items, rows, result, dd.Deadline(100), judge=_judge('{"health": [], "own": [1]}'),
                   consent_ids={}, names=NAMES, states={})
    assert items[0].must_verify


@pytest.mark.parametrize("text", ["記得轉傳給叔叔看", "把照片分享給阿姨"])
def test_asking_to_pass_something_on_is_not_a_forward(text):
    assert not dd._is_forwarded(text)


# ── J6、N7 查證 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, evidence, failure", [
    ("退稅新制1月上路", "退稅新制1月上路 中央社記者台北22日電", ""),
    ("明天社區停水", "桃園12/23停水 桃園區部分地區", ""),
    ("明天桃園停水", "桃園12/23暫停供水", ""),
    ("明天桃園停水", "桃園12/23停水暫緩", "verify_outage_reversed"),
    ("明天桃園停水", "高雄12/23停水", "verify_place_not_in_evidence"),
])
def test_place_only_matters_for_local_outages(text, evidence, failure):
    item = dd.Item(cat="decision", src=[1], text=text, when_day=dd.date(2026, 12, 23) if "明天" in text else None)
    assert dd.evidence_row_failure(item, evidence) == failure


# ── J7、N2～N6 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", ["還有20個粽子", "轉10號公車", "香腸買兩包", "牙膏沒了", "腰果很好吃"])
def test_everyday_words_can_go_to_gemini(text):
    assert not dd.gemini_private(text)


@pytest.mark.parametrize("text", ["插管了", "住加護病房", "叫救護車", "要打石膏", "縫了五針", "去領慢箋", "補習費八千五"])
def test_more_private_words_stay_off_gemini(text):
    assert dd.gemini_private(text)


def test_slashes_in_dates_and_names_are_not_commands():
    add("m1", "U1", "@成員乙12/25要回來吃飯嗎", ts(9))
    add("m2", "U1", "@成員乙/成員丙 週六來搬家具", ts(9, 1))
    add("m3", "U1", "咪寶 幫我 /健康 暫停", ts(9, 2))
    assert len(dd.collect(G, ts(0), ts(21, 30))) == 2


def test_unreadable_withdrawals_after_claiming_put_the_items_back(monkeypatch):
    add("m1", "U1", "週六全家去大賣場", ts(9))
    pick = json.dumps({"items": [one("全家去大賣場", when="2026-12-26")]}, ensure_ascii=False)
    monkeypatch.setattr(dd, "_consent_states", lambda group: {})
    answers = lambda system, user, timeout_s=0: pick if system != dd.HEALTH_SYSTEM else '{"health": [], "own": []}'
    assert dd.run(NOW, claude=answers, gemini=never, search=never)["status"] == ds.RUN_PRODUCED
    real, calls = dsend._withhold_state, []

    def flaky(group):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("locked")
        return real(group)

    monkeypatch.setattr(dsend, "_withhold_state", flaky)
    assert dsend.take(G) is None
    assert [state for _t, state, _d, _c in _stored()] == [ds.PENDING]


@pytest.mark.parametrize("said, text, dropped", [
    ("週六聚餐會不會取消", "週六聚餐是否取消", False),
    ("週六聚餐不用改期", "週六聚餐改期", True),
    ("週六聚餐先不要取消", "週六聚餐取消", True),
])
def test_negation(said, text, dropped):
    add("m1", "U1", said, ts(9))
    items, _ = check([one(text)])
    assert (items == []) is dropped


@pytest.mark.parametrize("answer", ['好的：{"health": [1]}', '{"health": ["1"]}'])
def test_harmless_wrapping_of_the_health_answer_is_read(answer):
    assert dd.health_numbers(answer, 2) == {1}
