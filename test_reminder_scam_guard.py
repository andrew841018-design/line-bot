"""A message that looks like a forwarded scam notice never becomes a reminder (Andrew 2026-12-24).

Asked for or not: a family member who asks for one in the same message gets a fixed reply that asks for
a separate message.  Every sentence here is made up for the test; none comes from the family group.
Plan and reviews: ops/state/line_bot_scam_and_late_resend_20261224/; the detection and its review notes
(r1–r4, PLAN_v4) come from ops/state/line_bot_scam_reminder_guard_20261120/.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_support_timing import cpu_seconds, forbid_other_threads


S1 = (
    "［果果支援中心］安全提醒：我們偵測到您的帳戶有未成功的購買："
    "禮品卡 5 張共 NT$15,000，付款失敗。為了保護您的帳戶，"
    "請於 12/01 21:00 前聯絡客服專線處理。"
)
S2 = "【郵局通知】您的包裹因地址不完整無法投遞，請於 12/3 前點擊連結更新：https://example.test/a"
S3 = "【某某銀行】您的帳戶出現異常交易已暫時凍結，請於今晚 22:00 前撥打客服專線 02-0000-0000 解除。"
S4 = "親愛的用戶：您的 ETC 尚有欠費未繳，逾期將處罰鍰，請於 11/30 前至 https://example.test/b 繳費。"
S5 = "大家看這個\n" + S1
HDR = "帳戶異常已鎖定，請於 12/01 21:00 前點擊連結驗證 https://example.test/v"
BANK = "【某某銀行】貴戶帳戶出現異常交易已暫時凍結，請於 12/01 22:00 前撥打客服專線 02-0000-0000 解除。"
CLINIC = "【某某醫院】12/03 上午 10:00 回診提醒：您的健保卡已停用，請於回診前聯絡客服專線處理"  # privacy-safe-fixture
# One line, no date of its own.
NOTICE = "【某某銀行】您的帳戶異常已凍結，請撥打客服專線 02-0000-0000 解除。"
# Over several lines: a label on its own line, the voice, the bait, a line with no mark, the contact, the link.
NOTICE_LINES = (
    "【溫馨提醒】\n"
    "親愛的用戶您好，我們偵測到您的帳戶有未成功的購買\n"
    "禮品卡 5 張共 NT$15,000\n"
    "狀態：等待付款\n"
    "請於 12/01 前聯絡客服專線 02-0000-0000 處理\n"
    "https://example.test/pay"
)
# A notice whose marks only show across its line breaks (【某某⏎銀行】, 帳戶⏎已鎖定, 聯絡⏎客服): no single
# line has one, yet the message as a whole is scam-looking.
CROSS_LINES = "咪寶提醒我 12/01 21:00 打給銀行\n【某某\n銀行】帳戶\n已鎖定，請聯絡\n客服"
# Nothing of these may reach a reminder, a receipt or the reminder list.
NOTICE_WORDS = (
    "02-", "0000", "http", "example.test", "客服專線", "【", "［", "[", "禮品卡", "支援中心", "NT$",
    "凍結", "親愛的", "您", "等待付款",
)

SCAMS = [
    S1, S2, S3, S4, S5, NOTICE, NOTICE_LINES, CROSS_LINES,
    "［果果支援中心］" + HDR,
    "【果果支援中心】" + HDR,
    "大家小心\n【果果支援中心】" + HDR,
    "大家小心\n［果果支援中心］" + HDR,
    "【監理服務網】提醒事項：您的汽車燃料費已逾期未繳，請於 12/10 前點擊連結繳納 https://example.test/m",
    "【某電信】您的帳單已逾期未繳，請於 12/5 前點擊連結繳費，並將繳費日加入提醒 https://example.test/q",
    "【某銀行】您的帳戶異常，請聯​絡客​服處理",
    "【郵局】您的包裹因地址不完整無法投遞，請點選：ｈｔｔｐｓ：／／ｅｘａｍｐｌｅ．ｔｅｓｔ／ａ",
    "USPS: Your package could not be delivered due to an incomplete address. "
    "Please update at https://usps.example.test by 12/01.",
    "【Netflix】您的付款資訊已過期，帳戶將被暫停，請於 12/2 前更新付款方式 https://example.test/n",
    "【某某購物】您的訂單因設定錯誤將重複扣款，請於今晚 21:00 前致電 02-0000-0000 解除分期",
    "【台灣電力】您的電費已逾期，將於明日停止供電，請點擊連結繳費 https://example.test/p",
    "【健保署】您的健保卡即將停用，請撥打 02-0000-0000 由專人為您服務",
    "【蝦皮】您的訂單付款失敗，請於今晚 23:59 前至reurl.cc/AbCd 更新",
    "【某銀行】您的帳戶異常，請於 12/1 前至官網確認",
    "Ｇｉｆｔ Ｃａｒｄ 付款失敗，親愛的用戶請點此連結 ｗｗｗ．ｅｘａｍｐｌｅ．ｔｅｓｔ",
    "您購買的 Apple 禮品卡付款失敗，請於今晚 23:59 前聯繫 Apple 支援 https://example.test/x",
    "請您於 12/01 前聯絡客服專線，您購買的禮品卡付款失敗",
    "Dear Customer, your Apple ID has been LOCKED. Click https://example.test/x to verify.",
    BANK,
    CLINIC,
]

NOT_SCAMS = [
    "明天下午三點打給銀行客服問信用卡扣款失敗的事",
    "記得 12/1 前繳電話費",
    "【台電】您的電費帳單已出帳，繳費期限 12/5。",
    "您好，明天晚上七點家庭聚餐請準時",
    "週六上午十點帶阿嬤去醫院",
    "12/2 早上九點去銀行處理帳戶凍結的事",
    "爸，您明天 10 點去銀行處理信用卡停用的事，有問題撥打客服專線",
    "您好，我的 Android 手機異常，明天下午兩點拿去門市，詳情 https://example.test/s",
    "我們發現阿公的帳戶被盜用了，明天下午兩點要帶他去銀行，記得先聯絡客服專線",
    "剛接到電話說我的帳戶異常要我聯絡客服，週六下午三點要去銀行問清楚",
    "【牙醫診所】您預約 12/3 上午 10:00 洗牙，如需更改請致電客服專線",  # privacy-safe-fixture
    "【家庭聚餐】12/24 晚上 6 點在阿嬤家，請準時",
    "早安！祝您平安喜樂，12/1 中午 12 點記得來吃飯",
    "【健身房】您的會員將於 12/31 到期，續約請點擊連結 https://example.test/g",
    "[圖片]\n剛剛收到說帳戶異常要點擊連結的簡訊，12/1 下午兩點要去銀行問",
    # a family member talking to an elder (post review r1, seat 1 C2)
    "媽，您的信用卡被盜用了，明天下午兩點記得撥打客服專線停卡",
    "爸，您訂的機票退款還沒下來，明天早上9點記得聯絡客服問一下",
    "媽，您的發票中獎了！12/5 去 7-11 領獎，兌獎說明 https://example.test/i",
    "爸，您的退稅下來了，明天去郵局領，詳情 https://example.test/r",
    "奶奶您的手機門號停用了，明天我帶您去門市，客服中心說要本人",
    "阿公您的悠遊卡退款，記得 12/3 去捷運站客服中心辦",
    "爸您有一筆罰鍰，12/10 前要繳，連結 https://example.test/f",
    "媽，您的 LINE 帳號被盜用了，大家先不要點她傳的連結，明天帶她去門市",
    "爸，您近期的電話費已逾期，明天記得去繳，或用 https://example.test/t 繳",
    "媽，您在網購的訂單付款失敗，我晚上 8 點幫您重新下單，連結 https://example.test/o",
    "爸您的健保卡異常，明天 9 點去醫院時請洽櫃台，或先打 02-1234-5678",  # privacy-safe-fixture
    # family notes with a header (Andrew 11/20: 【】 family notes are not scams; seat 2 I1)
    "【提醒】爸的信用卡被盜用了，明天 10 點要去銀行，記得先撥打客服專線",
    "【重要】阿嬤的健保卡停用了，明天早上 9 點去辦，電話請洽 02-0000-0000",
    "【家族旅遊】訂房付款失敗，12/5 前我會再刷一次，訂房網址 https://example.test/h",
    "【提醒】爸的信用卡被盜用了，明天早上九點記得聯絡客服停卡",
    "【通知】水費已逾期，請於 12/5 前確認繳費",
    "【提醒】ETC 欠費了，記得 12/1 前上 https://example.test/etc 繳費",
    "[公告] 媽的健保卡停用了，週六上午 10 點去區公所前先撥打 1957 專線",
    "提醒大家：週六下午兩點有退稅說明會，詳情 https://example.test/x，敬請準時",
    "12/2 早上九點去銀行處理帳戶凍結的事，網址 https://example.test/your-account",
]

# Post review r2, seat 1 C3: the whole header is a plain label, or it names the family.
C3_HEADERS = [
    "【溫馨提醒】", "【重要提醒】", "【小提醒】", "【提醒一下】", "【提醒大家】", "【緊急通知】", "【重要通知】",
    "【注意事項】", "【備忘錄】", "【轉發】", "【轉知】", "【家人注意】", "【老公】", "【阿姨】", "【叔叔】",
    "【女兒】", "[重要通知]", "[溫馨提醒]", "【重要】", "【緊急】", "【請注意】", "【最新公告】", "【友善提醒】",
    "【特別注意】", "【待辦】", "【備忘】", "【事項】", "【老婆】", "【兒子】", "【伯伯】", "【姑姑】", "【舅舅】",
    "【長孫】",
    # post review r3, seat 1 C3: a label or family word in it, and no sender or topic word
    "【提醒事項】", "【待辦事項】", "【叮嚀】", "【備註】", "【行事曆】", "【注意！】", "【小舅】", "【大伯】",
    "【媳婦】", "【父母】", "【長輩】", "[叮嚀]", "【阿嬤的提醒】",
]
# A header that names who sends it or why still counts as official, alone.
OFFICIAL_HEADERS = [
    "【郵局通知】", "【欠費通知】", "【某某銀行】", "［果果支援中心］", "[某某銀行通知]", "【監理服務網】",
    "【安全提醒】", "【帳戶通知】", "【包裹提醒】", "【銀行叮嚀】",
]
# Post review r2, seat 1 C4: with a family address right before 您 anywhere, no 您… voice counts.
C4_FAMILY = [
    "媽，您的信用卡被盜用了，明天下午兩點帶您的身分證去銀行，記得先撥打客服專線",
    "媽，您明天去銀行處理帳戶凍結的事，您的身分證記得帶，有問題撥打客服專線",
    "婆婆您的帳戶被凍結了，明天 10 點我帶您去銀行，先撥打客服專線",
    "公公、您的健保卡停用了，明天記得撥打 1957 專線",
    "岳母…您的信用卡被盜用了，明天先聯絡客服專線停卡",
    "岳父您有一筆退稅，記得聯絡客服中心問一下",
    "阿伯.您的帳戶異常，明天我陪您去銀行，先打客服專線",
    "伯父，您的門號停用了，明天去門市前先撥打客服專線",
    "伯母，…您的退款下來了，明天記得聯絡客服",
    "嬸嬸您的訂單付款失敗，我晚上幫您聯絡客服",
    "姑丈～您的帳戶被盜用了，記得聯絡客服專線",
    "姨丈！您的信用卡異常，明天撥打客服專線問",
    "乾爹，您的退稅下來了，記得致電客服中心確認",
    "乾媽您的包裹無法投遞，地址不完整，我幫您聯絡客服",
    "媽……您的帳戶被盜用了，記得撥打客服專線",
    # post review r3, seat 1 C3: a few words between the address and 您, and more addresses
    "阿嬤，跟您說，您的帳戶被盜用了，明天記得撥打客服專線",
    "父親您的信用卡被盜用了，記得聯絡客服專線",
    "母親大人，您的帳戶異常，明天先撥打客服專線",
    "外公～～～～～～～您的退款下來了，記得聯絡客服",
    "爸，陪您去銀行之前，您的帳戶異常要先撥打客服專線",
]
# ... while a header, 親愛的用戶, 我們偵測到 and "your" still count there.
C4_STILL_SCAMS = [
    "媽，您看這個是不是真的？【郵局通知】包裹因地址不完整無法投遞，請點擊連結更新 https://example.test/a",
    "爸您看，親愛的用戶：帳戶已鎖定，請點擊連結驗證 https://example.test/v",
    "媽，您看：我們偵測到帳戶異常登入，請撥打客服專線 02-0000-0000",
    "媽您看 Your account is locked, click https://example.test/v to verify",
]


@pytest.mark.parametrize("text", SCAMS + C4_STILL_SCAMS)
def test_scam_notices_are_detected(text):
    import scam_notice

    assert scam_notice.looks_like_scam_notice(text), scam_notice.signals(text)


@pytest.mark.parametrize("text", NOT_SCAMS + C4_FAMILY)
def test_family_messages_and_ordinary_notices_are_not_scams(text):
    import scam_notice

    assert not scam_notice.looks_like_scam_notice(text), scam_notice.signals(text)


@pytest.mark.parametrize("header", C3_HEADERS)
def test_a_family_header_is_no_official_voice(header):
    import scam_notice

    text = header + "阿公的帳戶被盜用了，明天下午兩點去銀行前先撥打客服專線"
    assert scam_notice.signals(text) == "trouble,action"


@pytest.mark.parametrize("header", OFFICIAL_HEADERS)
def test_a_sender_or_topic_header_still_counts(header):
    import scam_notice

    text = header + "包裹因地址不完整無法投遞，請點擊連結更新 https://example.test/a"
    assert scam_notice.signals(text) == "trouble,action,tone"


def test_a_you_without_a_family_address_still_counts():
    import scam_notice

    assert scam_notice.signals("您的帳戶被盜用了，明天撥打客服專線處理") == "trouble,action,tone"


@pytest.mark.parametrize(
    ("text", "signals"),
    [
        ("【某某中心】您的帳戶有未成功的購買：禮品卡付款失敗。", "trouble,tone"),
        ("【某某中心】您好，請於 12/1 前聯絡客服專線確認資料。", "action,tone"),
        ("帳戶有未成功的購買，禮品卡付款失敗，12/1 前聯絡客服專線", "trouble,action"),
    ],
)
def test_all_three_signal_groups_are_required(text, signals):
    import scam_notice

    assert scam_notice.signals(text) == signals
    assert not scam_notice.looks_like_scam_notice(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("【某銀行】您的帳戶一二三四五六七八異常，請撥打客服專線", True),
        ("【某銀行】您的帳戶一二三四五六七八九異常，請撥打客服專線", False),
        ("【某銀行】您的禮品卡已寄出，請聯絡一二三四五六七八九十一二客服", True),
        ("【某銀行】您的禮品卡已寄出，請聯絡一二三四五六七八九十一二三客服", False),
    ],
)
def test_gap_limits_are_fixed(text, expected):
    import scam_notice

    assert scam_notice.looks_like_scam_notice(text) is expected


@pytest.mark.parametrize("value", [None, "", 123, b"bytes", object(), ["a"], "帳戶異常" * 12500])
def test_detection_takes_any_input(value):
    import scam_notice

    assert scam_notice.looks_like_scam_notice(value) in (True, False)


# --- the gate in reminder_intent: any scam-looking notice, whoever asked -------------------------------


ASKED = [
    "幫我提醒 12/01 21:00 打給客服：" + S1,
    "咪寶提醒我 12/01 21:00 打給客服 " + S1,
    S1 + "\n幫我提醒 12/01 21:00 打給客服",
    "咪寶提醒我 12/01 21:00 打給客服\n" + NOTICE,
    "提醒事項：12/10 繳燃料費\n【監理服務網】您的汽車燃料費已逾期未繳，請點擊連結 https://example.test/m",
]


@pytest.mark.parametrize("text", SCAMS + ASKED)
def test_is_scam_notice_does_not_care_who_asked(text):
    import reminder_intent

    assert reminder_intent.is_scam_notice(text)


@pytest.mark.parametrize("text", NOT_SCAMS + C4_FAMILY)
def test_is_scam_notice_leaves_family_messages_alone(text):
    import reminder_intent

    assert not reminder_intent.is_scam_notice(text)


@pytest.mark.parametrize("text", [S1, S2, S3, S4, S5, "這也提醒我要注意：" + BANK, *ASKED])
def test_a_candidate_from_a_scam_notice_is_rejected_whoever_asked(text):
    """Calendar, regex, schedule lists, the queue and TODO read the whole message: never from a notice (r2 seat 1 I2)."""
    import reminder_intent

    assert reminder_intent.should_reject_reminder_candidate(text, "打給客服")


@pytest.mark.parametrize(
    "text",
    [
        "【監理服務網】提醒事項：您的汽車燃料費已逾期未繳，請於 12/10 前點擊連結繳納 https://example.test/m",
        "【某電信】您的帳單已逾期未繳，請於 12/5 前點擊連結繳費，並將繳費日加入提醒 https://example.test/q",
        "幫我提醒 12/01 21:00 打給客服：" + S1,
    ],
)
def test_the_scam_check_comes_before_the_explicit_check(text):
    """Each of these matches reminder_intent's own explicit pattern (提醒事項：, 加入提醒, 幫我提醒)."""
    import reminder_intent

    assert reminder_intent._EXPLICIT_CREATE_RE.search(reminder_intent._normalize_source(text))
    assert reminder_intent.should_reject_reminder_candidate(text, "繳費")


