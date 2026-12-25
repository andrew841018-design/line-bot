"""Which event (or plain reminder) an unquoted correction means, and what it becomes.

「媽媽看牙醫改到禮拜五下午3點」 used to move the first event sharing any word with the message, 媽媽's birthday
dinner included.  main._parse_calendar_correction still decides whether a message is a correction at all; this
module reads that message again and is strict: the words that describe the thing must stand in one title, the day
and the people must fit, and a new day or time that cannot be read changes nothing.

Only functions of their arguments: no database, no log, no network.  The design and Andrew's decisions (D0-D11) are
in ops/state/line_bot_calendar_correction_fix_20261120 (IMPL_DESIGN_v6.md, IMPL_DESIGN_v7_ADDENDUM.md).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Mapping, Optional, Sequence

MAX_DAYS_AHEAD = 400  # the reach of the event search: further away it could never be corrected again (D11)
MAX_DAYS_WITHOUT_YEAR = 365  # D8
MAX_LENGTH = 300  # nobody corrects one event in more than this; also bounds the regular expressions

MARKER_RE = re.compile(r"更正|修正|校正|改成|改為|改到|改在|改至")  # the same words as main's gate
_RESTART_MARKERS = {"更正", "修正", "校正"}  # 「剛剛打錯了，更正：羽球是…」
_RENAME_MARKERS = {"更正", "修正", "校正", "改成", "改為"}

# The word lists come from the reminder-edit branch (b0bd53c, not live); nothing else reads them.
KIN = (
    "爸爸", "媽媽", "哥哥", "姊姊", "姐姐", "弟弟", "妹妹", "阿公", "阿嬤", "阿媽",
    "爺爺", "奶奶", "外公", "外婆", "老公", "老婆", "老爸", "老媽", "爸", "媽",
)
EVERYONE = ("全家人", "全家", "我們家", "大家", "所有人", "我們")
OUTSIDERS = (
    "舅媽", "姨媽", "姑媽", "乾媽", "大媽", "後媽", "奶媽", "繼母", "繼父", "伯母", "嬸嬸", "舅舅", "阿姨", "姑姑",
    "叔叔", "伯伯", "乾爸", "姨丈", "姑丈", "岳父", "岳母", "公公", "婆婆", "表哥", "表姊", "表姐", "表弟", "表妹",
    "堂哥", "堂姊", "堂姐", "堂弟", "堂妹", "鄰居", "隔壁", "同事", "朋友", "同學", "老師", "別人", "人家", "客戶", "老闆",
)
_SAME_PERSON = {"姐姐": "姊姊", "媽": "媽媽", "老媽": "媽媽", "爸": "爸爸", "老爸": "爸爸"}
_PARENTS = "爸媽"
GENERIC = frozenset({
    "行程", "活動", "事情", "事", "約", "安排", "東西", "時間", "日期", "地點", "提醒", "那個", "這個", "這件事", "那件事",
})

_LEAD = (
    "麻煩你", "幫我們把", "幫我把", "幫我們", "幫我", "請把", "麻煩", "拜託", "不好意思", "對不起", "抱歉",
    "剛剛", "剛才", "打錯", "說錯", "講錯", "寫錯", "這次", "那次", "這場", "那場", "這個", "那個", "這筆", "那筆",
    "通知", "一下", "原本", "原定", "原來", "本來", "關於", "那就", "對了", "好的", "收到", "直接", "幫忙", "幫", "謝謝", "咪寶",
    "從", "把", "將", "請", "那", "先", "的", "了", "喔", "哦", "啊", "欸", "嘿", "嗨", "好",
)
_TAIL = (
    "改時間", "改日期", "改期", "有改",
    "的時間", "的日期", "打來說", "通知說", "說", "已經", "還是", "一下", "幫我", "時間", "日期", "就", "先", "也", "再", "還",
    "提前", "提早", "延後", "延期", "臨時", "確定", "時間有變", "有變", "由", "要", "想", "的", "了", "喔", "哦", "啦", "吧", "啊", "欸", "從",
)
# 「我」 as the one who edits, not whose event it is
# (「幫我媽…」 and 「我先生…」 do say whose it is)
_MINE = "|".join(sorted({*KIN, *OUTSIDERS, "先生", "太太", "兒子", "女兒", "小孩", "孩子", "家", "的", "們"}, key=len, reverse=True))
_ACTOR_ME_RE = re.compile(
    rf"(?:請|麻煩你?)?幫我(?!{_MINE})|我(?:已經|先|剛剛|剛才)?(?:把|將)|我(?:先(?!生)|剛剛|剛才|打錯|說錯|講錯|寫錯)"
)
_SYNONYMS = (
    (re.compile(r"看牙醫|看牙齒|看牙|牙醫|洗牙"), "〔牙〕"),
    (re.compile(r"打羽毛球|打羽球|羽毛球|羽球|打球"), "〔球〕"),
)

_ZH = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_WD = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_WK = r"(?:週|周|星期|禮拜)"
_DATE_RE = re.compile(
    r"(?P<ymd>(?<!\d)(?P<y>\d{4})\s*[-/.年]\s*(?P<ym>\d{1,2})\s*[-/.月]\s*(?P<yd>\d{1,2})(?!\d)\s*(?:日(?!本)|號)?)"
    r"|(?P<md>(?<![\d/.])(?P<m>\d{1,2})\s*(?:/|月)\s*(?P<d>\d{1,2})(?![\d/])\s*(?:日(?!本)|號)?)"
    r"|(?P<odd>早一點|晚一點|早點|晚點|改天|到時|下次|明後天|每天"
    rf"|{_WK}[一二三四五六]\s*(?:點|時)"  # 「禮拜三點」: Wednesday, or three o'clock
    rf"|(?:每|隔)個?{_WK}[一二三四五六日天]?"
    rf"|(?:\d+|[一二兩三四五六七八九十]+)個?{_WK}(?!年)(?:以後|之後|後|前)?"
    r"|(?:下下個?|下個?|上個?|這個|本)月(?:底|初|中)?|月底|月初|月中|年底|年初|明年|後年|去年|今年"
    r"|[一二三四五六七八九十]{1,3}月(?:份|底|初|中|[一二三四五六七八九十]{1,3}[日號]?)?|(?<!\d)\d{1,2}月(?:份|底|初|中)?"
    r"|(?<![\d樓])\d{1,2}[號日](?!場|館|樓|出口|線|桌|室|房|門|車|碼|遊|游)|[一二三四五六七八九十]{1,3}號(?!場|館|樓|出口|線|桌|室|房|門|車|碼))"
    r"|(?P<past>大前天|前天|昨天|(?:\d+|[一二兩三四五六七八九十]{1,3})\s*天前"
    rf"|(?<![早晚線])上上?個?{_WK}(?:[一二三四五六日天末])?)"
    r"|(?P<rel>大後天|後天|明天|明日|今天|今日|(?P<after>[\d零〇一二兩三四五六七八九十百千幾數半][\d零〇一二兩三四五六七八九十百千幾數半多~～到至\-]*)\s*天(?:以後|之後|後))"
    rf"|(?P<wend>(?P<wendp>下個?|這個?|本)?(?:週|周)末)"
    rf"|(?P<wday>(?P<wp>下下個?|下個?|這個?|本)?{_WK}(?P<w>[一二三四五六日天]))"
    rf"|(?P<wset>(?P<wsp>下下個?|下個?|這個?|本){_WK})"
)
# a day of the year with a name: part of what the thing is called, but no day this can read as a new one
_FESTIVAL_RE = re.compile(r"除夕|過年|跨年|元旦|聖誕|中秋|端午|清明|春節|國慶|連假|[情母父]\S{0,2}節|初[一二三四五六七八九十]")
_WD_AFTER_RE = re.compile(rf"\s*[(（]\s*{_WK}?(?P<a>[一二三四五六日天])\s*[)）]|\s*{_WK}(?P<b>[一二三四五六日天])")
_DAYPARTS = {
    "凌晨": (0, 6), "半夜": (0, 6), "早上": (4, 12), "上午": (4, 12), "中午": (11, 15), "下午": (12, 19),
    "傍晚": (16, 20), "晚上": (17, 24), "晚間": (17, 24),
}
_DAYPART_RE = re.compile("|".join(_DAYPARTS))
_RANGE_GAP_RE = re.compile(r"\s*(?:-|~|～|－|–|—|到|至)\s*")

# ── the grammar of a new value (post-review 2026-12-25) ──
# Read from the first word after the marker: days, halves of the day, clock times and filler, nothing else.
_NUM = r"(?:\d{1,2}|[零〇一二兩三四五六七八九十]{1,3})"
_FILLER_RE = re.compile(
    r"大約|大概|差不多|左右|前後|那天|當天|開始|集合|見面|見|準時|時間|日期|好了|就好|[\s:：的約在是為成和跟到至就整喔哦囉啦了吧\-~～－–—]"
)
_CLAUSE_RE = re.compile(r"[,，。!！;；、\n]+")
_ASIDE_RE = re.compile(r"[(（](?:原本|原定|本來|原來|原)[^()（）]*[)）]")
# a four-digit time no word after it makes a price, a room or a name
_NOT_A_TIME = r"(?!\d|\s*(?:年|元|塊|人|個|室|號|樓|教室|會議室|包廂|館|桌|巷|弄|棟|線|路|餐廳|吃到飽|的?套餐))"
_CLOCK_RE = re.compile(
    rf"(?P<h1>\d{{1,2}})\s*[:：]\s*(?P<m1>[0-5]\d)(?!\d)"
    rf"|(?P<h2>{_NUM})\s*(?:點鐘?|時)(?!間|候|常)"
    rf"|(?P<h4>[01]\d|2[0-3])(?P<m4>[0-5]\d){_NOT_A_TIME}"
)
# What a number right after 「8點」 is: minutes, or a count of something.  Where both can be meant (「6點30人都到」,
# 「8點 10-12人」) it is neither, and nothing is written.  Do not add words here to make a sentence pass: a wrong
# minute is worse than asking again.
_MINUTE_RE = re.compile(rf"\s*(?:(?P<half>半)(?!個|小時|天)|(?P<quarter>[一三])刻(?!鐘)|(?P<m>{_NUM})\s*分(?!鐘|機|店))")
_NUMBER_RE = re.compile(r"(?P<gap>\s*)(?P<n>\d+|(?:(?!一[起定樣同律])[零〇一二兩三四五六七八九十])+)")  # 「三十一起去」
_COUNTED_RE = re.compile(
    rf"\s*(?:{_NUM}\s*(?:個(?!小時)|位|人|桌|樓(?![上下])|[Ff](?![A-Za-z])|大(?=\s*{_NUM}\s*小|人)|小時(?!前))"
    r"|\d\s*(?:家人|面|館)|\d{1,3}\s*(?:號?室|號桌)|一(?:起|定|樣|同|律|家))"
)
_MAYBE_UNIT_RE = re.compile(
    r"\s*(?:[多幾來]|[個位人名歲元塊樓Ff桌號室館面家張大小時棟間場次盒份度%天年杯組隊台折坪]|分鐘|公|月|週|周|刻)"
)
_NO_UNIT_RE = re.compile(r"\s*(?:大家|大門|大廳|家裡|家門|樓下|樓上)")
_HARD_CLOCK_RE = re.compile(rf"{_NUM}\s*[點時](?!間|候|常)|\d{{1,2}}\s*[:：]\s*[0-5]\d")
_ADDRESS_BEFORE_RE = re.compile(r"(?:路|街|巷|弄|段|掛號|號碼|\d)\s*$")
# 1930 that no word before or after it makes a room, a price or a code
_BARE_CLOCK_RE = re.compile(
    r"(?<![\d.])(?<!密碼)(?<!分機)(?<!代碼)(?<!號碼)(?<!電話)(?<!編號)(?<!每人)(?<!預算)(?<!教室)(?<!會議室)(?<!包廂)"
    rf"(?:[01]\d|2[0-3])[0-5]\d{_NOT_A_TIME}"
)
# right after the value these make it another day or time, or no decision at all
_CHANGES_RE = re.compile(
    r"以後|之後|後(?!面|門)|以前|之前|前(?!鎮|面|台|往|門)|隔(?!壁)|那週|那周|當週|起?碼|多|不|沒|可能|也許|或|還是|如果|再"
    r"|[aApP]\.?[mM]|年|月|日(?![本式月])|號|天(?![母香津下])|點|分|秒|:|/|太"
)
_UNDECIDED_RE = re.compile(
    r"不行|沒空|再說|再約|再看|不確定|可能|或者|還是|如果|取消|嗎|[?？]|不要(?!遲到|忘|晚|帶)|不能(?!來的|遲到|忘)"
    r"|太[晚早趕遠久]|會不會|好不好|有沒有|如何|怎麼樣|幾點|誰說|沒辦法"
)
# a new day with the hour put in words: the old hour is not what they mean
_HOUR_IN_WORDS_RE = re.compile(
    r"下班|放學|下課|午休|時間(?:再|未|另|待)|(?:提早|提前|延後|早|晚)(?:[\d一兩二三半]|十)[^,，。\s]{0,4}(?:小時|分|鐘頭)(?!\S{0,3}提醒)"
)
_OLD_VALUE_RE = re.compile(r"\s*(?:原本|原定|本來|原來)")


_NOT_A_NAME_RE = re.compile(
    r"取消|停辦|暫停|延期|延後|提前|提早|改期|順延|線上|視訊|遠端|外帶|外送|在家|下次|改天|不|沒|別家|免|未定|待定|再說|算了"
    r"|^[一二兩三四五六七八九十幾數半]|老地方|照舊|一樣|原定|原來|原本|確定|決定|飯前|飯後|餐前|餐後|平日|假日|包廂|自費|小時"
    r"|什麼|哪|^改|醫[師生]$|通知|狀況|再|都可以|各自|自己|付|開車|搭|騎|走路|隨便|先"
    r"|過[一二兩三四五六七八九十幾]|(?:中心|店|館|餐廳|公司|教室|球場|車站|百貨|醫院|診所|學校)$"
    r"|[?？@嗎呢]|(?:了|啦|喔|囉|吧|耶|的|家)$|一點|比較|一下|如果|可能|應該|昨天|剛剛|之前|全部"
)
_FIELD_WORDS = frozenset({"一下", "這個", "那個", "日期", "時間", "標題", "事項", "內容", "地點"})


@dataclass(frozen=True)
class Reader:
    """What one message is read with.  ``names``: alias or role -> the member's own label, read afresh each message."""

    today: date
    names: Mapping[str, str]
    clock_re: "re.Pattern[str]"
    parse_clock: Callable[[str], Optional[str]]
    nearest_year: Callable[[str, tuple[int, int]], str]
    speaker: str = ""
    stale: bool = False  # the message is old: 明天 and 禮拜五 no longer say which day

    def canon(self, name: str) -> str:
        name = _SAME_PERSON.get(name, name)
        return self.names.get(name, name)

    def people(self, text: str) -> "People":
        found = People()
        outsiders, everyone = set(OUTSIDERS), set(EVERYONE)
        words = sorted({*KIN, *EVERYONE, *OUTSIDERS, _PARENTS, "咪寶", *(n for n in self.names if n)}, key=len, reverse=True)
        rest: list[str] = []
        i = 0
        while i < len(text):
            word = next((w for w in words if text.startswith(w, i)), None)
            if word is None:
                rest.append(text[i])
                i += 1
                continue
            i += len(word)
            if word == "咪寶":
                continue
            found.words.append(word)
            if word in outsiders:
                found.others.add(word)
            elif word in everyone:
                found.everyone = True
            elif word == _PARENTS:
                found.family |= {self.canon("爸爸"), self.canon("媽媽")}
            else:
                found.family.add(self.canon(word))
        found.rest = "".join(rest)
        return found


