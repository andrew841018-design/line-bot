"""咪寶拿掉美股：背景抓取停掉的部分（ops/state/line_bot_us_removal_20261220/PLAN_v3.md §1、§2）。

rehash.sh 會跑這支（test_market_*.py）：不讀正式路徑、不連網，只用合成資料。
"""

from __future__ import annotations

import pytest

import market_http
import market_tasks
import market_us_switch


@pytest.fixture
def us_off(monkeypatch):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", False)


# ── 停用任務名單 ───────────────────────────────────────────────────────────────────────


def test_every_us_task_is_either_stopped_or_kept():
    import market_pipeline_inst
    import market_pipeline_us

    table = {row[0] for row in market_pipeline_us.TASK_TABLE}
    us_tasks = table | {market_pipeline_inst.US_KEY}
    assert market_us_switch.STOPPED_TASKS | market_us_switch.KEPT_US_TASKS == us_tasks
    assert market_us_switch.STOPPED_TASKS & market_us_switch.KEPT_US_TASKS == set()


def test_only_the_stopped_names_are_filtered(us_off, monkeypatch):
    import jobs.market_snapshot as job

    fake = [
        market_tasks.Task(name, "core", lambda ctx: True, lambda ctx: "ok", 1.0)
        for name in ("us.hist", "us.flows", "us.options", "us.ust", "us.events.fomc", "us.fake_x", "tw.hist")
    ]
    monkeypatch.setattr(market_tasks, "registered", lambda: list(fake))
    assert [task.name for task in job._active_tasks()] == ["us.ust", "us.events.fomc", "us.fake_x", "tw.hist"]


def test_nothing_is_filtered_when_the_switch_is_on(monkeypatch):
    import jobs.market_snapshot as job

    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    fake = [market_tasks.Task(name, "core", lambda ctx: True, lambda ctx: "ok", 1.0) for name in ("us.hist", "tw.hist")]
    monkeypatch.setattr(market_tasks, "registered", lambda: list(fake))
    assert [task.name for task in job._active_tasks()] == ["us.hist", "tw.hist"]


# 正式 job 載入全部 pipeline 之後，開關關著（模組裡的預設值，子程序不經過 conftest）還會跑的任務：手寫，不從 registered() 推
ACTIVE_WHEN_REMOVED = (
    "us.ust", "us.events.fomc", "tw.holidays", "tw.allbut", "tw.bfi82u", "tw.twt49u", "tw.margin", "tw.taifex.futures",
    "tw.taifex.options_inst", "tw.taifex.pcr", "tw.taifex.txo", "tw.taifex.fx", "tw.allbut.backfill", "tw.bfi82u.backfill",
    "tw.twt49u.bootstrap", "tw.finmind", "tw.pe", "tw.revenue", "tw.holdings", "tw.t86", "news.us", "news.tw", "news.iran",
    "news.semi", "trump.feed", "election.polymarket.house", "election.kalshi.house", "election.polymarket.senate",
    "election.kalshi.senate", "macro.yahoo", "macro.taco", "tw.flows", "us.infl.be", "us.infl.cpi",
)
_REGISTRY_PROBE = (
    "import sys, json\n"
    "def _guard(event, args):\n"
    "    if event in ('socket.connect', 'socket.getaddrinfo'):\n"
    "        raise OSError('no network in this test')\n"
    "sys.addaudithook(_guard)\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import market_tasks, market_us_switch\n"
    "from jobs import market_snapshot as job\n"
    "status = market_tasks.load_modules(list(job.PIPELINES))\n"
    "print(json.dumps({'switch': market_us_switch.US_ENABLED, 'status': status,\n"
    "                  'registered': [t.name for t in market_tasks.registered()],\n"
    "                  'active': [t.name for t in job._active_tasks()]}))\n"
)