def test_the_scam_check_comes_after_the_negation(caplog):
    import reminder_intent

    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert reminder_intent.should_reject_reminder_candidate("不要提醒我這個 " + S1, "打給客服")
    assert _gate_lines(caplog) == []


def test_family_todo_about_a_bank_problem_is_kept():
    import reminder_intent

    text = "明天下午三點打給銀行客服問信用卡扣款失敗的事"
    assert not reminder_intent.should_reject_reminder_candidate(text, "打給銀行客服問信用卡扣款失敗的事")


def test_the_no_commitment_gate_is_unchanged():
    """Calendar cancellations, follow-ups and transit rewrites still read the message."""
    import reminder_intent

    for text in (S1, S2, S3, S4):
        assert not reminder_intent.is_obvious_noncommittal_source(text)


# --- logging: one line, no message text; a broken check fails open --------------------------------


def _gate_lines(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "reminder_intent"]


def _no_message_text_logged(caplog):
    for record in caplog.records:
        for word in ("禮品卡", "02-0000", "客服專線", "支援中心", "凍結"):
            assert word not in record.getMessage()


def test_the_gate_logs_one_line_without_the_message(caplog):
    import reminder_intent

    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert reminder_intent.is_scam_notice(S1, via="handler")
        assert not reminder_intent.is_scam_notice("明天下午三點打給銀行客服問信用卡扣款失敗的事", via="handler")
    assert _gate_lines(caplog) == [("INFO", "scam-like notice gated via=handler")]
    _no_message_text_logged(caplog)