@dataclass
class People:
    family: set[str] = field(default_factory=set)
    others: set[str] = field(default_factory=set)
    everyone: bool = False
    words: list[str] = field(default_factory=list)
    rest: str = ""


@dataclass(frozen=True)
class Days:
    """The days one stretch of text names.  status: none | ok | past | bad"""

    status: str
    days: frozenset[date] = frozenset()
    label: str = ""


@dataclass(frozen=True)
class Parts:
    """One way of cutting the message into what is described and what it becomes."""

    mode: str  # head | tail | whole
    phrase: str
    days: Days
    people: People
    new_text: str
    rename_text: Optional[str]
    free_name: bool = field(default=False, kw_only=True)  # the name came after 「更正：X是…」
    dayparts: frozenset[str] = frozenset()  # 「中午的聚餐」
    stop: str = ""  # person | past | date | short: this message picks nothing


@dataclass(frozen=True)
class NewValue:
    status: str  # ok | none | bad | past | far
    day: Optional[str] = None
    clock: Optional[str] = None
    title: Optional[str] = None


@dataclass(frozen=True)
class Found:
    rows: tuple = ()
    why: str = ""  # with no row: no_candidate | date | person


def nfkc(text: object) -> str:
    """NFKC, and 今晚／明早 written out so that the half of the day is not lost with the date."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = re.sub(r"(今|明|昨)晚上?", r"\1天晚上", s)
    return re.sub(r"(今|明|昨)早上?", r"\1天早上", s)


def norm(text: object) -> str:
    return re.sub(r"[^\w〔〕]+|_", "", str(text or ""))


def _int(raw: str) -> Optional[int]:
    """12, 三, 十二, 二十, 二十五; None for anything else (「兩三」, 「一百二十」, 「3-4」)."""
    if re.fullmatch(r"\d{1,3}", raw):
        return int(raw)
    m = re.fullmatch(r"([一二三四五六七八九])?(十)?([一二兩三四五六七八九])?", raw)
    if not raw or not m or (m[1] and not m[2] and m[3]):
        return None
    if m[2]:
        return _ZH.get(m[1], 1) * 10 + _ZH.get(m[3], 0)
    return _ZH[raw]


def _monday(day: date, weeks: int) -> date:
    return day - timedelta(days=day.weekday()) + timedelta(days=7 * weeks)


def _weeks(prefix: Optional[str]) -> int:
    prefix = prefix or ""
    return 2 if prefix.startswith("下下") else 1 if prefix.startswith("下") else 0


def _date_tokens(text: str) -> list[tuple[int, int, "re.Match[str]", Optional[int]]]:
    """(start, end, match, weekday written right after a full date) in reading order."""
    out = []
    pos = 0
    while (m := _DATE_RE.search(text, pos)) is not None:
        end, weekday = m.end(), None
        if m["ymd"] or m["md"]:
            after = _WD_AFTER_RE.match(text, end)
            if after:
                weekday, end = _WD[after["a"] or after["b"]], after.end()
        out.append((m.start(), end, m, weekday))
        pos = max(end, m.start() + 1)
    return out


def _token_days(m: "re.Match[str]", weekday: Optional[int], reader: Reader, *, event_day: Optional[str]) -> Optional[frozenset]:
    """The days a token may mean; None when it cannot be told.  A past word is handled by the caller."""
    today = reader.today
    try:
        if m["ymd"]:
            days = {date(int(m["y"]), int(m["ym"]), int(m["yd"]))}
        elif m["md"]:
            month, day = int(m["m"]), int(m["d"])
            if event_day is not None:
                days = {date.fromisoformat(reader.nearest_year(event_day, (month, day)))}
            else:
                try:
                    this_year = date(today.year, month, day)
                except ValueError:  # 2/29
                    this_year = None
                days = {this_year if this_year and this_year >= today else date(today.year + 1, month, day)}
        elif reader.stale or m["odd"]:
            return None
        elif m["rel"]:
            word = m["rel"]
            ahead = _int(m["after"].strip()) if m["after"] else {"今": 0, "明": 1, "後": 2, "大": 3}[word[0]]
            if ahead is None:
                return None
            days = {today + timedelta(days=ahead)}
        elif m["wend"]:
            saturday = _monday(today, _weeks(m["wendp"])) + timedelta(days=5)
            days = {saturday, saturday + timedelta(days=1)}
        elif m["wday"]:
            wanted = _WD[m["w"]]
            if m["wp"]:
                days = {_monday(today, _weeks(m["wp"])) + timedelta(days=wanted)}
            else:
                ahead = (wanted - today.weekday()) % 7
                days = {today + timedelta(days=ahead or 7)}
                if not ahead and event_day is None:
                    days.add(today)  # said on that weekday: today's or next week's (D7)
                if event_day is not None:  # 「12/12的聚餐改到週日」: this Sunday, or the one of that week?
                    that_week = _monday(date.fromisoformat(event_day), 0) + timedelta(days=wanted)
                    if that_week > today:
                        days.add(that_week)  # two different days: the caller changes nothing
        else:
            monday = _monday(today, _weeks(m["wsp"]))
            days = {monday + timedelta(days=n) for n in range(7)}
    except (ValueError, OverflowError):
        return None
    if weekday is not None and any(day.weekday() != weekday for day in days):
        return None
    return frozenset(days)


def read_days(text: str, reader: Reader, *, event_day: Optional[str] = None) -> Days:
    """Every date word of ``text`` together.  Two that cannot both hold are 'bad', never one of them.

    Describing (no ``event_day``): 12/26 is the next one to come.  A new value: the one nearest the event's own day.
    """
    days: Optional[frozenset] = None
    label = ""
    for _start, _end, m, weekday in _date_tokens(text):
        if m["past"]:
            return Days("past", label=m[0])
        token = _token_days(m, weekday, reader, event_day=event_day)
        if token is None:
            return Days("bad", label=m[0])
        label = label or m[0]
        days = token if days is None else days & token
        if not days:
            return Days("bad", label=label)
    if days is None:
        return Days("none")
    if max(days) < reader.today:
        return Days("past", days, label)
    return Days("ok", days, label)


def _cut_dates(text: str) -> str:
    out, pos = [], 0
    for start, end, _m, _weekday in _date_tokens(text):
        out.append(text[pos:start])
        pos = end
    out.append(text[pos:])
    return " ".join(out)


def _cut_times(text: str, reader: Reader) -> str:
    return _DAYPART_RE.sub(" ", reader.clock_re.sub(" ", text))


def _strip_ends(text: str) -> str:
    before = None
    while text != before:
        before = text
        for word in _LEAD:
            if text.startswith(word) and len(text) > len(word):
                text = text[len(word):]
        for word in _TAIL:
            if text.endswith(word) and len(text) > len(word):
                text = text[: -len(word)]
    return "" if text in _LEAD or text in _TAIL else text


def _same_words(text: str) -> str:
    for pattern, token in _SYNONYMS:
        text = pattern.sub(token, text)
    return text


def _words(text: str, reader: Reader, *, ends: bool) -> tuple[str, People]:
    """What is left of a description or a title without its day, time and people, and those people."""
    dated = _cut_dates(nfkc(text))
    best: tuple[str, People] = ("", People())
    for source in (_cut_times(dated, reader), dated):  # 「下午茶」: the time word is the name
        s = norm(source)
        if ends:
            s = _strip_ends(s)
        people = reader.people(s)
        rest = people.rest
        if ends:
            rest = _strip_ends(rest)
        else:
            rest = re.sub(r"的$", "", rest)
        rest = re.sub(r"^[和跟與]*的?", "", rest)  # 「媽媽和爸爸的回診」
        rest = re.sub(r"^(?:要去|去)(?=..)", "", rest)  # 「媽媽去看眼科」
        verb = re.fullmatch(r"(?:記得)?(?:要去|去|要)?([接載送陪找])(放學|下課|下班|回家)?", rest)
        fetched = verb and next((w for w in people.words if verb[1] + w in s), None)
        if fetched:  # 「接媽媽」 is the whole task, not somebody's 「接」; 「媽媽接爸爸」 fetches 爸爸
            rest = verb[1] + _SAME_PERSON.get(fetched, fetched) + (verb[2] or "")
        if len(rest) >= 2:
            return rest, people
        if source is not dated and not rest:
            return rest, people  # nothing but a time: no description at all
        if not best[0]:
            best = (rest, people)
    return best


def core(title: object, reader: Reader) -> str:
    return _same_words(_words(str(title or ""), reader, ends=False)[0])


def _says_me(text: str) -> bool:
    return "我" in _ACTOR_ME_RE.sub("", norm(nfkc(text))).replace("我們", "")


def _last_clause(described: str, reader: Reader) -> str:
    """「跟大家說一下，聚餐」 -> 「聚餐」, when what comes first names no day and nobody in particular."""
    clauses = [c for c in re.split(r"[,，。.!！;；\n]+(?!\d)", described) if norm(c)]
    if len(clauses) < 2:
        return described
    before = " ".join(clauses[:-1])
    people = reader.people(norm(before))
    if people.family or people.others or _says_me(before) or _date_tokens(before):
        return described
    raw = _words(_ACTOR_ME_RE.sub(" ", clauses[-1]), reader, ends=True)[0]
    return clauses[-1] if len(raw) >= 2 and raw not in GENERIC else described


def _parts(mode: str, described: str, new_text: str, rename_text: Optional[str], reader: Reader, before: str = "") -> Parts:
    described = _last_clause(nfkc(described), reader)
    described = re.sub(  # 「診所通知看牙醫」: who told us is not part of the name
        r"^\s*(?:診所|醫院|餐廳|老師|教練|店家|對方|學校|客服)(?:剛剛|剛才|剛)?(?:打電話來?|打來|來電|通知(?!單)|說(?![明故書話法])|表示)+(?=\S{2})", "", described)
    source = _ACTOR_ME_RE.sub(" ", described)
    raw, people = _words(source, reader, ends=True)
    days = read_days(described, reader)
    if before:  # 「明天更正：羽球是下午4點」
        early = read_days(before, reader)
        if early.status != "none":
            if days.status == "none":
                days = early
            elif "past" in (early.status, days.status):
                days = Days("past", label=days.label)
            else:
                both = early.days & days.days
                days = Days("ok", both, days.label) if both else Days("bad", label=days.label)
    phrase = _same_words(raw)
    stop = ""
    if _says_me(described):
        stop = "person"
    elif days.status == "past":
        stop = "past"
    elif days.status == "bad":
        stop = "date"
    elif len(raw) < 2 or raw in GENERIC:
        stop = "short"
    dayparts = frozenset() if mode == "whole" else frozenset(_DAYPART_RE.findall(_cut_dates(described)))
    return Parts(mode, phrase, days, people, new_text, rename_text, dayparts, stop)


def _first_time_clause(text: str) -> int:
    """Where the first clause with a time in it ends; the end of the text when none has one."""
    for m in re.finditer(r"[^,，。!！;；、\n]+", text):
        if _DAYPART_RE.search(m[0]) or _HARD_CLOCK_RE.search(m[0]) or _BARE_CLOCK_RE.search(m[0]):
            return m.end()
    return len(text)


def cuts(text: str, reader: Reader) -> list[Parts]:
    """The ways to read the message, best first (at most two)."""
    s = nfkc(text)
    if len(s) > MAX_LENGTH:
        return []
    markers = list(MARKER_RE.finditer(s))
    if not markers:
        return []
    first, last = markers[0], markers[-1]
    prefix, tail = s[: first.start()], s[first.end():]
    if first[0].startswith("改"):
        prefix = re.sub(r"(?:[更變]|(?<![維整裝檢])修)$", "", prefix)  # 「時間更改到」, 「修改為」
    rename = s[last.end():] if last[0] in _RENAME_MARKERS else None

    def after_marker() -> Parts:
        before = reader.people(norm(prefix))
        cut = MARKER_RE.search(tail)
        verb = re.search(r"[是為]", tail[1:])  # 「更正為1600」 starts with its own 為
        at = min((m.start() + n, m.end() + n, m[0]) for m, n in ((cut, 0), (verb, 1)) if m) if cut or verb else None
        if at is None:
            stop = _first_time_clause(tail)  # what follows it (「，先拿蛋糕」) describes nothing
            parts = _parts("whole", tail[:stop], _cut_dates(tail[:stop]) + tail[stop:], None, reader, prefix)
        else:
            may_rename = at[2] in _RENAME_MARKERS or at[2] in "是為"
            parts = _parts("tail", tail[: at[0]], tail[at[1]:], tail[at[1]:] if may_rename else None, reader, prefix)
            parts = replace(parts, free_name=at[2] in "是為")
        if before.family or before.others or _says_me(prefix):  # who is talking, or whose it is: not to be guessed (D10)
            return Parts(parts.mode, parts.phrase, parts.days, parts.people, parts.new_text, None, stop="person")
        return parts

    head = _parts("head", prefix, tail, rename, reader)
    if len(head.phrase) < 2:
        return [after_marker()]
    out = [head]
    if first[0] in _RESTART_MARKERS and (re.search(r"[是為]", tail[1:]) or MARKER_RE.search(tail)):
        out.append(after_marker())
    return out


# ── whose it is ──────────────────────────────────────────────────────────────


def title_people(title: str, participants: Iterable[str], reader: Reader) -> People:
    found = reader.people(norm(nfkc(title)))
    known = {reader.canon(k) for k in KIN} | set(reader.names.values())
    for name in participants or ():
        one = reader.people(norm(nfkc(name)))
        found.everyone = found.everyone or one.everyone or str(name).strip().lower() == "all"
        found.others |= one.others
        found.family |= one.family & known
        if not one.words and str(name).strip().lower() != "all":
            found.others.add(str(name))
    return found


def fits_person(parts: Parts, whose: People, same_name: bool, reader: Reader, named: frozenset = frozenset()) -> bool:
    """``named``: the family members the title itself names; they come before who takes part."""
    said = parts.people
    if said.others and not said.others & whose.others:
        return False
    if said.family:
        if whose.family:
            return said.family <= whose.family and (not named or bool(said.family & named))
        return not whose.others and not whose.everyone and same_name
    if said.everyone:
        return whose.everyone or (not whose.family and not whose.others and same_name)
    # nobody named, only part of the title, and it is somebody else's (D6)
    return not whose.family or same_name or reader.speaker in whose.family


def _in_dayparts(dayparts: frozenset, title: str, clock: object) -> bool:
    """「中午的聚餐」 is not the one at 19:00.  A word of the title itself (「下午茶」) says no time."""
    if not re.fullmatch(r"\d{1,2}:\d{2}", str(clock or "")):
        return True
    hour = int(str(clock).split(":")[0])
    return all(word in title or _DAYPARTS[word][0] <= hour < _DAYPARTS[word][1] for word in dayparts)


def pick(parts: Parts, rows: Sequence[Mapping], reader: Reader, *, title, participants, day, clock=None) -> Found:
    """The rows the description fits.  ``title``／``participants``／``day``／``clock`` read one row."""
    named = [(row, core(title(row), reader)) for row in rows]
    named = [(row, whole) for row, whole in named if parts.phrase in whole]
    if not named:
        return Found(why="no_candidate")
    if parts.days.status == "ok":
        named = [(row, whole) for row, whole in named if day(row) in parts.days.days]
        if not named:
            return Found(why="date")
    if parts.dayparts and clock is not None:
        named = [(row, whole) for row, whole in named if _in_dayparts(parts.dayparts, title(row), clock(row))]
        if not named:
            return Found(why="date")
    kept = []
    for row, whole in named:
        whose = title_people(title(row), participants(row), reader)
        in_title = frozenset(reader.people(norm(nfkc(title(row)))).family)
        if fits_person(parts, whose, whole == parts.phrase, reader, in_title):
            kept.append((row, whose))
    if not kept:
        return Found(why="person")
    if len(kept) > 1 and parts.people.family:
        theirs = [(row, whose) for row, whose in kept if whose.family & parts.people.family]
        kept = theirs or kept
    if len(kept) > 1 and parts.people.everyone:
        kept = [(row, whose) for row, whose in kept if whose.everyone] or kept
    return Found(rows=tuple(row for row, _whose in kept))


_LIGHT_START_RE = re.compile(r"^(?:記得|要|去|到|參加|出席|一起|帶|陪|拿|看|上|做|的)+")


def same_task(whole: str, phrase: str) -> bool:
    """A plain reminder is a sentence, not a title: 「午餐後吃藥」 is not 「午餐」."""
    return whole == phrase or _LIGHT_START_RE.sub("", whole) == phrase or whole == _LIGHT_START_RE.sub("", phrase)


# ── what it becomes ──────────────────────────────────────────────────────────


@dataclass
class _Value:
    dates: list[str] = field(default_factory=list)
    clocks: list[tuple[str, str]] = field(default_factory=list)  # (half of the day written with it, H:MM)
    dayparts: list[str] = field(default_factory=list)  # those with no clock right after
    days_last: bool = False  # 「8點週日休息」: a day after the time, with more to say, may be about something else


def _minute(clause: str, pos: int) -> tuple[int, Optional[int]]:
    """The minutes after 「8點」 and where they stop; None when the number there can be read two ways."""
    m = _MINUTE_RE.match(clause, pos)
    if m:
        if m["half"] or m["quarter"]:
            return m.end(), 30 if m["half"] else 15 * _ZH[m["quarter"]]
        raw = m["m"]
        return m.end(), _int(raw[1:] if len(raw) > 1 and raw[0] in "零〇" else raw)
    m = _NUMBER_RE.match(clause, pos)
    if not m:
        return pos, 0
    raw, after = m["n"], clause[m.end():]
    if re.match(r"\s*[/月]", after):
        return pos, (0 if m["gap"] else None)  # 「8點 12/5」: a day
    counted = _COUNTED_RE.match(clause, pos)
    if not (re.fullmatch(r"[0-5]\d", raw) or (not raw[0].isdigit() and (len(raw) > 1 or raw == "十"))):
        return pos, 0  # one digit, 「一起」, 「201室」: no minutes; the caller looks at what it counts
    if not _NO_UNIT_RE.match(after) and _MAYBE_UNIT_RE.match(after):
        return pos, (0 if counted and m["gap"] else None)
    if re.match(r"\s*(?:[:.]|[(（]\s*(?:含|大|小|人|\d|[一二兩三四五六七八九十]))", after):
        return pos, None
    gap = _RANGE_GAP_RE.match(after)
    if gap:
        part = _DAYPART_RE.match(after, gap.end())
        end = part.end() if part else gap.end()
        if re.match(r"\s*\S*?\d|\s*[一二兩三四五六七八九十]", after[end:]) and not _CLOCK_RE.match(after.lstrip(), end - (len(after) - len(after.lstrip()))):
            return pos, None  # 「8點 10-12人」
    return m.end(), _int(raw[1:] if len(raw) > 1 and raw[0] in "零〇" else raw)


def _match_clock(clause: str, pos: int) -> Optional[tuple[int, Optional[str]]]:
    """Where the clock time starting here stops, and HH:MM (None: a time, but which one cannot be told)."""
    m = _CLOCK_RE.match(clause, pos)
    if not m:
        return None
    end = m.end()
    if m["h2"]:
        hour = _int(m["h2"])
        end, minute = _minute(clause, end)
    else:
        hour, minute = int(m["h1"] or m["h4"]), int(m["m1"] or m["m4"])
    if hour is None or minute is None or hour > 23 or minute > 59:
        return end, None
    return end, f"{hour:02d}:{minute:02d}"


def _with_daypart(word: str, clock: str, reader: Reader) -> Optional[str]:
    if not word:
        return clock
    if word in ("凌晨", "半夜") and clock.startswith("12"):
        return None  # 「明天半夜12點」: which night?
    value = reader.parse_clock(word + clock)
    if value is None:
        return None
    low, high = _DAYPARTS[word]
    hour = int(value[:2])
    return value if low <= hour < high or (word == "下午" and hour == high) else None  # 「下午7點」 is said


def _minutes(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def _take_range_end(clause: str, pos: int, start: tuple[str, str], reader: Reader) -> tuple[int, Optional[tuple[str, str]]]:
    """「7點到9點」: where the end stops and the start as it is meant, or None when it is no range."""
    gap = _RANGE_GAP_RE.match(clause, pos)
    if not gap:
        return pos, start
    at = gap.end()
    part = _DAYPART_RE.match(clause, at)
    if part:
        at = re.compile(r"\s*").match(clause, part.end()).end()
    found = _match_clock(clause, at)
    if not found:
        return pos, start
    stop, end = found
    word, clock = start
    if end is None:
        return stop, None
    if part:
        word = word or part[0]
        last = _with_daypart(part[0], end, reader)
        ends = [last] if last else []
    else:
        ends = [end, f"{int(end[:2]) + 12:02d}{end[2:]}"] if int(end[:2]) <= 12 else [end]
    first = _with_daypart(word, clock, reader)
    fits = first is not None and any(_minutes(e) > _minutes(first) for e in ends)
    return stop, ((word, clock) if fits else None)


def _take(clause: str, value: _Value, reader: Reader) -> Optional[int]:
    """Read days, times and filler from the start of the clause into ``value``; where that stops, None if unreadable."""
    pos = 0
    while pos < len(clause):
        date_m = _DATE_RE.match(clause, pos)
        if date_m:
            end = _date_tokens(clause[pos:])[0][1] + pos
            value.dates.append(clause[pos:end])
            value.days_last = bool(value.clocks)
            pos = end
            festival = _FESTIVAL_RE.match(clause, pos) if date_m["ymd"] or date_m["md"] else None
            pos = re.compile(r"[節夜]*").match(clause, festival.end()).end() if festival else pos  # 「12/25聖誕節」
            continue
        part = _DAYPART_RE.match(clause, pos)
        at = re.compile(r"\s*").match(clause, part.end()).end() if part else pos
        clock_m = _match_clock(clause, at)
        if clock_m:
            stop, read = clock_m
            if read is None:
                return None
            pos, start = _take_range_end(clause, stop, (part[0] if part else "", read), reader)
            if start is None:
                return None
            value.clocks.append(start)
            continue
        if part:
            value.dayparts.append(part[0])
            pos = part.end()
            continue
        filler = _FILLER_RE.match(clause, pos)
        if not filler:
            break
        pos = filler.end()
    return pos


def _holds_when(text: str) -> bool:
    """A day or a time anywhere in it.  A room, a price, 「分機1234」 and house numbers are none."""
    if _HARD_CLOCK_RE.search(text) or _DAYPART_RE.search(text) or _BARE_CLOCK_RE.search(text):
        return True
    return any(
        not (m["odd"] and re.search(r"[號日]$", m[0]) and _ADDRESS_BEFORE_RE.search(text[:start]))
        for start, _end, m, _weekday in _date_tokens(text)
    )


def _read_value(text: str, reader: Reader) -> Optional[_Value]:
    """What the new value says, or None when it is mixed with anything that could be about something else.

    「8點，明天記得帶禮物」, 「鼎泰豐，明天我先去訂位」, 「明天，聚餐改到晚上8點」: a day or a time that is not part of the
    value itself.  A later clause joins only when all of it is day, time and filler."""
    value = _Value()
    text = _ASIDE_RE.sub(" ", text)
    if _UNDECIDED_RE.search(text):
        return None
    joins = True
    for n, clause in enumerate(c for c in _CLAUSE_RE.split(text) if c.strip()):
        mine = _Value()
        old = _OLD_VALUE_RE.match(clause) if value.dates or value.clocks else None
        if old:  # 「8點，原本7點」 (「不是7點」 stays refused): the old one, when that is all it says
            said = _take(clause[old.end():], mine, reader)
            if said == len(clause) - old.end() and len(mine.clocks) < 2 and len(mine.dates) < 2:
                continue
            return None
        end = _take(clause, mine, reader)
        if end is None:
            return None
        found = bool(mine.dates or mine.clocks or mine.dayparts)
        rest = clause[end:]
        if _holds_when(rest):
            return None
        if not found:
            # the first clause may be a place (「改到鼎泰豐，禮拜六晚上8點」); later ones only when they say so
            joins = joins and (n == 0 or bool(re.match(r"\s*(?:地點|地址|在|改在|一樣)", clause)))
            continue
        if not joins or (rest and n > 0):
            return None
        if rest:
            if mine.days_last or _CHANGES_RE.match(rest) or (re.match(r"\s*[\d零〇一二兩三四五六七八九十]", rest) and not _COUNTED_RE.match(rest)):
                return None  # 「11/28以後」, 「8點 5大2小」
            joins = False
        value.dates += mine.dates
        value.clocks += mine.clocks
        value.dayparts += mine.dayparts
    if value.dates and not value.clocks and _HOUR_IN_WORDS_RE.search(text):
        return None  # 「改到禮拜五下班後」, 「改到明天，提早一小時」
    return value


def _read_clock(value: _Value, reader: Reader) -> tuple[str, Optional[str]]:
    """(none | ok | bad, HH:MM).  「下午大約3點」 and 「8點晚上」 belong together; two different times do not."""
    if not value.clocks:
        return "none", None
    words = {word for word, _clock in value.clocks if word} | set(value.dayparts)
    if len(words) > 1:
        return "bad", None
    word = next(iter(words), "")
    read = {_with_daypart(word, clock, reader) for _word, clock in value.clocks}
    if len(read) != 1 or None in read:
        return "bad", None
    return "ok", read.pop()


_ACTIVITY_RE = re.compile(
    r"餐|飯|鍋|燒肉|烤肉|吃|喝|茶|咖啡|球|泳|牙|醫|診|檢查|健檢|會$|課$|旅|遊|玩|電影|唱歌|運動|爬山|登山|散步|跑步|健身|瑜珈|按摩"
    r"|剪髮|剪頭髮|購物|逛|拜拜|派對|慶生|生日|考試|面試|演唱會|看展|露營|打(?!包|電話|掃|車)|維修|保養|大掃除"
)


def _new_title(parts: Parts, title: str, reader: Reader) -> Optional[str]:
    if parts.rename_text is None:
        return None
    name = re.sub(r"^[\s為成是::,，]+", "", parts.rename_text)
    name = re.sub(r"[\s。.!！~～]+$", "", name).strip()
    if not 2 <= len(name) <= 20 or name in _FIELD_WORDS or _NOT_A_NAME_RE.search(name) or re.search(r"[\d\x00-\x1f]", name):
        return None
    if _date_tokens(name) or _DAYPART_RE.search(name) or _FESTIVAL_RE.search(name) or reader.clock_re.search(name):
        return None
    if parts.free_name is False and not _ACTIVITY_RE.search(name):
        return None  # 「聚餐改成等通知」: only 「更正：X是Y」 may give any name
    people = reader.people(name)
    if people.words or "我" in name or MARKER_RE.search(name) or re.search(r"[,，;；。\n]", name):
        return None
    if parts.phrase != core(title, reader) or name in title:
        return None
    return "".join(dict.fromkeys(reader.people(nfkc(title)).words)) + name


def new_value(parts: Parts, *, title: str, day: str, clock: Optional[str], reader: Reader, now: datetime) -> NewValue:
    """The new day, time or name; anything in it that cannot be read leaves the whole thing alone."""
    whole = parts.mode == "whole"  # one stretch both describes and changes: its day says which one
    text = parts.new_text
    if whole:
        starts = [m.start() for m in (_DAYPART_RE.search(text), _HARD_CLOCK_RE.search(text), re.search(r"(?<!\d)\d{4}(?!\d)", text)) if m]
        text = text[min(starts):] if starts else ""
    value = _read_value(text, reader)
    if value is None:
        return NewValue("bad")
    if not re.fullmatch(r"\d{2}:\d{2}", str(clock or "")):
        clock = None
    written = " ".join(value.dates)
    days = read_days(written, reader, event_day=day)
    if days.status == "past":
        return NewValue("past")
    if days.status == "bad" or (days.status == "ok" and len(days.days) != 1):
        return NewValue("bad")
    if not value.dates and not whole and _FESTIVAL_RE.search(text):
        return NewValue("bad")
    clock_status, new_clock = _read_clock(value, reader)
    if clock_status == "bad":
        return NewValue("bad")
    if clock_status == "none" and value.dayparts:  # 「改到明天下午」 for something at 10:00, or at no time at all
        if not clock or not _in_dayparts(frozenset(value.dayparts), "", clock):
            return NewValue("bad")
    new_day = None
    if days.status == "ok":
        chosen = next(iter(days.days))
        ahead = (chosen - reader.today).days
        no_year = not any(m["ymd"] for _s, _e, m, _w in _date_tokens(written))
        if ahead < 0:
            return NewValue("past")
        if ahead > MAX_DAYS_AHEAD or (no_year and ahead > MAX_DAYS_WITHOUT_YEAR):
            return NewValue("far")
        new_day = chosen.isoformat()
    if new_day is None and new_clock is None:
        name = _new_title(parts, title, reader)
        return NewValue("ok", title=name) if name else NewValue("none")
    if (new_day or day) < now.date().isoformat():
        return NewValue("past")
    at = new_clock or clock
    if at and datetime.fromisoformat(f"{new_day or day}T{at}").replace(tzinfo=now.tzinfo) < now:
        return NewValue("past")
    return NewValue("ok", new_day, new_clock)
