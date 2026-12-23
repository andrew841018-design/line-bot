"""每日重點整理：QA 第 4 輪（2026-12-23，0350c6b）找到的問題 L1～L5。例句全是合成的，號碼用拼的。"""

import itertools

import pytest

import digest_send as dsend
import jobs.daily_digest as dd
from test_daily_digest_job import G, NAMES, _env, add, never, ts  # noqa: F401
from test_digest_qa_findings import check, one
from test_digest_qa_round3 import CONSENT, row

EIGHT = "2712" + "3456"
MOBILE = ("912", "345", "678")


# ── L1 號碼 ───────────────────────────────────────────────────────────────

AFTER = ["，萬一沒接就傳訊息", " 元大銀行", " 萬泰", "元月再打", "塊頭大的那位", " 萬華店", "，元旦前打", "萬事拜託", ""]
BEFORE = ["水電師傅", "匯到帳戶 ", "3月 ", "12月", "2026年底打 ", "師傅的電話是"]


def test_words_around_a_number_never_let_it_through():
    wrong = []
    for before, after in itertools.product(BEFORE, AFTER):
        for number in (EIGHT, "-".join(MOBILE), ".".join(MOBILE), "2023" + ".4567", "02-" + EIGHT):
            shown = dd.mask_numbers(dd.display_text(before + number + after))
            if number[-4:] in shown or number[:4] in shown.replace("2026年", ""):
                wrong.append(shown)
    assert wrong == []


@pytest.mark.parametrize("separator", ["\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "x", "X", "×", "#", ";", "=", "‧", "'", "。", "→", "轉", "~"])
def test_unusual_separators_are_masked(separator):
    assert MOBILE[2] not in dd.mask_numbers("師傅電話" + separator.join(MOBILE))


@pytest.mark.parametrize("text", ["社區大門密碼改成8520", "提款卡密碼設0512", "提款卡密碼「0512」", "wifi密碼換成 home8520"])
def test_a_changed_password_is_masked(text):
    shown = dd.mask_numbers(text)
    assert dd.NUMBER_MASK in shown and "8520" not in shown and "0512" not in shown


@pytest.mark.parametrize("text", [
    "房貸1,280,000元要繳", "修車32,000-35,000元", "預算1,200,000 - 1,500,000元", "匯到帳戶 5000元", "3月15日繳5000元", "3月15 去台中",
    "2026年2月去日本", "2026 跨年去台中", "12/26-1/11在台中", "社區游泳池0600-2200開放", "忘記密碼就去3樓問",
])
def test_amounts_and_dates_stay(text):
    assert dd.mask_numbers(text) == text


# ── L2 附註的金額 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("said, amount", [("年底前還清15,600", "15,600"), ("月底前要繳 1,280,000 元", "1,280,000"), ("年底前還清15，600", "15,600")])
def test_the_note_never_shows_half_an_amount(said, amount):
    note = dd.when_note("還清要繳", [row(said)], False)
    assert note == "" or amount in note


def test_a_comma_between_clauses_still_splits():
    assert dd.when_note("繳管理費", [row("月底要繳管理費，300元的那個不用")], False) == "月底要繳管理費"


# ── L3 有家長暫停 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("speaker, said", [
    ("U3", "我剛跟醫生談過，下週三開刀"), ("U3", "我在醫院，明天早上開刀"), ("U3", "我去拿藥，血壓藥又換了"), ("U3", "媽媽說明天要開刀"),
    ("U3", "媽媽在醫院顧，明天開刀"), ("U3", "跟媽媽說一下，明天十點照胃鏡"), ("U2", "我明天有空，下午三點回診"), ("U3", "爸爸明天回診"),
])
def test_every_health_item_waits_while_a_parent_is_paused(speaker, said):
    roles = dd.health_roles(said, [row(said, speaker)], CONSENT, NAMES)
    assert dsend.ANY_PARENT in roles or set(roles) == {"爸爸", "媽媽"}


# ── L4 公告沒寫縣市 ───────────────────────────────────────────────────────


def _label(title, snippet):
    return dd.source_label("台灣自來水公司", "明天停水", [{"title": title, "snippet": snippet}])


def test_a_notice_without_a_city_says_so():
    assert _label("停水公告", "12月23日中正路停水") == "台灣自來水公司「停水公告」，沒寫縣市"
    assert _label("停水公告", "12月23日中正路停水（記者王小明高雄報導）").endswith("，沒寫縣市")
    assert "沒寫縣市" not in _label("停水公告", "12月23日高雄停水")
    assert "沒寫縣市" not in _label("高雄停水公告", "12月23日中正路停水")
    assert "沒寫縣市" not in _label("12/23 全台停水公告", "全台停水")


# ── L5 回覆一則分享時重講一次說法 ─────────────────────────────────────────


@pytest.mark.parametrize("shared", ["【必看】每天倒立三分鐘可以治近視", "這個很準 https://example.com/a", "每天倒立三分鐘可以治近視，請轉發"])
@pytest.mark.parametrize("answer, verified", [('{"health": []}', True), ('{"health": [], "own": []}', True), ('{"health": [], "own": [1]}', False)])
def test_repeating_a_shared_claim_is_verified_unless_it_is_their_own(shared, answer, verified):
    add("m1", "U1", shared, ts(9))
    add("m2", "U2", "這個真的有效，每天倒立三分鐘可以治近視", ts(9, 5), quoted="m1")
    rows = {r.n: r for r in dd.collect(G, ts(0), ts(21, 30))}
    reply = [n for n, r in rows.items() if r.text.startswith("這個真的有效")]
    items, result = check([one("每天倒立三分鐘可以治近視", cat="decision", src=reply)])
    dd.mark_health(items, rows, result, dd.Deadline(100), judge=lambda *a, **k: answer, consent_ids={}, names=NAMES, states={})
    assert items[0].must_verify is verified