def test_the_candidate_check_logs_at_debug_only(caplog):
    """r3 seat 2 I1: should_reject runs once per candidate (calendar_regex: per date); INFO would flood the log."""
    import reminder_intent

    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert reminder_intent.should_reject_reminder_candidate(S1, "聯絡客服專線處理")
    assert _gate_lines(caplog) == []
    with caplog.at_level(logging.DEBUG, logger="reminder_intent"):
        assert reminder_intent.should_reject_reminder_candidate(S1, "聯絡客服專線處理")
    assert _gate_lines(caplog) == [("DEBUG", "scam-like notice gated via=candidate")]
    _no_message_text_logged(caplog)


def test_a_failing_check_reads_as_no_scam_and_logs_the_type_only(monkeypatch, caplog):
    import reminder_intent
    import scam_notice

    def broken(_text):
        raise RuntimeError("must not be logged: " + S1)

    monkeypatch.setattr(scam_notice, "looks_like_scam_notice", broken)
    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert not reminder_intent.is_scam_notice(S1)
        assert not reminder_intent.should_reject_reminder_candidate("幫我提醒 12/01 21:00 打給客服", "打給客服")
    lines = _gate_lines(caplog)
    assert lines == [("WARNING", "scam-like notice check failed error_type=RuntimeError")] * 2
    _no_message_text_logged(caplog)


def test_a_failed_import_is_logged_once_and_reads_as_no_scam(monkeypatch, caplog):
    """r3 seat 2 N3: a missing scam_notice (a half-copied deploy) is tried once, not on every message."""
    import sys

    import reminder_intent

    monkeypatch.setattr(reminder_intent, "_SCAM_NOTICE_MODULE", None)
    monkeypatch.setitem(sys.modules, "scam_notice", None)  # `import scam_notice` raises ImportError
    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert not reminder_intent.is_scam_notice(S1)
        assert not reminder_intent.is_scam_notice(S1)
    assert _gate_lines(caplog) == [("WARNING", "scam-like notice check failed error_type=ModuleNotFoundError")]


# --- the two reminder models are never asked about a scam-looking notice -------------------------------