def test_the_real_job_runs_only_the_kept_tasks():
    """子程序：和 launchd 一樣不經過 conftest（開關是檔案裡的預設值）、-I、連網就丟例外。"""
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    here = Path(__file__).resolve().parent
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONSTARTUP")}
    out = subprocess.run([sys.executable, "-I", "-c", _REGISTRY_PROBE, str(here)], cwd=here, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    got = json.loads(out.stdout)
    assert got["switch"] is False  # 上線的預設值
    assert set(got["status"].values()) == {"ok"}
    assert tuple(got["active"]) == ACTIVE_WHEN_REMOVED
    assert set(got["registered"]) - set(got["active"]) == market_us_switch.STOPPED_TASKS  # 每個停用名都真的登記過


# ── 主機 ──────────────────────────────────────────────────────────────────────────────

def _us_urls() -> list[str]:
    """正式程式真的會抓的網址（從各來源模組的常數組），不是手打的；Yahoo 的 query2 和 query1 同一個服務、同一條路徑。"""
    import market_sources_inst
    import market_sources_misc
    import market_sources_us as us

    spark = market_sources_misc.YAHOO_SPARK_URL.format(symbols="SPY")
    return [
        us._nasdaq_url("quote/SPY/historical", {"assetclass": "etf"}),
        us.CBOE_OPTIONS_URL.format(symbol="SPY"),
        us.CBOE_QUOTE_URL.format(symbol="VIX"),
        us.CBOE_ETF_QUOTE_URL.format(symbol="VOO"),
        us.SSGA_SPY_URL,
        market_sources_inst.SSGA_NAVHIST_URL,
        market_sources_inst.ISHARES_URL,
        us.CFTC_TFF_URL,
        us.FINRA_MARGIN_URL,
        spark,
        spark.replace("query1.", "query2.", 1),
    ]


def _host(url: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(url).hostname


def test_the_url_list_covers_every_us_only_host():
    assert {_host(url) for url in _us_urls()} == set(market_us_switch.US_ONLY_HOSTS)


@pytest.mark.parametrize("index", range(11))
def test_a_us_only_host_is_refused_before_the_ledger(us_off, index):
    url = _us_urls()[index]
    assert market_http.host_of(url) is None
    ledger = _Ledger()
    with pytest.raises(market_http.FetchError) as caught:
        market_http.fetch(url, max_bytes=1024, ledger=ledger)
    assert caught.value.kind == "host"
    assert ledger.reserved == []


@pytest.mark.parametrize("index", range(11))
def test_us_hosts_are_unchanged_when_the_switch_is_on(monkeypatch, index):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    url = _us_urls()[index]
    assert market_http.host_of(url) == _host(url)


def test_the_hosts_still_in_use_stay_allowed(us_off):
    for host in sorted(market_http.ALLOWED_HOSTS - market_us_switch.US_ONLY_HOSTS):
        paths = market_http.ALLOWED_PATHS.get(host)
        path = sorted(paths)[0] if paths else "/x"
        assert market_http.host_of(f"https://{host}{path}") == host
    assert "www.moneydj.com" in market_http.ALLOWED_HOSTS - market_us_switch.US_ONLY_HOSTS


def test_us_only_hosts_are_all_allowed_hosts():
    """名單打錯字時這裡會紅（擋一個不存在的主機等於沒擋）。"""
    assert market_us_switch.US_ONLY_HOSTS <= market_http.ALLOWED_HOSTS


class _Ledger:
    def __init__(self):
        self.reserved: list[str] = []

    def reserve(self, host):
        self.reserved.append(host)
        raise AssertionError("a US host must not reach the ledger")

    def cooldown(self, host, seconds):
        pass


# ── MoneyDJ：美股 ETF 停、台股 0050 照抓 ───────────────────────────────────────────────


class _Http:
    def __init__(self):
        self.urls: list[str] = []

    def fetch(self, url, **_kwargs):
        self.urls.append(url)
        raise market_http.FetchError("synthetic")


def test_moneydj_us_etf_is_stopped_but_taiwan_is_not(us_off):
    import market_sources_us

    http = _Http()
    with pytest.raises(market_http.FetchError) as caught:
        market_sources_us.fetch_moneydj_holdings("SOXX", http=http)
    assert caught.value.kind == "host"
    assert http.urls == []
    with pytest.raises(market_http.FetchError):
        market_sources_us.fetch_moneydj_holdings("0050", http=http)
    assert len(http.urls) == 1 and "0050.TW" in http.urls[0]


# ── 宏觀只剩台幣（PLAN_v3 §3、R9） ─────────────────────────────────────────────────────

from datetime import date, datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import market_pipeline_misc as misc  # noqa: E402
import market_pipeline_tw as tw  # noqa: E402
from test_market_pipeline_misc import env, make_ctx, payload, run  # noqa: E402,F401 - env 是 fixture

TPE = ZoneInfo("Asia/Taipei")


def _yahoo_usdtwd(store, day: str) -> None:
    store.put_obs(
        "macro.USDTWD",
        {"value": 32.0, "chg": None, "chg_pct": None, "date": day, "prev_date": None, "source": "Yahoo",
         "symbol": "TWD=X", "bars": [[day, 32.0]]},
        data_date=day,
    )


def _fx(store, day: str, value: float, prev_day: str, prev_value: float) -> None:
    store.put_obs(tw.OBS_FX, {"date": day, "usd_ntd": value, "prev_date": prev_day, "prev_usd_ntd": prev_value},
                  data_date=day)


def test_twd_moves_from_yahoo_to_taifex_with_no_request(us_off, env):
    """12/20 之前寫的台幣是 Yahoo、state 還有 9 個代理在 pending：關閉後零請求，台幣改用 tw.fx，pending 只留台幣。"""
    _yahoo_usdtwd(env.store, "2026-10-14")
    pending = {key: {"tries": 0} for key in ("DXY", "WTI", "BRENT", "GOLD", "SILVER", "BTC", "RUT", "DJI", "IXIC")}
    env.store.set_task_state(misc.STATE_PREFIX + misc.TASK_MACRO, {"d": "2026-10-15", "yahoo": "rate_limited",
                                                                    "pending": pending, "sources": {}})
    _fx(env.store, "2026-10-15", 32.338, "2026-10-14", 32.3)
    now = datetime(2026, 10, 15, 15, 0, tzinfo=TPE).timestamp()
    assert misc.macro_plan(make_ctx(env, now)) == {"d": date(2026, 10, 15), "yahoo": False, "keys": ["USDTWD"]}
    assert run(make_ctx(env, now), "macro.yahoo") == "ok"
    usd = payload(env, "macro.USDTWD")
    assert usd["source"] == misc.SOURCE_FX and usd["date"] == "2026-10-15" and usd["value"] == 32.338
    assert env.http.calls == []
    state = env.store.task_state(misc.STATE_PREFIX + misc.TASK_MACRO)
    assert set(state.get("pending") or {}) <= {"USDTWD"}
    assert misc.macro_plan(make_ctx(env, now + 600)) is None


def test_twd_does_not_loop_when_tw_fx_has_not_moved(us_off, env):
    _fx(env.store, "2026-10-15", 32.338, "2026-10-14", 32.3)
    now = datetime(2026, 10, 15, 15, 0, tzinfo=TPE).timestamp()
    assert run(make_ctx(env, now), "macro.yahoo") == "ok"
    for offset in (60, 600, 7200):
        assert misc.macro_plan(make_ctx(env, now + offset)) is None, offset
    assert env.http.calls == []


def test_twd_moves_on_a_us_holiday_when_taiwan_trades(us_off, env):
    """2027-01-18 美股休市（馬丁路德金紀念日）、台股開盤：台幣照樣前進到 1/18（R9）。"""
    env.store.put_obs("tw.holidays.2027", {"year": 2027, "rows": [], "unknown": []}, data_date=None)
    _fx(env.store, "2027-01-15", 31.5, "2027-01-14", 31.4)
    run(make_ctx(env, datetime(2027, 1, 15, 15, 0, tzinfo=TPE).timestamp()), "macro.yahoo")
    assert payload(env, "macro.USDTWD")["date"] == "2027-01-15"
    _fx(env.store, "2027-01-18", 31.6, "2027-01-15", 31.5)
    now = datetime(2027, 1, 18, 15, 0, tzinfo=TPE).timestamp()
    assert misc.macro_plan(make_ctx(env, now)) == {"d": date(2027, 1, 18), "yahoo": False, "keys": ["USDTWD"]}
    run(make_ctx(env, now), "macro.yahoo")
    assert payload(env, "macro.USDTWD")["date"] == "2027-01-18"
    assert env.http.calls == []


def test_twd_waits_on_a_taiwan_holiday_when_the_us_trades(us_off, env):
    """2026-10-09 國慶日台股休市、美股開盤：台幣停在 10/08，不重算、不送請求。"""
    _fx(env.store, "2026-10-08", 32.1, "2026-10-07", 32.0)
    run(make_ctx(env, datetime(2026, 10, 8, 15, 0, tzinfo=TPE).timestamp()), "macro.yahoo")
    assert payload(env, "macro.USDTWD")["date"] == "2026-10-08"
    now = datetime(2026, 10, 9, 15, 0, tzinfo=TPE).timestamp()
    assert misc.macro_plan(make_ctx(env, now)) is None
    assert env.http.calls == []


# ── job 的監控欄位（PLAN_v3 §4、R8、R10） ─────────────────────────────────────────────

import market_paths  # noqa: E402
import market_store  # noqa: E402


def test_us_freshness_is_all_none_when_removed(us_off, tmp_path):
    from jobs import market_snapshot as job

    store = market_store.Store(tmp_path / "h.sqlite")
    try:
        for symbol in ("VOO", "QQQ", "SOXX", "SPY"):
            store.upsert_closes("us", symbol, [(date(2026, 10, 20), 100.0, 1)], "nasdaq")
        store.put_obs("us.hist.status", {"members_last": "2026-10-16", "vendor": 3}, data_date="2026-10-20")
        later = datetime(2026, 12, 23, 10, 30, tzinfo=TPE).timestamp()
        assert job._us_freshness(store, later) == {"us_etf_lag_sessions": None, "us_etf_lag_s": None,
                                                   "us_members_lag_sessions": None, "us_hist_vendor": None}
    finally:
        store.close()


def test_removed_status_reports_stopped_tasks_and_the_latest_us_write(us_off, tmp_path):
    from jobs import market_snapshot as job

    clock = [1000.0]
    store = market_store.Store(tmp_path / "h.sqlite", now_fn=lambda: clock[0])
    try:
        store.put_obs("us.ust", {"x": 1}, data_date="2026-12-21")  # 還在用的：不算
        store.put_obs("us.infl.cpi", {"x": 1}, data_date="2026-12-21")
        store.put_obs("macro.USDTWD", {"x": 1}, data_date="2026-12-21")
        store.put_obs("macro.TACO", {"x": 1}, data_date="2026-12-21")
        assert job._us_removed_status(store, {"tw.hist": "ok", "us.ust": "ok"}) == {
            "us_enabled": False, "us_stopped_ran": [], "us_obs_last_success_at": None}
        clock[0] = 2000.0
        store.put_obs("us.options.SPY", {"x": 1}, data_date="2026-12-21")
        clock[0] = 3000.0
        store.put_obs("macro.DXY", {"x": 1}, data_date="2026-12-21")
        got = job._us_removed_status(store, {"us.options": "ok", "us.flows": "not_due", "tw.hist": "ok"})
        assert got == {"us_enabled": False, "us_stopped_ran": ["us.flows", "us.options"], "us_obs_last_success_at": 3000.0}
        assert job.sanitize(got) == got
    finally:
        store.close()


def test_removed_status_is_quiet_when_the_switch_is_on(monkeypatch, tmp_path):
    from jobs import market_snapshot as job

    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    store = market_store.Store(tmp_path / "h.sqlite")
    try:
        assert job._us_removed_status(store, {"us.options": "ok"}) == {
            "us_enabled": True, "us_stopped_ran": None, "us_obs_last_success_at": None}
    finally:
        store.close()


def test_us_institutional_sources_are_reported_disabled(us_off, tmp_path):
    from jobs import market_snapshot as job

    store = market_store.Store(tmp_path / "h.sqlite")
    try:
        flows = job._inst_status(store, market_paths.Paths.under(tmp_path), 1_800_000_000.0)["inst_flows"]
    finally:
        store.close()
    assert flows["SOXX"]["enabled"] is False and flows["SPY"]["enabled"] is False
    assert flows["0050"]["enabled"] is True and flows["T86"]["enabled"] is True


def test_the_collect_worker_skips_the_stopped_tasks(us_off, tmp_path):
    """job 的收集那一步真的用過濾後的清單：停用的任務 run 沒被呼叫，留下的照跑，收集紀錄也只有留下的。"""
    import argparse
    import os

    import market_paths
    import market_store
    from jobs import market_snapshot as job

    os.mkdir(tmp_path / "state", 0o700)
    paths = market_paths.Paths.under(tmp_path)
    ran: list[str] = []

    def runner(name):
        def run(ctx):
            ran.append(name)
            return "ok"
        return run

    names = ("us.hist", "us.options", "us.ust", "tw.hist")
    with market_tasks.isolated_registry() as registry:
        registry.extend(market_tasks.Task(name, "core", lambda ctx: True, runner(name), 1.0) for name in names)
        args = argparse.Namespace(budget_s=60.0, pipelines=[], run_id="r1", parent_pid=None)
        assert job._collect_worker(args, paths, lambda: 1_790_000_000.0) == job.EXIT_OK
    assert sorted(ran) == ["tw.hist", "us.ust"]
    store = market_store.Store(paths.history_db, now_fn=lambda: 1_790_000_000.0)
    try:
        state = store.task_state(job.COLLECT_STATE)
    finally:
        store.close()
    assert sorted(state["tasks"]) == ["tw.hist", "us.ust"]


# ── outcome.tasks 不列停用任務（2026-12-22 事後審查 AP10）；預測市場閘門給每日維護（AP9） ─────────────────────────

def _supervisor(tmp_path, now: float = 1_790_000_000.0):
    import os

    from jobs import market_snapshot as job

    os.mkdir(tmp_path / "state", 0o700)
    paths = market_paths.Paths.under(tmp_path)
    return job, paths, job.Supervisor(paths, job.parse_args(["--root", str(tmp_path)]), -1, wall=lambda: now)


def _compose(supervisor, collect: str) -> dict:
    import time

    return supervisor.compose_outcome(code="ok", collect=collect, publish="ok", started_at=1_790_000_000.0,
                                      locked_at=time.monotonic())


def _seed_tasks(paths, extra: dict) -> None:
    store = market_store.Store(paths.history_db, now_fn=lambda: 1_790_000_000.0)
    try:
        store.set_task_state("us.cftc", {"fail_streak": 4, "last_kind": "blocked_url"})  # 上線前一直被擋
        store.set_task_state("tw.hist", {"fail_streak": 0, "last_kind": "ok"})
        for name, state in extra.items():
            store.set_task_state(name, state)
    finally:
        store.close()


def test_outcome_drops_stopped_tasks_when_the_collect_fails(us_off, tmp_path):
    """上線後第一輪 collect 失敗（逾時，這一輪沒有 _collect 紀錄）→ outcome.tasks 退回上一輪存的 task_names（上線前的
    完整清單）：停用的 us.cftc 不能帶著舊的 fail_streak 4 出現（不然 failing 會報它），留下的照列。"""
    job, paths, supervisor = _supervisor(tmp_path)
    _seed_tasks(paths, {job.SUPERVISOR_STATE: {"task_names": ["tw.hist", "us.cftc", "us.ust"]}})
    outcome = _compose(supervisor, "timeout")
    assert sorted(outcome["tasks"]) == ["tw.hist", "us.ust"]
    store = market_store.Store(paths.history_db, now_fn=lambda: 1_790_000_000.0)
    try:
        assert store.task_state(job.SUPERVISOR_STATE)["task_names"] == ["tw.hist", "us.ust"]  # 下一輪的退路也乾淨
    finally:
        store.close()


def test_outcome_drops_stopped_tasks_from_the_collect_record(us_off, tmp_path):
    """這一輪的 _collect 紀錄裡有停用任務（過濾被繞過）：outcome.tasks 照樣不列；跑到了由 us_stopped_ran 報。"""
    job, paths, supervisor = _supervisor(tmp_path)
    _seed_tasks(paths, {job.COLLECT_STATE: {"run_id": supervisor.run_id, "tasks": ["tw.hist", "us.vix"],
                                            "results": {"tw.hist": "ok", "us.vix": "ok"}}})
    outcome = _compose(supervisor, "ok")
    assert sorted(outcome["tasks"]) == ["tw.hist"]
    assert outcome["us_stopped_ran"] == ["us.vix"]


def test_outcome_keeps_every_task_when_the_switch_is_on(monkeypatch, tmp_path):
    monkeypatch.setattr(market_us_switch, "US_ENABLED", True)
    job, paths, supervisor = _supervisor(tmp_path)
    _seed_tasks(paths, {job.SUPERVISOR_STATE: {"task_names": ["tw.hist", "us.cftc", "us.ust"]}})
    outcome = _compose(supervisor, "timeout")
    assert sorted(outcome["tasks"]) == ["tw.hist", "us.cftc", "us.ust"]
    assert outcome["tasks"]["us.cftc"]["fail_streak"] == 4


@pytest.mark.parametrize("value, blocked", [(True, True), (False, False), (None, True), ("False", True), (0, True)])
def test_outcome_carries_the_prediction_market_gate(monkeypatch, tmp_path, value, blocked):
    """每日維護的 us_host_refused 要排除封鎖中的選舉任務（AP9）：job 把 market_sources_misc.PREDICTION_MARKETS_BLOCKED
    帶進 outcome。和 market_pipeline_misc._prediction_blocked 同一個判斷：只有明確的 False 算解除封鎖。"""
    import market_sources_misc

    monkeypatch.setattr(market_sources_misc, "PREDICTION_MARKETS_BLOCKED", value)
    _job, _paths, supervisor = _supervisor(tmp_path)
    assert _compose(supervisor, "timeout")["prediction_markets_blocked"] is blocked


def test_the_shipped_prediction_market_gate_is_blocked(tmp_path):
    _job, _paths, supervisor = _supervisor(tmp_path)
    assert _compose(supervisor, "timeout")["prediction_markets_blocked"] is True
