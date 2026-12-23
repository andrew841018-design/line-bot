"""咪寶拿掉美股：/help 的投資段（ops/state/line_bot_us_removal_20261220/PLAN_v2.md §6，FINDINGS A13）。

_HELP_TEXT 不動；開關關著時 _help_text() 換掉講美股的句子。每個替換的舊字都要在 _HELP_TEXT 裡恰好出現一次，
不然改了 _HELP_TEXT 之後替換會默默失效、美股又跑回 /help。
"""

from __future__ import annotations

import pytest

import main
import market_us_switch

US_WORDS = ("美股", "NVDA", "AAPL", "VOO", "QQQ", "SOXX", "SPY", "13F", "標普", "gamma")


@pytest.fixture
def us_off(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)


def _investment(text: str) -> str:
    return text[text.index("【投資】"):text.index("【其他】")]


def test_every_replacement_anchor_is_in_the_help_text_once():
    for old, _new in main._HELP_US_REMOVED:
        assert main._HELP_TEXT.count(old) == 1, old


def test_help_has_no_us_words_when_removed(us_off):
    section = _investment(main._help_text())
    fcn = [line for line in section.splitlines() if line.startswith("  /FCN 股票")]
    assert len(fcn) == 1  # /FCN 照留（例句有美股代號，FCN 本來就評估銀行的美股商品）
    rest = section.replace(fcn[0], "")
    assert [word for word in US_WORDS if word in rest] == []
    assert "  /盤勢                   台股盤勢：點選單「🧭 市場盤勢」或打 /盤勢" in section
    assert "  /盤勢 0050              台股細節；也可打 期權、新聞、季節性、選舉、通膨\n" in section
    assert "  /盤勢 台指 圖           台指期權圖\n" in section
    assert "（推薦後 5、20 個交易日，和 0050 比）" in section
    assert "最後一張是推薦成績）" in section


def test_other_sections_are_unchanged_when_removed(us_off):
    removed = main._help_text()
    full = main._HELP_TEXT
    assert removed[:removed.index("【投資】")] == full[:full.index("【投資】")]
    assert removed[removed.index("【其他】"):] == full[full.index("【其他】"):]


def test_help_is_unchanged_when_the_switch_is_on(monkeypatch):
    monkeypatch.setattr(main, "_health_pages_on", lambda: False)
    monkeypatch.setattr(main, "_exercise_nudge_on", lambda: False)
    assert main._help_text() == main._HELP_TEXT


def test_a_broken_switch_keeps_the_full_help(monkeypatch):
    monkeypatch.setattr(market_us_switch, "us_enabled", lambda: 1 / 0)
    assert main._us_removed() is False


def test_the_help_command_returns_the_removed_text(us_off, monkeypatch):
    """/help 實際走的那條路（_handle_command）回的是換過的文字。"""
    monkeypatch.setattr(main, "_health_pages_on", lambda: False)
    monkeypatch.setattr(main, "_exercise_nudge_on", lambda: False)
    reply = main._handle_command("C" + "0" * 32, "/help")
    assert reply == main._help_text() and reply != main._HELP_TEXT