def _fake_gemini(monkeypatch, payload: str):
    import gemini_client

    calls = []

    def generate_content(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(text=payload)

    monkeypatch.setattr(
        gemini_client,
        "_client",
        SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)),
    )
    monkeypatch.setattr(gemini_client, "_track_usage", lambda _response: None)
    return calls


_ANSWER = '{"action":"打給客服","year":2026,"month":12,"day":1,"hour":21,"minute":0}'


@pytest.mark.parametrize("text", [S1, *ASKED])
def test_gemini_is_not_asked_about_a_scam_notice(monkeypatch, caplog, text):
    import gemini_client

    calls = _fake_gemini(monkeypatch, _ANSWER)
    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert gemini_client.extract_reminder(text, today_iso="2026-11-20 Friday") is None
    assert calls == []
    assert ("INFO", "scam-like notice gated via=precheck") in _gate_lines(caplog)


def test_gemini_reads_the_family_words(monkeypatch):
    import gemini_client

    calls = _fake_gemini(monkeypatch, _ANSWER)

    result = gemini_client.extract_reminder("幫我提醒 12/01 21:00 打給客服", today_iso="2026-11-20 Friday")

    assert len(calls) == 1
    assert result is not None and (result["month"], result["day"], result["hour"]) == (12, 1, 21)


def test_gemini_still_reads_a_message_when_reminder_intent_has_no_scam_check(monkeypatch):
    """r3 seat 2 N3: a half-deployed reminder_intent must not turn into an exception (read as model unavailable)."""
    import gemini_client
    import reminder_intent

    class ReminderIntentWithoutScamCheck:
        def __getattr__(self, name):
            if name == "is_scam_notice":
                raise AttributeError(name)
            return getattr(reminder_intent, name)

    monkeypatch.setattr(gemini_client, "reminder_intent", ReminderIntentWithoutScamCheck())
    calls = _fake_gemini(monkeypatch, _ANSWER)

    result = gemini_client.extract_reminder("幫我提醒 12/01 21:00 打給客服", today_iso="2026-11-20 Friday")

    assert len(calls) == 1 and result is not None


@pytest.fixture
def claude_post(monkeypatch):
    import reminder_extract_claude as rec

    rec._reset_state_for_tests()
    # _api_key() only takes a full-length key shape
    monkeypatch.setattr(rec.settings, "reminder_extract_claude_api_key", "sk-ant-" + "a" * 90, raising=False)
    calls = []

    def post(body):
        calls.append(body)
        raise OSError("no network in this test")

    monkeypatch.setattr(rec, "_post", post)
    yield calls
    rec._reset_state_for_tests()


@pytest.mark.parametrize("text", [S1, *ASKED])
def test_claude_is_not_asked_about_a_scam_notice(claude_post, text):
    import reminder_extract_claude as rec

    outcome = rec.try_extract(text, "2026-11-20 Friday")

    assert (outcome.kind, outcome.reason) == ("unusable", "scam")
    assert claude_post == []


def test_claude_reads_the_family_words(claude_post):
    import reminder_extract_claude as rec

    outcome = rec.try_extract("幫我提醒 12/01 21:00 打給客服", "2026-11-20 Friday")

    assert outcome.reason != "scam"
    assert len(claude_post) == 1


# --- quoting a scam notice and asking to add it (main 7403, 7549): the source is not safe --------------


@pytest.mark.parametrize("text", [S1, "幫我提醒 12/01 21:00 打給客服\n" + S1])
def test_a_quoted_scam_notice_is_not_a_follow_up_source(caplog, text):
    """The follow-up paths build the reminder from the whole quoted message (Andrew: never a notice)."""
    import reminder_followup

    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        assert not reminder_followup.source_is_safe(text)
    assert ("INFO", "scam-like notice gated via=followup") in _gate_lines(caplog)


def test_quoted_schedule_capture_of_a_scam_notice_stays_closed():
    import main

    items = [{"action": "聯絡客服專線處理", "date": date.today() + timedelta(days=10), "time": "21:00"}]
    assert not main._schedule_write_allowed(S1, items)


# --- calendar: a scam notice builds no event, whoever asked; the extractor alone still reads a cancellation (main never asks it about a notice) ------


def _fake_calendar_model(monkeypatch, answer: dict):
    import calendar_extractor

    calls = []

    def side_task(*_args, **_kwargs):
        calls.append(1)
        return SimpleNamespace(text=json.dumps(answer, ensure_ascii=False))

    monkeypatch.setattr(calendar_extractor.gemini_client, "side_task_last_tier", side_task)
    return calls


@pytest.mark.parametrize("text", [S1, "咪寶提醒我 12/01 21:00 打給客服\n" + NOTICE, "幫我提醒 12/01 21:00 打給客服：" + S1])
def test_calendar_builds_no_event_from_a_scam_notice(monkeypatch, text):
    import calendar_extractor

    day = (date.today() + timedelta(days=10)).isoformat()
    calls = _fake_calendar_model(
        monkeypatch,
        {"has_event": True, "is_cancellation": False, "title": "打給客服", "date": day, "time": "21:00"},
    )

    result = calendar_extractor.extract(text)

    assert calls == [1]
    assert result["has_event"] is False


def test_calendar_cancellation_next_to_a_scam_notice_still_works(monkeypatch):
    import calendar_extractor

    calls = _fake_calendar_model(
        monkeypatch,
        {"has_event": False, "is_cancellation": True, "cancel_target_keyword": "聚餐"},
    )

    result = calendar_extractor.extract(
        "週六的聚餐取消了。另外大家小心這個：【某某銀行】您的帳戶異常已凍結，請撥打客服專線"
    )

    assert calls == [1]
    assert result["is_cancellation"] is True


def test_calendar_regex_builds_no_event_from_a_scam_notice():
    """58d5d5c built an event titled with the notice's own words from CLINIC."""
    import calendar_regex

    assert calendar_regex.extract_many_regex_only(CLINIC, date(2026, 11, 20), require_time=False) == []


# --- end to end through the reminder handler (temp DB), with what the production handler passes -------


def _future(days=10) -> str:
    d = date.today() + timedelta(days=days)
    return f"{d.month}/{d.day:02d}"


def _model_answer(action: str, day: str) -> str:
    month, dd = (int(part) for part in day.split("/"))
    today = date.today()
    year = today.year if month >= today.month else today.year + 1
    return json.dumps(
        {"action": action, "year": year, "month": month, "day": dd, "hour": 21, "minute": 0}, ensure_ascii=False
    )


def _handler_arguments(text: str):
    """What main's text handler passes for this message: its local parsers and schedule list on the whole
    message (schedule list only without a parse), and its address test (no LINE mention data here)."""
    import main

    precomputed = (
        main._explicit_range_reminder_result(text, "U1")
        or main._explicit_month_reminder_result(text, "U1")
        or main._explicit_single_reminder_result(text, "U1")
    )
    items = main._local_schedule_list_items(text) if precomputed is None else []
    return precomputed, items, main._text_addresses_bot(text)


