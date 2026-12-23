"""咪寶拿掉美股：/盤勢 與 publish 的部分（ops/state/line_bot_us_removal_20261220/PLAN.md §2、PLAN_v2.md §2、§3、
PLAN_v3.md §4、§5）。

開關關閉時：摘要 4 張（沒有美股那張）；美股細節、美股期權圖、13F 不讀快照就回固定句；期權細節只剩台指一張；季節性只留
加權指數；新聞第 3 張的宏觀數字只剩美債與台幣；事件只列 FOMC；每日維護只看還在的列。所有回覆用三種快照（美股的列全新鮮、
全過期、整批不存在）各掃一次禁字。rehash.sh 會跑這支：不讀正式路徑、不連網，只用合成資料。
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta

import pytest

import market_calc
import market_publish
import market_us_switch
from test_market_dashboard import (  # noqa: F401 - md、paths 是 fixture
    NOW,
    TPE,
    actions,
    bubbles,
    make_snapshot,
    md,
    paths,
    texts,
    write_charts,
    write_snapshot,
)
from test_market_publish import at_tpe, macro_payload, world  # noqa: F401 - world 是 fixture


@pytest.fixture
def us_off(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)


# ── 合成快照：新聞、川普用不含禁字的哨兵句（新聞原文本來就照錄，這裡要量的是程式自己寫的字） ─────────────────────────

SENTINEL_TITLE = "哨兵標題甲乙丙"
SENTINEL_SOURCE = "哨兵報"
SENTINEL_POST = "Sentinel post about tariffs and Iran."
KEPT_MACRO = ("macro.UST3M", "macro.UST10Y", "macro.USDTWD", "macro.TACO")


def _is_us_row(row_id: str) -> bool:
    if row_id.startswith("us.infl."):
        return False
    if row_id.startswith("us.") or row_id in ("oneliner.us", "contra.us"):
        return True
    return row_id.startswith("macro.") and row_id not in KEPT_MACRO


def _snapshot(variant: str, now: float = NOW) -> dict:
    snap = make_snapshot(now)
    rows = snap["rows"]
    recent = now - 3600
    for kind in ("us", "tw", "iran", "semi"):
        rows[f"news.{kind}"]["values"]["items"] = [
            {"title": f"{SENTINEL_TITLE}{kind}", "source": SENTINEL_SOURCE, "published_utc": recent}]
    rows["trump.posts"]["values"]["items"] = [
        {"excerpt": SENTINEL_POST, "published_utc": recent, "quoted_author": None, "topics": ["關稅"]}]
    for row_id in [row_id for row_id in rows if _is_us_row(row_id)]:
        if variant == "stale":
            rows[row_id]["stale_after"] = now - 1
        elif variant == "absent":
            del rows[row_id]
    return snap


VARIANTS = ("fresh", "stale", "absent")

# PLAN_v2 §2 A7 的禁字（加上 v1 的八個）
BANNED = (
    "美股", "VIX", "標普", "那斯達克", "QQQ", "SOXX", "黃金", "比特幣", "S&P", "SPY", "VOO", "那指", "半導體", "費城", "美元",
    "DXY", "UUP", "油價", "WTI", "布蘭特", "白銀", "道瓊", "羅素", "恐慌指數", "MOVE", "Nasdaq", "CBOE", "CFTC", "FINRA", "財報",
    "資金輪動", "KO", "XLP",
)
_NEWS_ALT_RE = re.compile(r"盤勢：新聞與宏觀(｜美股 \d+ 則、半導體 \d+ 則、台股 \d+ 則、伊朗 \d+ 則、川普 \d+ 則)?")


def _allowed(module) -> set[str]:
    """完全相等才放過：新聞的區段標題與「相同不重複列」（新聞照留）、已經拿掉的固定句、川普壓力指數的組成說明（指數照留，
    它是第三方指數的成分，不是美股資料）。"""
    return {"美股新聞", "半導體新聞", module.TEXT_NEWS_SAME_AS_US, module.TEXT_US_REMOVED,
            market_calc.TEXT_TACO_COMPOSITION}


def _strings(reply) -> list[str]:
    found = [value for value in (reply.text, reply.alt_text, reply.fallback_text, reply.image_alt) if value]

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("text", "label", "altText", "data", "displayText") and isinstance(value, str):
                    found.append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(reply.flex)
    return found


KEPT_COMMANDS = ("", "0050", "期權", "新聞", "季節性", "選舉", "通膨", "台指 圖", "13F 0050", "不認得的字")
REMOVED_COMMANDS = ("VOO", "QQQ", "SOXX", "voo", "13F QQQ", "13F VOO", "13F SOXX", "QQQ 圖", "SPY 圖", "SOXX 圖", "qqq圖？")


def _write(paths, snap) -> None:
    write_snapshot(paths, snap)
    write_charts(paths, snap)


# ── 禁字 ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("body", KEPT_COMMANDS + REMOVED_COMMANDS)
def test_no_reply_mentions_us_stocks(us_off, md, paths, variant, body):
    _write(paths, _snapshot(variant))
    reply = md.handle(body, now=NOW, paths=paths)
    allowed = _allowed(md)
    bad = [text for text in _strings(reply)
           if text not in allowed and not _NEWS_ALT_RE.fullmatch(text) and any(word in text for word in BANNED)]
    assert bad == []
    assert reply.text or reply.flex or reply.images  # 每個指令都有回覆


@pytest.mark.parametrize("body", REMOVED_COMMANDS)
def test_us_commands_answer_the_fixed_sentence_without_a_snapshot(us_off, md, paths, body):
    reply = md.handle(body, now=NOW, paths=paths)
    assert reply.text == md.TEXT_US_REMOVED and reply.flex is None and not reply.images


def test_taiwan_commands_still_need_the_snapshot(us_off, md, paths):
    assert md.handle("台指 圖", now=NOW, paths=paths).text == md.TEXT_NOT_READY
    assert md.handle("13F 0050", now=NOW, paths=paths).text == md.TEXT_NO_13F_0050


def test_us_commands_are_unchanged_when_the_switch_is_on(md, paths, monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    _write(paths, _snapshot("fresh"))
    assert md.handle("VOO", now=NOW, paths=paths).flex is not None
    assert md.handle("QQQ 圖", now=NOW, paths=paths).images


# ── 摘要輪播 ─────────────────────────────────────────────────────────────────────────


def test_the_summary_has_four_cards(us_off, md, paths):
    _write(paths, _snapshot("fresh"))
    reply = md.handle("", now=NOW, paths=paths)
    cards = bubbles(reply.flex)
    heads = [texts(card["header"]) for card in cards]
    assert [head[0].split("｜")[0] for head in heads] == ["重點摘要（1/4）", "台股（2/4）", "期權與資金（3/4）", "宏觀與事件（4/4）"]
    assert heads[0][1] == "往左滑還有 3 張"
    assert all(len(head) == 1 for head in heads[1:]) or all("往左滑" not in text for head in heads[1:] for text in head)
    day = (datetime.fromtimestamp(NOW, TPE).date() - timedelta(days=1))
    assert reply.alt_text == f"盤勢：台股收在月線上、外資賣超 123 億、量偏少｜資料 {day.month}/{day.day}"


def test_the_digest_has_four_rows_and_a_taiwan_footer(us_off, md, paths):
    _write(paths, _snapshot("fresh"))
    digest = bubbles(md.handle("", now=NOW, paths=paths).flex)[0]
    rows = texts(digest["body"])
    assert [row.split("：")[0].split(" ")[0] for row in rows] == ["台股", "通膨", "事件", "川普壓力指數"]
    footer = texts(digest["footer"])
    dates = next(text for text in footer if text.startswith("資料日："))
    assert "台股" in dates and "VIX" not in dates and "期權" not in dates
    assert market_calc.TEXT_PROVISIONAL_CLOSE not in footer


def test_the_flow_card_has_only_taiwan_rows(us_off, md, paths):
    snap = _snapshot("fresh")
    tw_day = datetime.fromtimestamp(NOW, TPE).date() - timedelta(days=2)
    for row_id in ("tw.options", "tw.futures"):
        snap["rows"][row_id]["data_date"] = tw_day.isoformat()
    _write(paths, snap)
    flow = bubbles(md.handle("", now=NOW, paths=paths).flex)[2]
    assert texts(flow["header"])[0] == f"期權與資金（3/4）｜{tw_day.month}/{tw_day.day} 收盤"
    rows = texts(flow["body"])
    assert [row.split("：")[0] for row in rows][0] == "台指選擇權"
    assert rows[1].startswith("外資台指期（大台）")
    assert rows[2].startswith("融資：台股 ") and "、" not in rows[2]
    assert [action["text"] for action in actions(flow)] == ["/盤勢 期權", "/盤勢 台指 圖"]


def test_the_macro_card_drops_the_dollar_oil_gold_and_bitcoin_rows(us_off, md, paths):
    _write(paths, _snapshot("fresh"))
    card = bubbles(md.handle("", now=NOW, paths=paths).flex)[3]
    rows = texts(card["body"])
    assert rows[0].startswith("美債")  # _yield_line：美債 3 個月、10 年
    assert rows[1].startswith("下一個事件：聯準會利率決議（FOMC）")
    assert len(rows) == 4  # 利率、事件、選舉、川普


def test_usage_lists_the_four_cards(us_off, md, paths):
    _write(paths, _snapshot("fresh"))
    text = md.handle("不認得的字", now=NOW, paths=paths).text
    assert text == md.TEXT_USAGE_US_REMOVED
    assert text.splitlines()[1] == "/盤勢 → 4 張摘要卡（重點摘要、台股、期權與資金、宏觀與事件）"


def test_usage_is_unchanged_when_the_switch_is_on(md, monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    assert md._usage_text() == md.TEXT_USAGE
    assert md._swipe_text(md.SUMMARY_CARD_COUNT) == md.TEXT_SWIPE
    assert md._summary_cards() is md.SUMMARY_CARDS


# ── 細節卡 ───────────────────────────────────────────────────────────────────────────


def test_options_detail_is_one_taiwan_card(us_off, md, paths):
    snap = _snapshot("fresh")
    tw_day = datetime.fromtimestamp(NOW, TPE).date() - timedelta(days=2)
    for row_id in ("tw.options", "tw.futures"):
        snap["rows"][row_id]["data_date"] = tw_day.isoformat()
    _write(paths, snap)
    reply = md.handle("期權", now=NOW, paths=paths)
    assert reply.flex["type"] == "bubble"
    assert texts(reply.flex["header"]) == ["台指期權與資金"]
    footer = texts(reply.flex["footer"])
    assert footer[:3] == [market_calc.TEXT_WALL_RANGE, market_calc.TEXT_WALL_DEF, market_calc.TEXT_MAX_PAIN]
    assert reply.alt_text == f"盤勢：期權與資金細節｜資料 {tw_day.month}/{tw_day.day}"


def test_season_lists_only_the_taiex(us_off, md, paths):
    _write(paths, _snapshot("fresh"))
    reply = md.handle("季節性", now=NOW, paths=paths)
    body = texts(reply.flex["body"])
    month = datetime.fromtimestamp(NOW, TPE).month
    assert body[0] == f"加權指數 {month} 月，{market_calc.TEXT_SEASON_TW_BASIS}"
    assert not any("SOX" in text or "S&P" in text for text in body)
    assert texts(reply.flex["footer"])[:2] == [md.TEXT_SEASON_NOTE_TW, md.TEXT_SEASON_SOURCE_TW]
    assert market_calc.TEXT_SEASON_NOTE.startswith(md.TEXT_SEASON_NOTE_TW + "；")


def test_news_macro_card_lists_rates_and_twd(us_off, md, paths):
    _write(paths, _snapshot("fresh"))
    card = bubbles(md.handle("新聞", now=NOW, paths=paths).flex)[2]
    body = texts(card["body"])
    macro = body[1:body.index("接下來的事件")]
    assert [line.split("（")[0] for line in macro] == ["美債 3 個月", "美債 10 年", "台幣匯率"]
    events = body[body.index("接下來的事件") + 1:]
    assert events and all(line.startswith("聯準會利率決議（FOMC）") for line in events)


def test_events_list_only_fomc(us_off, md, paths):
    snap = _snapshot("fresh")  # 經濟日曆的 CPI（3 天後）比 FOMC（11 天後）早：開著時「下一個事件」是 CPI
    _write(paths, snap)
    digest = bubbles(md.handle("", now=NOW, paths=paths).flex)[0]
    assert any(text.startswith("事件：聯準會利率決議") for text in texts(digest["body"]))


# ── 每日維護 ─────────────────────────────────────────────────────────────────────────


def _outcome(paths, data: dict) -> None:
    target = paths.outcome
    target.write_bytes(json.dumps(data).encode("utf-8"))
    os.chmod(target, 0o600)


def test_status_summary_reports_only_the_kept_rows(us_off, md, paths):
    snap = _snapshot("stale")
    snap["rows"]["tw.margin"]["stale_after"] = NOW - 1  # 台股的列照報
    snap["charts"]["QQQ"]["stale_after"] = NOW - 1
    snap["charts"]["TXO"]["stale_after"] = NOW - 1
    snap["progress"]["us_members"] = [10, 520]
    _write(paths, snap)
    _outcome(paths, {"us_enabled": False, "us_stopped_ran": ["us.vix", "bad name!"], "us_obs_last_success_at": 1.5e9})
    summary = md.status_summary(now=NOW, paths=paths)
    assert summary["rows_stale"] == ["tw.margin"]
    assert summary["charts_stale"] == ["TXO"]
    assert summary["us_members"] is None and summary["us_enabled"] is False
    assert "render_error" not in summary
    outcome = summary["outcome"]
    assert (outcome["us_enabled"], outcome["us_stopped_ran"], outcome["us_obs_last_success_at"]) == (False, ["us.vix"], 1.5e9)


def test_status_summary_is_unchanged_when_the_switch_is_on(md, paths, monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    _write(paths, _snapshot("stale"))
    _outcome(paths, {})
    summary = md.status_summary(now=NOW, paths=paths)
    assert "us.etf.VOO" in summary["rows_stale"] and summary["us_enabled"] is True
    assert (summary["outcome"]["us_enabled"], summary["outcome"]["us_stopped_ran"]) == (None, None)


@pytest.mark.parametrize("body", KEPT_COMMANDS)
def test_kept_commands_read_only_monitored_rows(us_off, md, paths, monkeypatch, body):
    _write(paths, _snapshot("fresh"))
    seen: set[str] = set()
    original = md._Ctx.row

    def recording(self, row_id):
        seen.add(row_id)
        return original(self, row_id)

    monkeypatch.setattr(md._Ctx, "row", recording)
    md.handle(body, now=NOW, paths=paths)
    assert {row_id for row_id in seen if not md._monitored_when_us_removed(row_id)} == set()


# ── publish ──────────────────────────────────────────────────────────────────────────


def test_the_fx_source_label_matches_the_pipeline():
    import market_pipeline_misc

    assert market_publish.SOURCE_FX_TAIFEX == market_pipeline_misc.SOURCE_FX


def test_the_snapshot_carries_the_switch(world, monkeypatch):
    world.publish()
    assert world.snapshot()["us_enabled"] is True
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    world.publish()
    assert world.snapshot()["us_enabled"] is False


@pytest.mark.parametrize("days_later", (3, 10))
def test_events_keep_fomc_after_the_calendar_and_earnings_stop(world, monkeypatch, days_later):
    """經濟日曆、財報日停在上線那天（T0）；3 天、10 天後列照樣是 ok，只有 FOMC。開著時經濟日曆 36 小時就讓整列過期。"""
    later = world.clock.now + days_later * 86400
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    world.publish(later)
    row = world.snapshot()["rows"]["events.next"]
    assert row["state"] == "ok" and row["stale_after"] > later
    assert [item["kind"] for item in row["values"]["items"]] == ["fomc"]
    assert row["source"] == "聯準會"
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    world.publish(later)
    assert world.snapshot()["rows"]["events.next"]["stale_after"] < later


def test_twd_on_a_us_holiday_keeps_the_taiwan_date(world, monkeypatch):
    """美股休市、台股開盤（2026-11-26 感恩節）：期交所的台幣是 11/26，美股的最新場次是 11/25。"""
    now = at_tpe(2026, 11, 26, 16, 31)
    world.store.put_obs("macro.USDTWD", macro_payload(32.1, 0.1, market_publish.SOURCE_FX_TAIFEX, "USD/NTD", "2026-11-26"),
                        data_date="2026-11-26")
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    world.publish(now)
    assert world.snapshot()["rows"]["macro.USDTWD"]["data_date"] == "2026-11-26"
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    world.publish(now)
    assert world.snapshot()["rows"]["macro.USDTWD"]["data_date"] != "2026-11-26"


def test_twd_staleness_follows_taiwan_trading_days(world, monkeypatch):
    """台股休市、美股開盤（2026-10-09 國慶補假）：台股的交易日少一天，所以台幣過期得比照美股算晚。"""
    now = at_tpe(2026, 10, 9, 16, 31)
    world.store.put_obs("macro.USDTWD", macro_payload(32.1, 0.1, market_publish.SOURCE_FX_TAIFEX, "USD/NTD", "2026-10-08"),
                        data_date="2026-10-08")
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    world.publish(now)
    removed = world.snapshot()["rows"]["macro.USDTWD"]
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    world.publish(now)
    kept = world.snapshot()["rows"]["macro.USDTWD"]
    assert removed["data_date"] == kept["data_date"] == "2026-10-08"
    assert removed["stale_after"] > kept["stale_after"]


def test_yahoo_twd_stays_on_the_us_calendar(world, monkeypatch):
    """上線前存的 Yahoo 台幣（來源不是期交所）照舊：關掉開關也不改判法。"""
    world.store.put_obs("macro.USDTWD", macro_payload(32.1, 0.1, "Yahoo", "TWD=X", "2026-10-16"), data_date="2026-10-16")
    world.publish()
    kept = world.snapshot()["rows"]["macro.USDTWD"]
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)
    world.publish()
    assert world.snapshot()["rows"]["macro.USDTWD"]["stale_after"] == kept["stale_after"]


def test_twd_date_is_a_real_date():
    assert date.fromisoformat("2026-11-26").weekday() == 3  # 感恩節是星期四（防打錯日期）


# ── smoke（部署用，在 repo 外） ───────────────────────────────────────────────────────────


def test_smoke_removed_list_matches_the_us_commands(md):
    """smoke 的 US_REMOVED＝SHIPPED 裡 market_dashboard 判成美股的那幾個（關閉時回固定句）。舊版 smoke 沒有這個表：略過
    （上線前用 MARKET_SMOKE_PATH 指到新版跑一次）。"""
    from test_market_dashboard import assigned_tuple, smoke_script

    smoke = smoke_script()
    if smoke is None or "US_REMOVED = (" not in smoke.read_text(encoding="utf-8"):
        pytest.skip("smoke 還是舊版或找不到")
    expected = tuple(text for text in md.SHIPPED_MARKET_TEXTS
                     if md._is_us_command(*md.parse_command(text[len(md.COMMAND):])))
    assert assigned_tuple(smoke, "US_REMOVED") == expected
    assert set(expected) <= set(assigned_tuple(smoke, "SHIPPED"))


# ── 每日維護：被主機規則擋下的任務（2026-12-22 事後審查 AP9） ─────────────────────────────────────────────────────

_HOST_TASKS = {
    "us.ust": {"kind": "host", "fail_streak": 1},  # 還在用的任務打到拿掉的主機：第一次就要看得到，不等連 3 次
    "us.infl.cpi": {"kind": "ok", "fail_streak": 0, "this_run": "host"},  # 這一輪被擋、狀態沒記下來也算
    "tw.hist": {"kind": "ok", "fail_streak": 0, "this_run": "ok"},
    "news.us": {"kind": "blocked_url", "fail_streak": 5},
    "election.kalshi.house": {"kind": "host", "fail_streak": 0, "this_run": "not_due"},
    "election.kalshi.senate": {"kind": "host", "fail_streak": 0},
    "election.polymarket.house": {"kind": "host", "fail_streak": 0},
    "election.polymarket.senate": {"kind": "host", "fail_streak": 0},
    "election.kalshi.governor": {"kind": "host", "fail_streak": 0},  # 不是那 4 個：精確名，不用前綴
    "bad name!": {"kind": "host", "fail_streak": 9},
}
_BLOCKED_ELECTIONS = ["election.kalshi.house", "election.kalshi.senate", "election.polymarket.house",
                      "election.polymarket.senate"]


@pytest.mark.parametrize("gate", [{"prediction_markets_blocked": True}, {}, {"prediction_markets_blocked": None},
                                  {"prediction_markets_blocked": "false"}])
def test_host_refused_lists_kind_host_without_the_blocked_elections(md, paths, gate):
    """us_host_refused：outcome.tasks 裡 kind（或這一輪）是 host 的任務名，不看 fail_streak；預測市場閘門是封鎖時
    （舊版 job 沒有這個鍵也當封鎖，和 _prediction_blocked 一樣只有明確的 False 算解除）那 4 個選舉任務不列。"""
    _outcome(paths, {"us_enabled": False, "tasks": _HOST_TASKS, **gate})
    outcome = md.status_summary(now=NOW, paths=paths)["outcome"]
    assert outcome["us_host_refused"] == ["election.kalshi.governor", "us.infl.cpi", "us.ust"]


def test_host_refused_lists_the_elections_when_the_gate_is_open(md, paths):
    _outcome(paths, {"us_enabled": False, "tasks": _HOST_TASKS, "prediction_markets_blocked": False})
    outcome = md.status_summary(now=NOW, paths=paths)["outcome"]
    assert outcome["us_host_refused"] == sorted(_BLOCKED_ELECTIONS + ["election.kalshi.governor", "us.infl.cpi", "us.ust"])


@pytest.mark.parametrize("tasks", [None, {}, [], "x", {"tw.hist": {"kind": "ok"}}, {"us.ust": "host"}])
def test_host_refused_is_an_empty_list_when_nothing_is_refused(md, paths, tasks):
    _outcome(paths, {"us_enabled": False, "tasks": tasks})
    assert md.status_summary(now=NOW, paths=paths)["outcome"]["us_host_refused"] == []


def test_the_blocked_election_names_match_the_real_tasks(md):
    """market_dashboard 不能 import market_sources_*（bot 端只讀快照）：名單抄一份，這裡和真的選舉任務比對。"""
    import market_sources_misc

    assert md._PREDICTION_MARKET_TASKS == {f"election.{m.key}" for m in market_sources_misc.PREDICTION_MARKETS}
    assert sorted(md._PREDICTION_MARKET_TASKS) == _BLOCKED_ELECTIONS
