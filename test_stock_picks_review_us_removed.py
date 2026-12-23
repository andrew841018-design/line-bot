"""咪寶拿掉美股：股票推薦回測週報的部分（ops/state/line_bot_us_removal_20261220/PLAN_v2.md §4，FINDINGS A9）。

開關關閉時週報的四段（資料收集、推薦成績、冷凍條件試算、背景規則）、推薦成績卡那一行與最後的算法都略過美股，只在
【資料收集】美股那一族的位置寫一行「已於 12/20 拿掉」；收集、成績帳與 DB 照舊。背景規則連算都不算美股。
"""

from __future__ import annotations

import pytest

import market_us_switch
import test_stock_picks_review_fixtures as fx
from jobs import stock_picks_review as runner
from jobs import stock_picks_review_cooldown as cooldown
from jobs import stock_picks_review_pool as pool
from jobs import stock_picks_review_rules as rules
from jobs import stock_picks_review_weekly as weekly
from test_stock_picks_review import SUNDAY_EVENING, paths, ready, settle40  # noqa: F401 - fixture

US_WORDS = ("美股", "SPY")


@pytest.fixture
def us_off(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)


def _report(paths) -> str:
    runner.run(paths, now=fx.NOW)  # 先收一天
    runner.run(paths, now=SUNDAY_EVENING)
    return (paths.outbox / "2026-11-01-stock-picks-weekly.md").read_text(encoding="utf-8")


def _perf_file(paths) -> None:
    fx.write_json(paths.perf_result, {
        "schema": 1, "computed_at": int(fx.ts(2026, 10, 31, 9)), "ledger_rows": 12, "ledger_full": False, "pending": 3,
        "skipped": 0, "markets": {
            "tw": {"first_t": "2026-10-08", "from": "2026-10-08", "to": "2026-10-20", "ai_from": None,
                   "h": {"5": {"n": 12}, "20": {"n": 0}}},
            "us": {"first_t": None, "from": None, "to": None, "ai_from": None, "h": {"5": {"n": 3}, "20": {"n": 0}}}}})


def test_the_report_mentions_us_only_in_the_removed_line(us_off, ready, settle40):
    _perf_file(ready)
    text = _report(ready)
    us_lines = [line for line in text.splitlines() if any(word in line for word in US_WORDS)]
    assert us_lines == [weekly.US_REMOVED_LINE]
    lines = text.splitlines()
    # 在【資料收集】、原本美股那一族的位置（台股 AI 與對照組中間）
    ai = next(i for i, line in enumerate(lines) if line.startswith("・台股 AI 相關股：記到"))
    assert lines[ai + 1] == weekly.US_REMOVED_LINE and lines[ai + 2].startswith("・台股舊五條件（對照組）：記到")
    assert "・價格庫：台股 60 檔都有收盤，共 " in text
    assert "【推薦成績卡】上線中（最後更新 10/31）：台股 5 日 12 次、20 日 0 次" in text
    assert "・台股 AI 相關股：7 個試驗版本" in text  # 背景規則照算台股
    assert text.rstrip().endswith(weekly.METHOD_TW)


def test_the_report_still_lists_us_when_the_switch_is_on(ready, settle40):
    """對照：開著時四段都有美股（上面那支量得到東西）。"""
    _perf_file(ready)
    text = _report(ready)
    assert "・美股：記到 10/27，共 1 個交易日" in text
    assert "美股 51 檔有收盤" in text and "；美股 5 日 3 次" in text
    assert "・美股：還沒有成績" in text  # 【推薦成績】
    assert "・美股：4 個試驗版本" in text  # 【背景規則】
    assert weekly.US_REMOVED_LINE not in text and text.rstrip().endswith(weekly.METHOD)


def test_rules_do_not_evaluate_us_when_removed(us_off, ready, monkeypatch):
    runner.run(ready, now=fx.NOW)
    evaluated: list[str] = []
    original = rules.evaluate_family

    def recording(conn, family, *args, **kwargs):
        evaluated.append(family)
        return original(conn, family, *args, **kwargs)

    monkeypatch.setattr(rules, "evaluate_family", recording)
    ctx = runner.Context(paths=ready, now=SUNDAY_EVENING)
    try:
        weekly.build_report(ctx, weekly.report_sunday(SUNDAY_EVENING))
    finally:
        ctx.close()
    assert evaluated == [pool.FAMILY_AI]


def test_cooldown_skips_us_when_removed(us_off):
    lines = cooldown.format_lines({}, "ok")
    assert lines[0] == cooldown.HEAD
    assert not any("美股" in line for line in lines) and any(line.startswith("・台股 AI 相關股") for line in lines)


def test_cooldown_lists_us_when_the_switch_is_on():
    assert any(line.startswith("・美股") for line in cooldown.format_lines({}, "ok"))


def test_reported_families_follow_the_switch(monkeypatch):
    assert pool.reported_families() == pool.FAMILIES
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    assert [family.key for family in pool.reported_families()] == [pool.FAMILY_AI, pool.FAMILY_V1]
    assert pool.FAMILIES[1].key == pool.FAMILY_US  # 表本身不動（收集、成績帳照舊）


def test_method_tw_is_method_without_the_us_benchmark():
    assert weekly.METHOD.replace("、美股另列 SPY", "") == weekly.METHOD_TW