def _run_handler(monkeypatch, text: str, day: str, queued: list, action: str = "打給客服", items=None):
    import main
    import memory

    calls = _fake_gemini(monkeypatch, _model_answer(action, day))
    precomputed, handler_items, addressed = _handler_arguments(text)
    items = handler_items if items is None else items
    reply = main._maybe_extract_reminder(
        text, "G1", "U1", "m-scam",
        precomputed_result=precomputed, schedule_items=items, addressed=addressed,
    )
    rows = memory.list_pending_reminders("G1")
    report = "\n".join(
        line for index, row in enumerate(rows, 1) for line in main._format_reminder_report_item(row, index)
    )
    return SimpleNamespace(
        reply=reply, rows=len(rows), actions=[row["action"] for row in rows],
        sources=[row["source_text"] for row in rows], report=report, model_calls=len(calls),
        model_text=" ".join(str(c.get("contents")) for c in calls), queued=list(queued),
        precomputed=precomputed, items=items, addressed=addressed,
    )


@pytest.fixture
def handler(monkeypatch, tmp_path):
    import main
    import memory

    monkeypatch.setattr(memory, "_DB_PATH", Path(tmp_path / "scam-guard.db"))
    memory._init_db()
    monkeypatch.setattr(main, "_reminder_extract_claude", None)
    monkeypatch.setattr(main, "_gemini_side_task_allowed", lambda *_a, **_k: True)
    queued = []
    monkeypatch.setattr(memory, "enqueue_pending_reminder", lambda *a, **k: queued.append(a) or 1)

    def run(template: str, days: int = 10, action: str = "打給客服", items=None):
        """``action`` and ``days`` are the fake model's answer (it is asked only when the local parsers cannot
        read it); ``items`` replaces the schedule list the handler would pass."""
        day = _future(days)
        text = template.replace("{d}", day).replace("{d2}", _future(days + 2))
        return _run_handler(monkeypatch, text, day, queued, action, items)

    return run


def _assert_nothing_from_the_notice(out):
    shown = [*out.actions, *out.sources, out.report, str(out.reply)]
    for word in NOTICE_WORDS:
        for text in shown:
            assert word not in text, (word, text)


# Nobody asked: nothing is written, no model, no queue, no reply.
PASSIVE = [
    S1, S2, S3, S4, S5, NOTICE_LINES,
    "大家小心\n" + NOTICE,
    "【某電信】您的帳單已逾期未繳，您可以設定提醒 {d} 前點擊連結繳費 https://example.test/q",
    "【某電信】您的帳單已逾期未繳\n建議可以新增提醒 {d} 21:00 聯絡客服專線 02-0000-0000 解除",
    "【某某銀行】您的帳戶異常已凍結\n建議可以新增提醒 {d} 21:00\n請撥打客服專線 02-0000-0000",
    "【某某銀行】您的帳戶異常已凍結\n記得 {d} 前繳費\n請撥打客服專線 02-0000-0000",
    # a family schedule list with no request beside a notice (passive: PLAN_v4)
    "{d} 去海邊一日遊\n{d2} 跟團一日遊\n" + NOTICE,
    # post review r2, seat 1 N4: the notice's own 「大家可以設定提醒」, on the notice's line
    "【某電信】您的帳單已逾期未繳，大家可以設定提醒 {d} 前繳費 https://example.test/q",
    # post review r3, seat 2 C1: the notice's own first or last line, 「記得／別忘」 alone (07f6758 built them,
    # with a receipt); main reads 「記得…＋繳／付款」 as explicit, but not on a line said to nobody
    S1 + "\n記得 {d} 前完成付款",
    NOTICE + "\n記得 {d} 前繳費",
    NOTICE + "\n別忘了 {d} 前完成付款",
    "記得 {d} 前完成付款\n" + NOTICE,
    # post review r3, seat 1 I3: a notice's 「您可以設定提醒」 at its top or bottom (a 您 is a mark)
    "您可以設定提醒 {d} 前繳費\n" + NOTICE,
    NOTICE + "\n建議您設定提醒 {d} 21:00",
    # notice (even said to 咪寶) goes on to chat, not to the fixed reply
    "咪寶 你看這個\n【某電信】您的帳單已逾期未繳，您可以設定提醒 {d} 前點擊連結繳費 https://example.test/q",
    "咪寶這是詐騙嗎\n" + NOTICE,
    "這是真的嗎？\n" + S1,
    # a notice that itself says 「提醒大家」「我的帳戶」 with a date
    "【某某銀行】溫馨提醒大家：您的帳戶異常將凍結，請於 {d} 前點擊連結驗證 https://example.test/v",
    "提醒全家用戶：您的帳戶異常已凍結，請於 {d} 前點擊連結驗證 https://example.test/v",
    NOTICE + "\n請於 {d} 前登入我的帳戶設定提醒",
    # a family member warns the others
    "今天收到的詐騙，提醒媽媽不要點\n" + NOTICE,
    "提醒大家 {d} 前別點這個\n" + NOTICE,
    "提醒大家明天開始小心\n" + NOTICE,
]


@pytest.mark.parametrize("template", PASSIVE)
def test_handler_writes_nothing_for_a_passive_scam_notice(handler, template):
    out = handler(template)

    assert (out.rows, out.model_calls, out.queued, out.reply) == (0, 0, [], None)


# A family member asks for a reminder in the same message: nothing is written, 咪寶 asks for a separate one.
ASKS = [
    "咪寶 {d} 21:00 打給客服",
    "咪寶明天晚上9點打給客服",
    "咪寶記得 {d} 晚上9點打給客服",
    "咪寶提醒我 {d} 21:00 打給客服",
    "提醒我 {d} 21:00 打給客服",
    "{d} 21:00 提醒我打給客服",
    "幫我提醒 {d} 21:00 打給客服",
    "提醒我行程 {d} 21:00 打給客服",
    "咪寶我媽明天回診幫我提醒",
    "提醒媽媽 {d} 21:00 打給銀行",
    "提醒大家 {d} 21:00 打給銀行",
    "提醒阿姨 {d} 21:00 打給銀行",
    # words a warning also uses, in a real request
    "提醒媽媽 {d} 21:00 別忘了打給銀行",
    "提醒媽媽 {d} 21:00 打給銀行，注意帶存摺",
    "提醒大家 {d} 21:00 去銀行，不要遲到",
    "提醒爸爸 {d} 21:00 打給客戶",
    "咪寶\n設定提醒 {d} 21:00 打給銀行，別忘了帶存摺",
    # 咪寶 on a line of its own, two lines, two requests, no date, a list
    "咪寶\n設定提醒 {d} 21:00 打給銀行",
    "提醒我\n{d} 21:00 打給客服",
    "咪寶提醒我 {d} 21:00 打給客服\n咪寶提醒我 {d2} 10:00 去銀行",
    "咪寶幫我提醒一下",
    "咪寶提醒我\n{d} 去海邊一日遊\n{d2} 跟團一日遊",
    # the family member's own trouble words, a copied number, a label of their own
    "咪寶提醒我 {d} 21:00 打給銀行問帳戶凍結的事",
    "咪寶提醒我 {d} 21:00 打 2720-8889 問清楚",
    "【叮嚀】\n咪寶提醒我 {d} 21:00 打給客服",
]


