"""每日重點整理：QA 第 3 輪（2026-12-23，c338b82）找到的問題。用不變量測，不逐句補清單。例句全是合成的。"""

import itertools
import json
import re

import pytest

import digest_send as dsend
import jobs.daily_digest as dd
from test_daily_digest_job import G, NAMES, NOW, _env, add, never, ts  # noqa: F401
from test_digest_qa_findings import check, one


def row(text, user="U2", label="成員乙"):
    return dd.Row(1, "m", user, label, int(NOW), text, False)


# ── K1 附註一定是原文裡連續的一段 ─────────────────────────────────────────


def test_the_note_is_always_a_continuous_piece_of_the_original():
    days = ["明天", "週六", "12/26 ", ""]
    clocks = ["兩點", "三點", "七點二十", "下午3點", "晚上10點", "一點"]
    tails = ["十五個人吃飯", "十樓開會", "12杯飲料", "份便當", "半吃飯", "吃飯" * 20, "吃飯12/27再說" * 4, "吃飯 @成員甲 來"]
    wrong = []
    for day, clock, tail in itertools.product(days, clocks, tails):
        said = day + clock + tail
        for sure in (False, True):
            note = dd.when_note("吃飯開會飲料便當", [row(said)], True, sure_clock=sure)
            body = note[:-1] if note.endswith("…") else note
            cut_number = note.endswith("…") and re.search(re.escape(body) + r"(?<=\\d)\\d", said)
            if body not in said or "@" in note or cut_number or len(note) > 40:
                wrong.append((said, note))
    assert wrong == []


@pytest.mark.parametrize("said, text", [
    ("明天去市場多買一點水果", "去市場買水果"), ("明天便宜一點就買冰箱", "便宜就買冰箱"),
    ("明天把剩一點油漆用完", "把剩的油漆用完"), ("明天開會有兩點要講", "開會要講"), ("明天提醒三點：帶傘", "提醒帶傘"),
])
def test_a_little_or_two_points_is_not_a_clock(said, text):
    add("m1", "U1", said, ts(9))
    items, _ = check([one(text, when="2026-12-23")])
    assert items[0].when_note == ""


# ── K2 爸爸或媽媽暫停中 ───────────────────────────────────────────────────

CONSENT = {"媽媽": {"U2"}, "爸爸": {"U1"}}


@pytest.mark.parametrize("speaker, said", [
    ("U3", "媽媽說他明天要開刀"), ("U3", "媽媽要陪他去回診"), ("U3", "媽媽說他血糖又飆高"),
    ("U2", "明天要陪著去複診"), ("U2", "明天早上八點回診"), ("U2", "我們家那口子明天開刀"), ("U2", "家裡那位要回診"),
    ("U2", "內人明天回診"), ("U3", "媽媽明天帶去回診"), ("U2", "誰能載我公公回診"), ("U3", "你娘明天回診"), ("U2", "他明天回診"), ("U2", "我公公明天開刀"), ("U3", "爸媽明天回診"),
])
def test_anything_unclear_waits_while_either_parent_is_paused(speaker, said):
    roles = dd.health_roles(said, [row(said, speaker)], CONSENT, NAMES)
    assert dsend.ANY_PARENT in roles or set(roles) == {"爸爸", "媽媽"}


@pytest.mark.parametrize("speaker, said, expected", [
    ("U3", "爸爸明天回診", ["爸爸"]), ("U3", "明天帶爸爸去回診", ["爸爸"]), ("U2", "週四回診，誰能載我", ["媽媽"]),
    ("U2", "我膝蓋痛要看醫生", ["媽媽"]), ("U2", "我明天回診", ["媽媽"]), ("U3", "我明天回診", []),
])
def test_even_a_clear_subject_waits_while_either_parent_is_paused(speaker, said, expected):
    """QA 第 4 輪 L3、D26：不再分辨「很確定在講誰」。"""
    assert dd.health_roles(said, [row(said, speaker)], CONSENT, NAMES) == expected + [dsend.ANY_PARENT]


# ── K3 號碼：遮掉那一段，條目留著 ─────────────────────────────────────────

PARTS = [("358", "1234"), ("2712", "3456"), ("912", "345", "678"), ("822", "1234", "5678", "9012"), ("03", "358", "1234"),
         ("822", "1234", "1030", "1545", "2010"), ("10", "30", "45", "12", "26")]
