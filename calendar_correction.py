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
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Mapping, Optional, Sequence

MAX_DAYS_AHEAD = 400  # the reach of the event search: further away it could never be corrected again (D11)
MAX_DAYS_WITHOUT_YEAR = 365  # D8

MARKER_RE = re.compile(r"更正|修正|校正|改成|改為|改到|改在|改至")  # the same words as main's gate
_RESTART_MARKERS = {"更正", "修正", "校正"}  # 「剛剛打錯了，更正：羽球是…」
_RENAME_MARKERS = {"更正", "修正", "校正", "改成", "改為"}

KIN = (
    "爸爸", "媽媽", "哥哥", "姊姊", "姐姐", "弟弟", "妹妹", "阿公", "阿嬤", "阿媽",
    "爺爺", "奶奶", "外公", "外婆", "老公", "老婆", "老爸", "老媽", "爸", "媽",
)
EVERYONE = ("全家人", "全家", "大家", "所有人", "我們")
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
    "原本", "原定", "原來", "本來", "關於", "那就", "對了", "好的", "收到", "直接", "幫忙", "謝謝", "咪寶",
    "從", "把", "將", "請", "那", "先", "的", "了", "喔", "哦", "啊", "欸", "嘿", "嗨", "好",
)
_TAIL = (
    "的時間", "的日期", "打來說", "通知說", "說", "已經", "還是", "一下", "幫我", "時間", "日期", "就", "先", "也", "再", "還", "更", "修", "變",
    "要", "想", "的", "了", "喔", "哦", "啦", "吧", "啊", "欸", "從",
)
# 「我」 as the one who edits, not whose event it is
_ACTOR_ME_RE = re.compile(r"(?:請|麻煩你?)?幫我(?!們)|我(?:已經|先|剛剛|剛才)?(?:把|將)|我(?:先|剛剛|剛才|打錯|說錯|講錯|寫錯)")
_SYNONYMS = (
    (re.compile(r"看牙醫|看牙齒|看牙|牙醫|洗牙"), "〔牙〕"),
    (re.compile(r"打羽毛球|打羽球|羽毛球|羽球|打球"), "〔球〕"),
)