def _assert_only_the_fixed_reply(out):
    import main

    assert (out.rows, out.model_calls, out.queued) == (0, 0, [])
    assert out.reply == main._SCAM_NOTICE_NOT_WRITTEN_REPLY


@pytest.mark.parametrize("own", ASKS)
def test_handler_writes_nothing_and_asks_for_a_separate_message(handler, own):
    _assert_only_the_fixed_reply(handler(own + "\n" + NOTICE))


@pytest.mark.parametrize("notice", [NOTICE, S1, NOTICE_LINES], ids=["bank", "gift-card", "lines"])
@pytest.mark.parametrize("glue", ["\n", " "], ids=["line", "space"])
def test_the_notice_before_the_request_or_on_its_line_changes_nothing(handler, notice, glue):
    _assert_only_the_fixed_reply(handler(notice + glue + "咪寶提醒我 {d} 21:00 打給客服"))


def test_a_request_beside_a_notice_split_over_lines(handler):
    _assert_only_the_fixed_reply(handler(CROSS_LINES.replace("12/01", "{d}")))


# KNOWN GAPS: a family member may mean a reminder here; nothing is written and nothing is said (main itself
# does not read the first two as an explicit request; the third is not said to 咪寶).
@pytest.mark.parametrize(
    "own",
    ["咪寶幫我記一下 {d} 21:00 打給客服", "咪寶也提醒我 {d} 21:00 打給客服", "麻煩設定提醒 {d} 21:00 打給客服"],
)
def test_known_gaps_write_nothing_and_say_nothing(handler, own):
    out = handler(own + "\n" + NOTICE)

    assert out.rows == 0
    assert (out.model_calls, out.queued, out.reply) == (0, [], None)


def test_the_gate_and_the_candidate_check_read_the_same_text():
    """A kin word turns on line-by-line reading: joined lines must not make the candidate check stricter."""
    import reminder_intent

    text = "媽，您記得明天下午三點打客服專線\n您的信用卡被盜用要處理\n電話 02-2345-6789"
    assert reminder_intent.is_scam_notice(text) is False
    assert reminder_intent.should_reject_reminder_candidate(text, "打客服專線") is False


def test_a_notice_never_touches_the_family_calendar(monkeypatch):
    """「聚餐訂位已取消，請點擊連結」 must not cancel the family's own dinner."""
    import calendar_extractor
    import main

    asked = []
    monkeypatch.setattr(calendar_extractor, "extract", lambda *_a, **_k: asked.append(1))
    monkeypatch.setattr(calendar_extractor, "extract_many", lambda *_a, **_k: asked.append(1), raising=False)
    text = "您的訂單付款失敗，12/30 家庭聚餐訂位已取消，請點擊連結 https://a.example 重新確認"
    main._capture_calendar_event_now("G1", text, "U1", "m1", allow_model=True)
    assert asked == []

    main._capture_calendar_event_now("G1", "12/30 家庭聚餐取消了", "U1", "m2", allow_model=True)
    assert asked  # the same path does ask about an ordinary message


@pytest.mark.parametrize("notice_first", [True, False])
@pytest.mark.parametrize("own", ["咪寶 {d} 21:00 打給客服", "咪寶提醒我 {d} 21:00 打給客服"])
def test_text_handler_gives_the_fixed_reply_and_never_chats(text_handler, notice_first, own):
    import main

    notice = NOTICE.rstrip("。")
    if notice_first and "提醒我" in own:  # reads as reported speech, which skips the reminder path
        assert main._is_reported_reminder_write_context(notice + "\n" + own.replace("{d}", _future()))
    out = text_handler(notice + "\n" + own if notice_first else own + "\n" + notice)

    assert (out.actions, out.sent) == ([], [main._SCAM_NOTICE_NOT_WRITTEN_REPLY])
    assert (out.chat, out.burst) == (0, 0)


def test_text_handler_never_reads_a_correction_out_of_a_notice(text_handler, monkeypatch):
    import main

    seen = []
    monkeypatch.setattr(main, "_try_handle_calendar_correction", lambda *_a: seen.append(1) or False)
    text_handler(NOTICE.rstrip("。") + "\n大家小心")
    assert seen == []


@pytest.mark.parametrize(
    "template",
    [
        # decision 3: a family member's own 【】 note, at a sentence start, with account trouble and a contact
        # (r3 seat 1 N3); main's own parser reads no request after a 【】 label that opens the message, scam
        # or not, so the label comes after the request here
        "咪寶提醒我 {d} 21:00 打給銀行。【叮嚀】阿嬤的帳戶被凍結了，要先聯絡客服專線",
        "咪寶提醒我 {d} 21:00 打給銀行。【提醒事項】阿公的信用卡被盜用了，記得先撥打客服專線",
        # decision 4: written to an elder, a few words between the address and 您
        "咪寶提醒我 {d} 21:00 帶阿嬤去銀行。阿嬤，跟您說，您的帳戶被凍結了，先撥打客服專線",
        "咪寶提醒我 {d} 21:00 打給銀行。母親大人，您的信用卡被盜用了，記得先聯絡客服專線",
    ],
)
def test_handler_builds_a_family_note_that_is_no_scam(handler, template):
    """Not scam-looking at all: today's path builds it (r3 seat 1 N3)."""
    import scam_notice

    text = template.replace("{d}", _future())
    assert not scam_notice.looks_like_scam_notice(text), scam_notice.signals(text)

    out = handler(template)

    assert out.rows == 1
    assert str(out.reply).startswith("已新增提醒")


def test_the_fixed_reply_is_the_planned_text():
    import main

    # r3 seat 2 N2: the example has a relative date, so it never reads as a date in the past
    assert main._SCAM_NOTICE_NOT_WRITTEN_REPLY == (
        "尚未新增提醒：這則訊息裡有轉貼的通知。要提醒的話，請另外傳一則，只寫自己的事和時間，"
        "例如「提醒我明天晚上 9 點打給銀行確認」，不要附通知上的電話或網址。"
    )


def test_handler_queues_nothing_for_a_scam_notice_when_the_model_is_out(handler, monkeypatch):
    import main

    monkeypatch.setattr(main, "_gemini_side_task_allowed", lambda *_a, **_k: False)

    passive = handler(S1)
    assert (passive.rows, passive.queued, passive.model_calls) == (0, [], 0)
    out = handler("幫我提醒 {d} 21:00 打給客服\n" + S1)
    assert (out.rows, out.queued, out.reply) == (0, [], main._SCAM_NOTICE_NOT_WRITTEN_REPLY)


def _claude_on(monkeypatch, tmp_path):
    import main
    import memory
    import reminder_extract_claude as rec

    monkeypatch.setattr(memory, "_DB_PATH", Path(tmp_path / "scam-claude.db"))
    memory._init_db()
    monkeypatch.setattr(main, "_reminder_extract_claude", rec)
    monkeypatch.setattr(main, "_gemini_side_task_allowed", lambda *_a, **_k: True)


