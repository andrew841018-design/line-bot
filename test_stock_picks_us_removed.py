"""咪寶拿掉美股：/股票 的部分（ops/state/line_bot_us_removal_20261220/PLAN.md §1、PLAN_v2.md §1）。

開關關閉時：美股代號、「美股」「美股推薦」「美股 代號」回固定句；保留字回看推薦的提示；認不出時不提美股；
台股推薦卡組後面只接成績卡（成績卡只列台股）；背景不跑美股那一輪（不打 Yahoo），成績照算；狀態是 removed。
只用合成資料。
"""

from __future__ import annotations

import threading

import pytest

import market_us_switch
import stock_card_check
import stock_picks as sp
import stock_picks_perf as perf
import stock_picks_us as us
from test_stock_picks_perf import _aggregate, _row, card_texts
from test_stock_picks_us import (  # noqa: F401 - fake_perf、fixed_clock 是 autouse fixture；small_pool、yahoo 測試用
    NOW,
    _all_texts,
    fake_perf,
    fixed_clock,
    full_round,
    make_db,
    small_pool,
    tw_reply,
    yahoo,
)


@pytest.fixture
def us_off(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)


# ── 回覆：固定句 ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("body", ["美股", "美股推薦", "美股 推薦", "美股 NVDA", "美股AAPL", "美股 BRK B"])
def test_us_words_get_the_removed_sentence(us_off, body):
    assert sp.handle(body).text == sp.TEXT_US_REMOVED


@pytest.mark.parametrize("body", ["NVDA", "nvda？", "BRK.B", "S&P"])
def test_a_us_symbol_gets_the_removed_sentence_before_the_tw_snapshot_exists(us_off, body):
    assert sp.handle(body).text == sp.TEXT_US_REMOVED


@pytest.mark.parametrize("symbol", sorted(us.RESERVED))
def test_reserved_words_point_to_the_picks(us_off, symbol):
    assert sp._us_detail(symbol, None).text == sp.TEXT_RESERVED_US_REMOVED


def test_the_reserved_word_copy_matches_the_us_module():
    assert sp._US_RESERVED_WORDS == us.RESERVED


def test_us_module_entry_points_answer_with_the_removed_sentence(us_off):
    assert us.handle_symbol("NVDA").text == sp.TEXT_US_REMOVED
    assert us.us_reply().text == sp.TEXT_US_REMOVED
    assert sp._us_detail("NVDA", None).text == sp.TEXT_US_REMOVED


def test_not_found_does_not_mention_us_stocks(us_off):
    assert sp._text_not_found() == sp.TEXT_NOT_FOUND_TW
    assert "美股" not in sp.TEXT_NOT_FOUND_TW
    assert sp._us_detail(None, None).text == sp.TEXT_NOT_FOUND_TW


def test_not_found_is_unchanged_when_the_switch_is_on(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    assert sp._text_not_found() == sp.TEXT_NOT_FOUND


def test_removed_sentences_do_not_offer_us_examples():
    for text in (sp.TEXT_US_REMOVED, sp.TEXT_RESERVED_US_REMOVED, sp.TEXT_NOT_FOUND_TW, sp.TEXT_PERF_FAILED):
        assert "NVDA" not in text and "美股推薦" not in text


# ── 推薦卡組與成績卡 ───────────────────────────────────────────────────────────────────


def test_picks_get_only_the_perf_card(small_pool, yahoo, fake_perf, monkeypatch):
    make_db()
    fake_perf.result = {"x": 1}
    full_round()  # 開關開著時先算出美股快照（上線前留下的）
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    original = tw_reply()
    extended = sp._with_us(original)
    assert len(extended.flex["contents"]) == 2  # 台股 1 張＋成績卡
    assert extended.alt_text == original.alt_text  # 不加「｜美股：…」
    assert "股票推薦：推薦成績" in _all_texts(extended.flex["contents"][-1])
    assert not any("美股" in text for text in _all_texts(extended.flex["contents"][-1]))


def test_perf_command_still_works(us_off, fake_perf):
    fake_perf.result = {"x": 1}
    full_round()
    reply = sp._us_command("成績", None)
    assert reply.flex is not None and reply.fallback_text == sp.TEXT_PERF_FAILED


def test_perf_failure_does_not_mention_us(us_off, monkeypatch):
    monkeypatch.setattr(us, "_perf_card", lambda: None)
    assert us.perf_reply().text == sp.TEXT_PERF_FAILED


@pytest.mark.parametrize("us_on, expected", [(True, us.TEXT_PHASE3_OFF), (False, sp.TEXT_PERF_FAILED)])
def test_perf_with_the_us_env_flag_off(monkeypatch, us_on, expected):
    """2026-12-22 事後審查 AP12：.env 的 LINE_BOT_STOCK_PICKS_US=0（舊 ROLLBACK §1 關美股第 3 段）而且開關關著時，
    「/股票 成績」不能回提到美股推薦的 TEXT_PHASE3_OFF；開關開著時照舊。"""
    monkeypatch.setattr(market_us_switch, "US_ENABLED", us_on)
    monkeypatch.setattr(us, "ENABLED", False)
    assert us.perf_reply().text == expected
    assert sp._us_command("成績", None).text == expected
    if not us_on:
        assert "美股" not in expected


# ── 背景與狀態 ─────────────────────────────────────────────────────────────────────────


def test_the_background_round_skips_us_and_still_updates_perf(small_pool, yahoo, fake_perf, us_off):
    make_db()
    us._tick(threading.Event(), NOW)
    assert yahoo.calls == []
    assert len(fake_perf.calls) == 1


def test_status_is_removed(us_off):
    assert us.status_summary()["status"] == "removed"


# ── 成績卡本身（真的 stock_picks_perf） ─────────────────────────────────────────────────

_DAYS = ["2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07"]


def _result() -> dict:
    rows = [_row(t, 5, 0.03, 0.01) for t in _DAYS]
    rows += [_row(t, 5, -0.02, 0.01, m="us", rule="us_v1", code="BRK.B", th="2026-10-08") for t in _DAYS]
    return _aggregate(rows, first_t={"tw": "2026-10-01", "us": "2026-10-01"})


def test_the_perf_card_lists_only_taiwan(us_off):
    result = _result()
    card, alt = perf.perf_bubble(result), perf.perf_alt_text(result)
    texts = card_texts(card)
    assert not any("美股" in text or "SPY" in text for text in texts)
    assert "美股" not in alt
    assert perf.TEXT_BASIS_TW in texts and perf.TEXT_BASIS not in texts
    assert any(text.startswith("台股推薦") for text in texts)
    assert stock_card_check.card_ok(card, alt)
    assert perf._checked_or_none(result) is result  # 結果檔格式不變：美股照樣在裡面


def test_the_perf_card_is_unchanged_when_the_switch_is_on(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    result = _result()
    texts = card_texts(perf.perf_bubble(result))
    assert any(text.startswith("美股推薦") for text in texts) and perf.TEXT_BASIS in texts
    assert "美股" in perf.perf_alt_text(result)
