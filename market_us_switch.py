"""咪寶拿掉美股的開關（2026-12-20 Andrew：「美股直接拿掉好了，連同VIX和期權」；ops/state/line_bot_us_removal_20261220/）。

葉模組：只用標準庫，不 import market_http、pipeline、網路或 DB（market_http 會 import 它）。
`US_ENABLED` 一律在呼叫時讀（`us_enabled()`），測試用 monkeypatch 改模組屬性；conftest 預設設成 True，舊測試照跑。
回滾：改成 True、commit、跑 rehash、重啟 bot（ROLLBACK.md）。
TODO(deferred 2027-02-20，review_metrics/deferred.md)：決定要不要刪掉美股死碼與只在 True 跑的測試。
"""

from __future__ import annotations

US_ENABLED = False

# 背景 job 關閉時不跑的任務：market_pipeline_us.TASK_TABLE 扣掉 KEPT_US_TASKS，加上 market_pipeline_inst.US_KEY。
# 精確名，不用前綴（測試裡的 us.fake_* 任務要照跑）。新增美股任務沒歸類時 test_market_us_removed 會失敗。
STOPPED_TASKS = frozenset(
    {
        "us.13f",
        "us.calendar",
        "us.cftc",
        "us.events.earnings",
        "us.events.econ",
        "us.finra",
        "us.fund",
        "us.hist",
        "us.hist.backfill",
        "us.holdings.ndx",
        "us.holdings.qqq",
        "us.holdings.soxx",
        "us.holdings.spy",
        "us.options",
        "us.rot",
        "us.splits",
        "us.vix",
        "us.flows",
    }
)

# 留下的美股任務：美債殖利率（財政部）與聯準會會議日（/盤勢 利率列與事件列還在用）。
KEPT_US_TASKS = frozenset({"us.ust", "us.events.fomc"})

# 只有美股在用的主機：關閉時 market_http.host_of 回 None（不預扣額度、不連線）。
# 不含 www.moneydj.com（台股 0050 持股也用它，美股 ETF 在 fetch_moneydj_holdings 另擋）與財政部、聯準會、BLS。
US_ONLY_HOSTS = frozenset(
    {
        "api.nasdaq.com",
        "cdn-api.cboe.com",
        "www.ssga.com",
        "www.ishares.com",
        "www.cftc.gov",
        "www.finra.org",
        "query1.finance.yahoo.com",
        "query2.finance.yahoo.com",
    }
)


def us_enabled() -> bool:
    return bool(US_ENABLED)