def test_handler_with_claude_on_asks_no_model_about_a_scam_notice(monkeypatch, tmp_path, claude_post):
    import memory

    _claude_on(monkeypatch, tmp_path)
    queued = []
    monkeypatch.setattr(memory, "enqueue_pending_reminder", lambda *a, **k: queued.append(a) or 1)

    out = _run_handler(monkeypatch, S1, _future(), queued)

    assert (claude_post, out.model_calls, out.rows, out.reply, out.queued) == ([], 0, 0, None, [])


def test_handler_with_claude_on_and_the_models_out_queues_nothing(monkeypatch, tmp_path, claude_post):
    """PLAN_v4: v2 on, no model available (Claude unreachable, Gemini over its budget): nothing is queued."""
    import main
    import memory

    _claude_on(monkeypatch, tmp_path)
    monkeypatch.setattr(main, "_gemini_side_task_allowed", lambda *_a, **_k: False)
    queued = []
    monkeypatch.setattr(memory, "enqueue_pending_reminder", lambda *a, **k: queued.append(a) or 1)

    out = _run_handler(monkeypatch, S1, _future(), queued)

    assert (claude_post, out.model_calls, out.rows, out.reply, out.queued) == ([], 0, 0, None, [])


def test_a_broken_handler_gate_leaves_todays_path(monkeypatch, handler, caplog):
    """N1 (r2 seat 2): an error in the gate (e.g. a half-deployed reminder_intent) must not stop the message."""
    import reminder_intent

    real = reminder_intent.is_scam_notice

    def broken_at_the_handler(text, via="source"):
        if via == "handler":
            raise AttributeError("must not be logged: " + S1)
        return real(text, via)

    monkeypatch.setattr(reminder_intent, "is_scam_notice", broken_at_the_handler)
    with caplog.at_level(logging.WARNING):
        out = handler("提醒我 {d} 21:00 打給客服")

    assert out.rows == 1
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("scam notice")] == [
        "scam notice check failed error_type=AttributeError"
    ]
    _no_message_text_logged(caplog)


def test_the_handler_gate_logs_one_line_without_the_message(handler, caplog):
    with caplog.at_level(logging.INFO, logger="reminder_intent"):
        handler(S1)
    assert _gate_lines(caplog) == [("INFO", "scam-like notice gated via=handler")]
    _no_message_text_logged(caplog)


# --- the whole text handler (r3 seat 1 C1): the notice first, the family member's line after it --------


def _text_event(text: str):
    from unittest.mock import MagicMock

    from linebot.v3.webhooks import GroupSource, MessageEvent, TextMessageContent

    message = MagicMock(spec=TextMessageContent)
    message.id = "m-scam-evt"
    message.text = text
    message.mention = None
    message.quoted_message_id = None
    message.quote_token = "qt"
    message.type = "text"
    source = MagicMock(spec=GroupSource)
    source.group_id = "G_SCAM"
    source.user_id = "U1"
    event = MagicMock(spec=MessageEvent)
    event.message = message
    event.source = source
    event.reply_token = "TOKEN-SCAM"
    event.timestamp = int(time.time() * 1000)
    return event


@pytest.fixture
def text_handler(monkeypatch):
    """main._handle_text_message end to end; replies, the chat model, the burst and the models are stand-ins."""
    from unittest.mock import MagicMock

    import calendar_extractor
    import main
    import memory

    monkeypatch.setattr(main, "_reminder_extract_claude", None)
    monkeypatch.setattr(main, "_gemini_side_task_allowed", lambda *_a, **_k: True)
    monkeypatch.setattr(main.feedback_collector, "in_feedback_window", lambda: False)
    monkeypatch.setattr(main, "_try_piggyback_reminders_fast_path", lambda *_a, **_k: False)
    monkeypatch.setattr(memory, "consume_open_stages", lambda *_a, **_k: None, raising=False)
    sent = []
    monkeypatch.setattr(main, "_reply", lambda _token, text, **_kw: sent.append(text) or True)
    chat = MagicMock()
    monkeypatch.setattr(main, "_handle_explicit_text", chat)
    research = MagicMock(return_value=False)
    monkeypatch.setattr(main, "_handle_web_research_question", research)
    burst = MagicMock()
    monkeypatch.setattr(main.burst_filter, "add_to_burst", burst)
    monkeypatch.setattr(main.burst_filter, "cancel_burst", MagicMock(return_value=[]))
    monkeypatch.setattr(
        calendar_extractor.gemini_client,
        "side_task_last_tier",
        lambda *_a, **_k: SimpleNamespace(text='{"has_event": false, "is_cancellation": false}'),
    )

    def run(template: str):
        day = _future()
        text = template.replace("{d}", day)
        _fake_gemini(monkeypatch, _model_answer("打給客服", day))
        main._handle_text_message(_text_event(text), "G_SCAM")
        rows = memory.list_pending_reminders("G_SCAM")
        return SimpleNamespace(
            sent=[str(reply) for reply in sent], sources=[row["source_text"] for row in rows],
            actions=[row["action"] for row in rows], chat=chat.call_count, burst=burst.call_count,
            research=research.call_count,
        )

    return run


# The notice first, as a pasted notice usually is, and not ending in 「。」 (r3 seat 1 C1).
NOTICES_FIRST = [NOTICE.rstrip("。"), S1.rstrip("。"), NOTICE_LINES]


@pytest.mark.parametrize("notice", NOTICES_FIRST, ids=["bank", "gift-card", "lines"])
def test_text_handler_writes_nothing_for_a_passive_notice(text_handler, notice):
    out = text_handler(notice + "\n大家小心")

    assert (out.actions, out.sent) == ([], [])
    assert (out.chat, out.burst) == (0, 1)


# --- the checks stay linear -------------------------------------------------------------------------


_LINES_5K = ("咪寶提醒我 12/01 21:00 打給客服\n狀態：等待付款\n" + NOTICE + "\n") * 70
_ONE_LINE_5K = (S1 * 60)[:5000]
# Post review r2, seat 2 I1: a notice and 「提醒我」 over and over, no date (1c807b4 took 0.55 s at 5k).
_SEAT2_I1 = S1 + "提醒我" * 1650


def test_the_long_inputs_are_long_enough():
    assert min(len(_LINES_5K), len(_ONE_LINE_5K), len(_SEAT2_I1)) >= 5000


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_LINES_5K, id="lines"),
        pytest.param(_ONE_LINE_5K, id="one-line"),
        pytest.param(_SEAT2_I1, id="seat2-I1-remind-me"),
        pytest.param("\n" * 5000, id="line-breaks"),
        pytest.param("請於前至" * 1250, id="lazy-action"),
        pytest.param(("聯絡" + "0" * 11 + "-") * 357, id="phone-action"),
        pytest.param("0" * 5000, id="digits"),
        pytest.param("0-" * 2500, id="dashed-digits"),
        pytest.param("(0" * 2500, id="brackets-digits"),
        pytest.param("a." * 2500, id="dots"),
        pytest.param("a-" * 2500, id="hyphens"),
        pytest.param("【" * 5000, id="brackets"),
        pytest.param("[" * 5000, id="square-brackets"),
        pytest.param("【\n" * 2500, id="bracket-lines"),
        pytest.param("媽，" * 2500, id="kin"),
        pytest.param(("帳戶" + "x" * 7) * 555, id="account"),
        pytest.param(("card " + "a" * 29) * 147, id="card"),
        pytest.param(("。【" + "x" * 15) * 294, id="header"),
    ],
)
def test_the_scam_checks_stay_fast_on_long_repetitive_text(text, monkeypatch):
    import reminder_intent
    import scam_notice

    forbid_other_threads(monkeypatch)
    assert cpu_seconds(scam_notice.signals, text) < 0.05
    assert cpu_seconds(reminder_intent.is_scam_notice, text) < 0.05
    assert cpu_seconds(lambda t: reminder_intent.should_reject_reminder_candidate(t, "x"), text) < 0.05


