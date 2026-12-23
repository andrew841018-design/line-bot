"""市場盤勢（/盤勢，2026-10-17）的對外抓取：所有來源都經過這裡。

規則（PLAN §3、§19.2；審查 GP2 I3）：
- 只收 https、port 443、沒有帳密、主機在白名單內；不轉址（各來源的網址都已實測是最終網址，
  例 trumpstruth 用 www、SSGA 用不帶 /us/en/intermediary 的路徑）。
- 底層用 bot 既有的 `safe_fetch.fetch`：工作執行緒＋總時間截止（慢慢滴的回應也會被切掉）、
  `trust_env=False`（不吃環境 proxy、~/.netrc）、解壓後的位元組上限（gzip 炸彈也算）。
- 先看狀態碼、再看 Content-Type：429／403（news.google.com 另加 503）→ 該主機冷卻 2 小時；
  3xx → moved；其他非 200 → status。
- 請求前先在帳本預扣（間隔與每日上限），帳本由 job 用 SQLite 實作、測試用記憶體版。

錯誤一律丟 `FetchError(kind)`，只帶種類、不帶回應內容（outcome 只記列舉值）。
這個模組 import 時不做任何 I/O；`safe_fetch` 在第一次抓取時才 import。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional, Protocol
from urllib.parse import urlsplit

import market_us_switch

ALLOWED_HOSTS = frozenset(
    {
        # 美股
        "api.nasdaq.com",
        "www.ssga.com",
        "www.moneydj.com",
        "cdn-api.cboe.com",
        "home.treasury.gov",
        "www.cftc.gov",
        "www.finra.org",
        "www.federalreserve.gov",
        "query1.finance.yahoo.com",
        "query2.finance.yahoo.com",
        # 通膨（CPI、核心 CPI）：2026-10-24 Andrew 同意新增 api.bls.gov；v1 免註冊、每天 25 次（market_store.HOST_RULES 限每台北日 12 次）
        "api.bls.gov",
        # 台股
        "www.twse.com.tw",
        "openapi.twse.com.tw",
        "openapi.taifex.com.tw",
        "api.finmindtrade.com",
        # 新聞、川普原文
        "news.google.com",
        "www.trumpstruth.org",
        # 2026-10-24：Andrew 選用 MacroMargin 的「川普壓力指數（TACO 指數）」（財經M平方的 MM 指數對程式回 403＋Cloudflare 驗證，
        # 不繞過、不登入）。個人網站、找不到使用條款；只抓 robots.txt 明確 Allow 的 /dashboard/trump 那一頁
        # （Disallow /api/、/data/ 與其他 /dashboard/：不碰，也不碰頁面上的「下載源數據」）。見 market_sources_taco。
        "ocmacro.com",
        # 機構動向第一期（2026-10-31 Andrew 定案，PLAN_v2 §1、§3.1）：SOXX 在外股數（iShares 產品頁）、0050 申購買回清單（元大）。
        # 各只准一條精確路徑（ALLOWED_PATHS）；SPY 的 NAV 歷史在 www.ssga.com（上面已有）。見 market_sources_inst
        "www.ishares.com",
        "www.yuantaetfs.com",
        # 2026-10-23：api.coinbase.com、gamma-api.polymarket.com、api.elections.kalshi.com 拿掉。台灣的 ISP 從
        # 10/21 晚上起依法院命令封鎖這三個主機（DNS 改寫到封鎖頁，每次都在 TLS 驗證失敗）；不繞過封鎖，
        # 所以也不能留在白名單裡等著失敗（見 market_sources_misc.PREDICTION_MARKETS_BLOCKED）。
    }
)

# 同一個主機只准特定路徑（2026-10-28 審查 gp2 N2）：ocmacro.com 的 robots.txt 只 Allow /dashboard/trump（Disallow /api/、/data/、
# 其他 /dashboard/）；傳輸層只比主機的話，任何呼叫端都能請求同一主機的任何路徑，robots 之後改了也不會被發現。路徑要完全相等
# （不是前綴：/dashboard/trumpX、/dashboard/trump/../api 都不行），也不准帶查詢字串；不合就當 FetchError("host")、不預扣帳本。
# 不在這個表裡的主機不限路徑。
# 2026-10-31（機構動向第一期）：iShares、元大各只准機構動向用的那一頁（SOXX 產品頁、0050 申購買回清單）；www.ssga.com 不限路徑（維持現狀）。
ALLOWED_PATHS: dict[str, tuple[str, ...]] = {
    "ocmacro.com": ("/dashboard/trump",),
    "www.ishares.com": ("/us/products/239705/ishares-phlx-semiconductor-etf",),
    "www.yuantaetfs.com": ("/tradeInfo/pcf/0050",),
}

COOLDOWN_SECONDS = 7200.0
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 10.0
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126 Safari/537.36"
)
_RATE_LIMIT_503_HOSTS = frozenset({"news.google.com"})


class FetchError(Exception):
    """kind：host、budget、cooldown、timeout、network、too_big、blocked_url、
    rate_limited（429）、blocked（403）、moved（3xx）、status、content_type、not_json。"""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


@dataclass
class Response:
    status: int
    body: bytes
    headers: dict[str, str]
    url: str


class Ledger(Protocol):
    def reserve(self, host: str) -> None:
        """間隔或每日次數不夠、或主機在冷卻中就丟 FetchError("budget"／"cooldown")。"""

    def cooldown(self, host: str, seconds: float) -> None:
        """把主機放進冷卻（429／403 之後）。"""


def host_of(url: str) -> Optional[str]:
    """合格網址的主機名（小寫）；不是 https:443、帶帳密、不在白名單、或（這個主機有路徑限制時）路徑不是 ALLOWED_PATHS 裡的就回 None。"""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port not in (None, 443):
        return None
    host = (parts.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        return None
    if host in market_us_switch.US_ONLY_HOSTS and not market_us_switch.us_enabled():
        return None  # 美股已拿掉（2026-12-20）：在預扣額度與連線之前擋
    paths = ALLOWED_PATHS.get(host)
    if paths is not None and (parts.path not in paths or parts.query):
        return None
    return host


def fetch(
    url: str,
    *,
    max_bytes: int,
    timeout: float = 15.0,
    accept: tuple[str, ...] = ("json",),
    headers: Optional[dict[str, str]] = None,
    ledger: Optional[Ledger] = None,
) -> Response:
    """抓一次；`timeout` 是整個請求的總時間上限（秒），`accept` 是 Content-Type 要含的子字串。"""
    host = host_of(url)
    if host is None:
        raise FetchError("host")
    if ledger is not None:
        ledger.reserve(host)
    import requests  # noqa: PLC0415 - 只有真的要抓時才載入
    import safe_fetch  # noqa: PLC0415

    merged = {"User-Agent": _UA, "Accept": "*/*"}
    merged.update(headers or {})
    try:
        resp = safe_fetch.fetch(
            url,
            headers=merged,
            timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
            deadline=timeout,
            max_bytes=max_bytes,
            accept_types=None,  # 先看狀態碼再看型別：429 的 HTML 頁也要能觸發冷卻
            allow_redirects=False,
        )
    except safe_fetch.TooLarge:
        raise FetchError("too_big") from None
    except safe_fetch.FetchTimeout:
        raise FetchError("timeout") from None
    except safe_fetch.FetchRefused:
        raise FetchError("blocked_url") from None
    except requests.Timeout:
        raise FetchError("timeout") from None
    except requests.RequestException:
        raise FetchError("network") from None
    except OSError:
        raise FetchError("network") from None
    status = int(resp.status_code)
    if status == 429 or (status == 503 and host in _RATE_LIMIT_503_HOSTS):
        if ledger is not None:
            ledger.cooldown(host, COOLDOWN_SECONDS)
        raise FetchError("rate_limited")
    if status == 403:
        if ledger is not None:
            ledger.cooldown(host, COOLDOWN_SECONDS)
        raise FetchError("blocked")
    if 300 <= status < 400:
        raise FetchError("moved")
    if status != 200:
        raise FetchError("status")
    content_type = str(resp.headers.get("Content-Type") or "").lower()
    if accept and not any(token in content_type for token in accept):
        raise FetchError("content_type")
    body = resp.content or b""
    return Response(status, body, {str(k).lower(): str(v) for k, v in resp.headers.items()}, url)


def fetch_json(url: str, **kwargs: Any) -> Any:
    """抓 JSON（容許 UTF-8 BOM）；解析不了丟 FetchError("not_json")。"""
    kwargs.setdefault("accept", ("json",))
    response = fetch(url, **kwargs)
    try:
        return json.loads(response.body.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise FetchError("not_json") from None


def fetch_text(url: str, *, encoding: str = "utf-8", **kwargs: Any) -> str:
    """抓文字（CSV、RSS、HTML）；解碼錯誤的字換成 U+FFFD，交給解析器判斷。"""
    response = fetch(url, **kwargs)
    return response.body.decode(encoding, errors="replace").lstrip("\ufeff")