SEPARATORS = ["-", " ", "/", "、", ".", "·", "—", ":", "+", "~", "*", " - ", ",", "，"]


def test_no_long_number_is_ever_shown_and_the_item_stays():
    wrong = []
    for parts, separator in itertools.product(PARTS, SEPARATORS):
        said = "水電師傅電話" + separator.join(parts) + "明天記得打"
        shown = dd.mask_numbers(dd.display_text(said))
        if parts[-1] in shown or "水電師傅" not in shown or "明天記得打" not in shown or not dd.hidden_contact(said):
            wrong.append((said, shown))
    assert wrong == []


def test_the_listed_item_hides_only_the_number():
    said = "明天打給水電師傅" + "-".join(PARTS[0])
    add("m1", "U1", said, ts(9))
    items, _ = check([one(said, cat="ask")])
    assert items[0].text == "明天打給水電師傅（號碼見原文）"


@pytest.mark.parametrize("text", ["12/26-1/11在台中", "社區游泳池0600-2200開放", "冷氣報價32,000元", "帳戶存5000塊", "2026/12/26 14:30開會"])
def test_dates_times_and_amounts_are_not_masked(text):
    assert dd.mask_numbers(text) == text


# ── K4 縣市 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, page, failure", [
    ("桃園明天放颱風假", "台南12/23放颱風假", "verify_place_not_in_evidence"),
    ("桃園明天交通管制", "台中12/23交通管制", "verify_place_not_in_evidence"),
    ("桃園明天停水", "12/23停水 鳳山區、三民區", "verify_place_not_in_evidence"),
    ("桃園明天放颱風假", "桃園12/23放颱風假（中央社記者王小明台北22日電）", ""),
    ("明天放颱風假", "台南12/23放颱風假", ""),
])
def test_a_named_city_needs_the_same_city(text, page, failure):
    item = dd.Item(cat="decision", src=[1], text=text, when_day=dd.date(2026, 12, 23))
    assert dd.evidence_row_failure(item, page) == failure


def test_without_a_city_the_notice_title_is_shown():
    def label(title, snippet=""):
        return dd.source_label("中央社", "明天停水", [{"title": title, "snippet": snippet}])

    assert "台南" in label("台南12/23放颱風假 - 中央社") and "- 中央社" not in label("台南12/23放颱風假 - 中央社")
    assert "鳳山區" in label("12/23停水 鳳山區、三民區")
    assert "等 5 縣市" in label("12/23停班停課一覽", "台北、基隆、桃園、新竹、苗栗")
    assert "example" not in label("停水請看 https://example.com/a")
    assert dd.source_label("中央社", "桃園明天停水", [{"title": "桃園停水", "snippet": ""}]) == "中央社"


# ── K5 沒有連結的連鎖訊息；N6、N7 ─────────────────────────────────────────


def _asked(said, answer, seen=None):
    add("m1", "U1", said, ts(9))
    items, result = check([one(said.split(" https")[0][:30], cat="decision")])
    rows = {r.n: r for r in dd.collect(G, ts(0), ts(21, 30))}

    def judge(system, user, timeout_s=0):
        if seen is not None:
            seen.append(user)
        return answer

    dd.mark_health(items, rows, result, dd.Deadline(100), judge=judge, consent_ids={}, names=NAMES, states={})
    return items[0]


ENDINGS = ["請轉發給你的家人", "分享給需要的人", "好文轉發給您", "分享給你愛的人", "轉發到三個群組就有好運", "轉傳出去", "請轉給長輩",
           "分享到各個群組", "轉貼給更多人", "分享給身邊的朋友", "記得轉發"]


@pytest.mark.parametrize("ending", ENDINGS)
def test_chain_messages_are_verified_unless_the_model_says_it_is_their_own(ending):
    assert _asked("每天喝檸檬水可以排毒，" + ending, '{"health": []}').must_verify


def test_two_answers_count_as_no_answer():
    assert _asked("冰箱決定買這台 https://example.com/a", '{"health": [], "own": [1]} 更正 {"health": [], "own": []}').must_verify


def test_long_messages_show_both_ends_to_the_model():
    seen = []
    _asked("週六早上九點新家交屋，" + "中" * 300 + "文章結尾", '{"health": [], "own": []}', seen)
    assert "新家交屋" in seen[0] and "文章結尾" in seen[0] and "中間省略" in seen[0]