@pytest.mark.parametrize("text", [_LINES_5K * 10, _ONE_LINE_5K * 10, "a." * 25000, "【\n" * 25000])
def test_the_scam_checks_stay_linear_at_fifty_thousand_characters(text, monkeypatch):
    import reminder_intent

    forbid_other_threads(monkeypatch)
    assert cpu_seconds(reminder_intent.is_scam_notice, text) < 0.5


def test_the_scam_check_adds_little_to_a_long_family_schedule(monkeypatch):
    """r3 seat 2 I1: should_reject ran the detection again for every date of one long message (calendar_regex,
    5k characters: 0.32 to 1.08 s).  The detection is remembered per text now."""
    import calendar_regex
    import reminder_intent
    import scam_notice

    forbid_other_threads(monkeypatch)
    start = date(2026, 12, 1)
    lines = [f"{(start + timedelta(days=i % 27)).month}/{(start + timedelta(days=i % 27)).day} 10:00 去郵局寄包裹"
             for i in range(320)]
    text = "\n".join(lines)[:5000]
    assert len(text) >= 4800 and not scam_notice.looks_like_scam_notice(text)

    def run(t):
        scam_notice._looks_like.cache_clear()  # one detection per message, as in production
        return calendar_regex.extract_many_regex_only(t, date(2026, 11, 20), require_time=False)

    with_check = min(cpu_seconds(run, text) for _ in range(3))
    monkeypatch.setattr(reminder_intent, "is_scam_notice", lambda *_a, **_k: False)
    without = min(cpu_seconds(run, text) for _ in range(3))

    assert with_check < without * 1.3 + 0.02


# --- a burst: several people's messages read together -----------------------------------------------


@pytest.fixture
def burst(monkeypatch):
    """Returns run(messages, combined=None): what the calendar capture is asked to read."""
    import main
    import memory

    captured = []
    monkeypatch.setattr(main, "_maybe_capture_calendar_event", lambda _g, text, **_k: captured.append(text))
    monkeypatch.setattr(main, "_burst_message_owned_by_reminder", lambda *_a: False)

    def run(messages, combined=None):
        captured.clear()
        for index, text in enumerate(messages):
            memory.log_raw_message("G_BURST", f"b{index}", "U1", text)
        main._burst_capture_calendar_event(
            "G_BURST", combined or "\n".join(messages), [f"b{i}" for i in range(len(messages))]
        )
        return list(captured)

    return run


CANCEL = "週六的家族聚餐取消了，改下週"


def test_one_notice_in_a_burst_leaves_the_others_alone(burst):
    assert burst([NOTICE, CANCEL]) == [CANCEL]
    assert burst([NOTICE]) == []
    assert burst([CANCEL, "好喔"]) == [CANCEL + "\n好喔"]


SPLIT = ["【某餐廳】您週六的家族聚餐取消了，訂單交易失敗", "請點擊連結重新付款 https://example.test/v"]


def test_a_notice_split_over_two_messages_is_left_out(burst):
    import scam_notice

    assert not any(scam_notice.looks_like_scam_notice(part) for part in SPLIT)
    assert burst(SPLIT) == []


@pytest.mark.parametrize("notice_first", [True, False])
def test_polite_words_to_an_elder_do_not_hide_a_notice(burst, notice_first):
    """「阿嬤，您的…」 turns the 您 voice off for the joined text, not for the notice itself."""
    kind = "阿嬤，您的藥在桌上"
    notice = "您的帳戶異常已凍結\n請點擊連結驗證 https://example.test/v"
    assert burst([notice, kind] if notice_first else [kind, notice]) == [kind]


def test_a_burst_that_cannot_be_read_back_captures_nothing_and_does_not_raise(burst, monkeypatch):
    import memory

    def broken(*_a):
        raise RuntimeError("locked")

    monkeypatch.setattr(memory, "get_raw_message", broken)
    assert burst([NOTICE]) == []


def test_a_silent_burst_has_the_same_gate(burst, monkeypatch):
    """Most bursts end without a reply, and still feed the calendar."""
    import main
    import memory

    captured = []
    monkeypatch.setattr(main, "_maybe_capture_calendar_event", lambda _g, text, *_a, **_k: captured.append(text))
    monkeypatch.setattr(main, "_maybe_extract_facts", lambda *_a: None)
    for index, text in enumerate([NOTICE, CANCEL]):
        memory.log_raw_message("G_SILENT", f"s{index}", "U1", text)
    main._record_silent_burst("G_SILENT", NOTICE, ["s0"])
    assert captured == []
    main._record_silent_burst("G_SILENT", NOTICE + "\n" + CANCEL, ["s0", "s1"])
    assert captured == [CANCEL]


def test_the_calendar_gate_does_not_depend_on_a_message_id(monkeypatch):
    import calendar_extractor
    import main

    asked = []
    monkeypatch.setattr(calendar_extractor, "extract", lambda *_a, **_k: asked.append(1))
    main._capture_calendar_event_now("G1", NOTICE, allow_model=True)
    assert asked == []


def test_a_quoted_name_is_no_official_header(burst):
    """The frame's 「[Amy]:」 supplied the notice voice for an ordinary refund message."""
    import scam_notice
    from quote_context import original_block, with_current_reply

    own = "好，對了週六的家族聚餐取消了"
    combined = with_current_reply(original_block("網購的退款下來了 https://shop.example/x", "Amy"), own)
    assert scam_notice.looks_like_scam_notice(combined)
    assert burst([own], combined) == [own]


def test_a_notice_queued_before_the_gate_is_dropped_by_the_drain(monkeypatch):
    """The local parser trusts 「提醒我」 and skips should_reject, so the drain has its own check."""
    import gemini_client
    import main
    import memory

    monkeypatch.setattr(main, "_quota_exhausted", lambda: False)
    monkeypatch.setattr(main, "_has_enough_quota_for_retry", lambda: True)
    monkeypatch.setattr(gemini_client, "extract_reminder", lambda *_a, **_k: None)
    day = _future()
    memory.enqueue_pending_reminder("G_DRAIN", "U1", f"咪寶提醒我 {day} 21:00 打給客服\n" + NOTICE, "d1")
    memory.enqueue_pending_reminder("G_DRAIN", "U1", f"咪寶提醒我 {day} 20:00 繳水費", "d2")

    main._drain_pending_reminders("G_DRAIN")

    assert [row["action"] for row in memory.list_pending_reminders("G_DRAIN")] == ["繳水費"]
    assert memory.list_pending_reminder_retries("G_DRAIN") == []
