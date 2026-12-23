"""每日重點的三條界線：什麼不送 Gemini、什麼一定要查證、什麼不能豁免闢謠頁（修完再審第 2 輪 B1、B2、B4、B5）。

這三個判斷兩輪審查都還漏，所以不靠零星例句：評測集 eval/digest_boundary_cases.jsonl，加上組合出來的大量句子。
例句全是合成的。
"""

from __future__ import annotations

import email.utils
import itertools
import json
import time
from pathlib import Path

import pytest

from jobs import daily_digest as dd

CASES = [
    json.loads(line)
    for line in (Path(__file__).parent / "eval" / "digest_boundary_cases.jsonl").read_text(encoding="utf-8").splitlines()
]
FRESH = email.utils.formatdate(time.time() - 86400)


def texts(kind):
    return [case["text"] for case in CASES if case["kind"] == kind]


def row(text, forwarded=False):
    return dd.Row(1, "m1", "U1", "成員甲", 0, text, forwarded)


# ── 不送 Gemini ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", texts("gemini_withhold"))
def test_family_money_and_losses_stay_off_gemini(text):
    assert dd.gemini_private(text)


@pytest.mark.parametrize("text", texts("gemini_send"))
def test_plain_scam_reminders_and_plans_still_go_to_gemini(text):
    """D22「詐騙提醒例外照送」：只因提到銀行、ATM 或「詐騙電話」這種名詞被擋的，照送。"""
    assert not dd.gemini_private(text)


WHO = ("爸", "媽媽", "阿姨", "舅舅", "我", "我們家", "姊")
FAMILY_EVENTS = (
    "的信用卡被盜刷", "的帳戶剩不多", "的定存要解約", "被詐騙", "被騙", "遭詐騙", "把錢匯給他了", "把現金交給對方了",
    "的存款都領出來了", "的卡被停", "的貸款沒過", "上次受騙", "的密碼給出去了", "要去看醫生",
)
CUES = ("假冒銀行的人打來，", "接到詐騙電話，", "自稱銀行的人說，", "冒充客服，", "釣魚簡訊說，", "有人打來說是銀行，")
CAUTIONS = ("，大家小心", "，別理", "，不要信", "，別上當", "，我掛掉")


def test_no_combination_of_scam_words_unlocks_a_family_event():
    """不管前後接什麼詐騙字、提醒字，家人自己的帳務、損失、就醫都不送。"""
    leaked = []
    for who, event, cue, caution in itertools.product(WHO, FAMILY_EVENTS, CUES, CAUTIONS):
        for text in (cue + who + event + caution, who + event + "，" + cue + caution[1:]):
            if not dd.gemini_private(text):
                leaked.append(text)
    assert leaked == []


# ── 一定要查證 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", [case for case in CASES if case["kind"] == "verify"], ids=lambda c: c["cat"] + "-" + c["text"][:12])
def test_warning_words_are_always_verified(case):
    assert dd.needs_verification(case["cat"], False, case["text"], [row(case["text"])])


@pytest.mark.parametrize("case", [case for case in CASES if case["kind"] == "free"], ids=lambda c: c["cat"] + "-" + c["text"][:12])
def test_own_scam_calls_and_plans_are_not_verified(case):
    assert not dd.needs_verification(case["cat"], False, case["text"], [row(case["text"])])


def test_a_second_message_with_first_person_does_not_waive_verification():
    """B1：甲說帳戶要重新驗證，乙回「我等等去弄」，模型兩則都列進來源：照樣要查。"""
    sources = [row("國泰世華帳戶要重新驗證，不驗證會被凍結"), row("我等等去弄")]
    assert dd.needs_verification("ask", False, "帳戶要重新驗證", sources)


FRAMES = ("我跟大家說，{}", "我看到{}", "剛剛{}", "{}，我先跟你們講", "我們決定{}", "爸說{}", "{}", "我家{}，我去處理")
CLAIMS = ("停水", "停電", "斷水", "斷電", "停班", "停課", "帳戶凍結", "重新驗證", "有補助", "領津貼", "可以退稅", "漲價", "要罰款", "封路", "新制上路")


def test_every_warning_word_is_verified_in_every_frame():
    missed = []
    for frame, claim, cat in itertools.product(FRAMES, CLAIMS, dd.CATEGORIES):
        text = frame.format("明天" + claim)
        if not dd.needs_verification(cat, False, text, [row(text)]):
            missed.append((cat, text))
    assert missed == []


# ── 闢謠頁否決 ────────────────────────────────────────────────────────────

CAUTION_PAGE = {"url": "https://www.nhi.gov.tw/news/21", "title": "健保署提醒：健保卡換新 民眾勿信",
                "snippet": "健保署表示，近期有關健保卡都要換新、重新登記的訊息，民眾勿信、勿轉傳，有疑問撥打165。", "published": FRESH}
CLAIM_PAGE = {"url": "https://www.nhi.gov.tw/news/22", "title": "澄清：健保卡不需換新",
              "snippet": "健保署澄清，網傳健保卡都要換新、重新登記是謠言，請民眾不要相信。", "published": FRESH}
SCAM_PAGE = {"url": "https://165.npa.gov.tw/news/23", "title": "假冒健保署簡訊詐騙，請勿點擊連結",
             "snippet": "近期有人冒充健保署名義發送簡訊，誘騙點擊連結，請民眾勿信，有疑問撥打165。", "published": FRESH}


def verify(text, page):
    judged = []

    def judge(system, user, timeout_s=0):
        judged.append(user)
        return '{"stance": "supports"}'

    result = dd.Result()
    item = dd.Item(cat="decision", src=[1], text=text, must_verify=True)
    kept = dd.verify_public([item], result, dd.Deadline(140), judge=judge, judge_is_gemini=False,
                            search=lambda query, budget_s=10.0: [page])
    return kept, result.dropped, judged


@pytest.mark.parametrize("text", texts("veto_caution_page"))
def test_a_rumor_that_swears_it_is_no_scam_is_vetoed_by_a_do_not_believe_page(text):
    kept, dropped, judged = verify(text, CAUTION_PAGE)
    assert kept == [] and judged == [] and dropped["verify_debunked"] == 1


@pytest.mark.parametrize("text", texts("veto_claim_page"))
def test_a_page_that_denies_the_claim_always_vetoes(text):
    """依據頁自己在否認（澄清、謠言）：條目怎麼寫都不能豁免。"""
    kept, dropped, judged = verify(text, CLAIM_PAGE)
    assert kept == [] and judged == [] and dropped["verify_debunked"] == 1


@pytest.mark.parametrize("text", texts("scam_reminder_passes"))
def test_a_real_scam_reminder_is_still_confirmed_by_165(text):
    kept, _dropped, judged = verify(text, SCAM_PAGE)
    assert [item.source_org for item in kept] == ["165 反詐騙「假冒健保署簡訊詐騙，請勿點擊連結」"] and len(judged) == 1