_ZH = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_WD = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_WK = r"(?:週|周|星期|禮拜)"
_DATE_RE = re.compile(
    r"(?P<ymd>(?<!\d)(?P<y>\d{4})\s*[-/.年]\s*(?P<ym>\d{1,2})\s*[-/.月]\s*(?P<yd>\d{1,2})(?!\d)\s*[日號]?)"
    r"|(?P<md>(?<![\d/.\-])(?P<m>\d{1,2})\s*(?:/|月)\s*(?P<d>\d{1,2})(?![\d/])\s*[日號]?)"
    r"|(?P<odd>早一點|晚一點|早點|晚點|改天|到時|下次|明後天|每天"
    rf"|(?:每|隔)個?{_WK}[一二三四五六日天]?"
    rf"|(?:\d+|[一二兩三四五六七八九十]+)個?{_WK}(?!年)(?:以後|之後|後|前)?"
    r"|(?:下下個?|下個?|上個?|這個|本)月(?:底|初|中)?|月底|月初|月中|年底|年初|明年|後年|去年|今年"
    r"|[一二三四五六七八九十]{1,3}月(?:份|底|初|中|[一二三四五六七八九十]{1,3}[日號]?)?|(?<!\d)\d{1,2}月(?:份|底|初|中)?"
    r"|(?<![\d樓])\d{1,2}[號日](?!場|館|樓|出口|線|桌|室|房|門|車|碼|遊|游)|[一二三四五六七八九十]{1,3}號(?!場|館|樓|出口|線|桌|室|房|門|車|碼))"
    r"|(?P<past>大前天|前天|昨天|(?:\d+|[一二兩三四五六七八九十]{1,3})\s*天前"
    rf"|上上?個?{_WK}(?:[一二三四五六日天末])?)"
    r"|(?P<rel>大後天|後天|明天|明日|今天|今日|(?P<after>\d+|[一二兩三四五六七八九十]{1,3})\s*天(?:以後|之後|後))"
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
_ROOM_AFTER_RE = re.compile(r"\s*(?:樓|室|教室|大樓|號|館|棟|巷|弄|路|線|元|塊|人|桌)")

_NOT_A_NAME_RE = re.compile(
    r"取消|停辦|暫停|延期|延後|提前|提早|改期|順延|線上|視訊|遠端|外帶|外送|在家|下次|改天|不|沒|別家|免|未定|待定|再說|算了"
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


def _int(raw: str) -> int:
    if raw.isdigit():
        return int(raw)
    if "十" in raw:
        left, _, right = raw.partition("十")
        return (_ZH.get(left, 1) if left else 1) * 10 + (_ZH.get(right, 0) if right else 0)
    return _ZH.get(raw, 0)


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
            ahead = _int(m["after"]) if m["after"] else {"今": 0, "明": 1, "後": 2, "大": 3}[word[0]]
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
    cut = _DAYPART_RE.sub(" ", reader.clock_re.sub(" ", text))
    return cut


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
    return Parts(mode, phrase, days, people, new_text, rename_text, stop)


def cuts(text: str, reader: Reader) -> list[Parts]:
    """The ways to read the message, best first (at most two)."""
    s = nfkc(text)
    markers = list(MARKER_RE.finditer(s))
    if not markers:
        return []
    first, last = markers[0], markers[-1]
    prefix, tail = s[: first.start()], s[first.end():]
    rename = s[last.end():] if last[0] in _RENAME_MARKERS else None

    def after_marker() -> Parts:
        before = reader.people(norm(prefix))
        cut = MARKER_RE.search(tail)
        verb = re.search(r"[是為]", tail[1:])  # 「更正為1600」 starts with its own 為
        at = min((m.start() + n, m.end() + n, m[0]) for m, n in ((cut, 0), (verb, 1)) if m) if cut or verb else None
        if at is None:
            parts = _parts("whole", tail, tail, None, reader, prefix)
        else:
            may_rename = at[2] in _RENAME_MARKERS or at[2] in "是為"
            parts = _parts("tail", tail[: at[0]], tail[at[1]:], tail[at[1]:] if may_rename else None, reader, prefix)
        if before.family or before.others or _says_me(prefix):  # who is talking, or whose it is: not to be guessed (D10)
            return Parts(parts.mode, parts.phrase, parts.days, parts.people, parts.new_text, None, "person")
        return parts

    head = _parts("head", prefix, tail, rename, reader)
    if len(head.phrase) < 2:
        return [after_marker()]
    out = [head]
    if first[0] in _RESTART_MARKERS and re.search(r"[是為]", tail[1:]) or first[0] in _RESTART_MARKERS and MARKER_RE.search(tail):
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


def fits_person(parts: Parts, whose: People, same_name: bool, reader: Reader) -> bool:
    said = parts.people
    if said.others and not said.others & whose.others:
        return False
    if said.family:
        if whose.family:
            return bool(said.family & whose.family)
        return not whose.others and not whose.everyone and same_name
    if said.everyone:
        return whose.everyone or not whose.family
    # nobody named, only part of the title, and it is somebody else's (D6)
    return not whose.family or same_name or reader.speaker in whose.family


def pick(parts: Parts, rows: Sequence[Mapping], reader: Reader, *, title, participants, day, same=None) -> Found:
    """The rows the description fits.  ``title``／``participants``／``day`` read one row; ``same(core, phrase)`` is the
    word test (a title that contains the phrase, unless the caller is stricter)."""
    same = same or (lambda whole, phrase: phrase in whole)
    named = [(row, core(title(row), reader)) for row in rows]
    named = [(row, whole) for row, whole in named if same(whole, parts.phrase)]
    if not named:
        return Found(why="no_candidate")
    if parts.days.status == "ok":
        named = [(row, whole) for row, whole in named if day(row) in parts.days.days]
        if not named:
            return Found(why="date")
    kept = []
    for row, whole in named:
        whose = title_people(title(row), participants(row), reader)
        if fits_person(parts, whose, whole == parts.phrase, reader):
            kept.append((row, whose))
    if not kept:
        return Found(why="person")
    if len(kept) > 1 and parts.people.family:
        theirs = [(row, whose) for row, whose in kept if whose.family & parts.people.family]
        kept = theirs or kept
    return Found(rows=tuple(row for row, _whose in kept))


_LIGHT_START_RE = re.compile(r"^(?:記得|要|去|到|參加|出席|一起|帶|陪|拿|看|上|做|的)+")


def same_task(whole: str, phrase: str) -> bool:
    """A plain reminder is a sentence, not a title: 「午餐後吃藥」 is not 「午餐」."""
    return whole == phrase or _LIGHT_START_RE.sub("", whole) == phrase or whole == _LIGHT_START_RE.sub("", phrase)


# ── what it becomes ──────────────────────────────────────────────────────────


def _read_clock(text: str, reader: Reader) -> tuple[str, Optional[str]]:
    """(none | ok | bad, HH:MM).  Two different times are bad unless they are one range."""
    spans = []
    for m in reader.clock_re.finditer(text):
        token = m[0].strip()
        if _ROOM_AFTER_RE.match(text, m.end()):
            continue
        if re.fullmatch(r"\d{3}", token):
            continue  # 「改在101」: three bare digits are a room
        spans.append((m.start(), m.end(), token))
    if not spans:
        return "none", None
    read = [reader.parse_clock(token) for _s, _e, token in spans]
    if read[0] is None:
        return "bad", None
    if len(spans) > 1 and any(value != read[0] for value in read[1:]):
        gap = text[spans[0][1]: spans[1][0]]
        if len(spans) != 2 or not _RANGE_GAP_RE.fullmatch(gap):
            return "bad", None
    return "ok", read[0]


def _new_title(parts: Parts, title: str, reader: Reader) -> Optional[str]:
    if parts.rename_text is None:
        return None
    name = re.sub(r"^[\s為成是::,，]+", "", parts.rename_text)
    name = re.sub(r"[\s。.!！~～]+$", "", name).strip()
    if not 2 <= len(name) <= 20 or name in _FIELD_WORDS or _NOT_A_NAME_RE.search(name) or re.search(r"[\d\x00-\x1f]", name):
        return None
    if _date_tokens(name) or _DAYPART_RE.search(name) or _FESTIVAL_RE.search(name) or reader.clock_re.search(name):
        return None
    people = reader.people(name)
    if people.words or "我" in name or MARKER_RE.search(name) or re.search(r"[,，;；。\n]", name):
        return None
    if parts.phrase != core(title, reader) or name in title:
        return None
    return "".join(dict.fromkeys(reader.people(nfkc(title)).words)) + name


def new_value(parts: Parts, *, title: str, day: str, clock: Optional[str], reader: Reader, now: datetime) -> NewValue:
    """The new day, time or name; anything in it that cannot be read leaves the whole thing alone."""
    text = parts.new_text
    whole = parts.mode == "whole"  # one stretch both describes and changes: its day says which one
    days = Days("none") if whole else read_days(text, reader, event_day=day)
    if days.status == "past":
        return NewValue("past")
    if days.status == "bad" or (days.status == "ok" and len(days.days) != 1) or (not whole and _FESTIVAL_RE.search(text)):
        return NewValue("bad")
    timed = _cut_dates(text)
    clock_status, new_clock = _read_clock(timed, reader)
    if clock_status == "bad":
        return NewValue("bad")
    part = _DAYPART_RE.search(timed)
    if clock_status == "none" and part and clock:  # 「改到明天下午」 for something at 10:00
        low, high = _DAYPARTS[part[0]]
        if not low <= int(clock[:2]) < high:
            return NewValue("bad")
    new_day = None
    if days.status == "ok":
        chosen = next(iter(days.days))
        ahead = (chosen - reader.today).days
        no_year = not any(m["ymd"] for _s, _e, m, _w in _date_tokens(text))
        if ahead < 0:
            return NewValue("past")
        if ahead > MAX_DAYS_AHEAD or (no_year and ahead > MAX_DAYS_WITHOUT_YEAR):
            return NewValue("far")
        new_day = chosen.isoformat()
    if new_day is None and new_clock is None:
        name = _new_title(parts, title, reader)
        return NewValue("ok", title=name) if name else NewValue("none")
    at = new_clock or clock
    if at and datetime.fromisoformat(f"{new_day or day}T{at}").replace(tzinfo=now.tzinfo) < now:
        return NewValue("past")
    return NewValue("ok", new_day, new_clock)
