"""Does a message look like a forwarded scam or phishing notice? (2026-11-20)

Detection (``looks_like_scam_notice``): a message counts when all three groups are present:

- TROUBLE: an account or payment problem, or bait (gift cards, prizes, refunds, an undeliverable parcel);
- ACTION: a push to contact someone or open a link;
- TONE: an official notice voice (您的…, 我們偵測到, a 【…】 header at the start of a sentence).

Family members write about bank trouble too ("明天下午三點打給銀行客服問扣款失敗的事"); the tone
group is what keeps those out.  So it does not count words inside a link, a header a family member
writes (a plain label such as 【溫馨提醒】【提醒事項】【叮嚀】, or one about the family such as
【家族旅遊】【小舅】, with no sender or topic word in it), and in a message with a family address before
您 ("媽，您的信用卡被盜用了…", "阿嬤，跟您說，您的…") no 您… voice at all; a header, 親愛的用戶,
我們偵測到 and "your" still count there.  Real notices (an overdue bill with a payment link) look the
same and are caught as well: that cost was accepted (Andrew 2026-11-20, "只擋詐騙樣式").  Every word
added to these lists needs a counterexample test in test_reminder_scam_guard.py.

The caller in reminder_intent catches any error: "not a scam".
"""

from __future__ import annotations

import functools
import re
import unicodedata

# Zero-width, bidi and filler characters survive NFKC; a notice can hide 聯​絡客​服 behind them.
_INVISIBLE_RE = re.compile(
    r"[­͏ᅟᅠ᠎​-‏‪-‮⁠-⁩ㅤ﻿ﾠ]"
)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)

TROUBLE_RE = re.compile(
    r"(?:帳戶|帳號|(?<![a-z])ID(?![a-z])|信用卡|金融卡|提款卡|健保卡|門號).{0,8}"
    r"(?:異常|鎖定|停用|凍結|盜用|受限|暫停|停權|註銷)"
    r"|(?:付款資訊|付款方式).{0,6}(?:過期|失效)"
    r"|(?:購買|交易|付款|扣款|登入|訂單).{0,6}(?:失敗|異常|未成功|錯誤)"
    r"|未成功的?購買|異常的?(?:購買|登入)|可疑的?(?:登入|交易)"
    r"|禮品卡|gift\s*card|點數卡|遊戲點數"
    r"|包裹.{0,10}無法(?:投遞|配送)|地址不完整"
    r"|逾期未繳|已逾期|逾期將|欠費|罰鍰|中獎|領獎|退款|退稅"
    r"|解除(?:分期|設定|自動扣款)|重複(?:扣款|訂購|下單)"
    r"|(?:account|apple\s*id|card|payment|package|parcel).{0,30}"
    r"(?:locked|suspended|unusual|failed|declined|on hold|undeliverable|could not be delivered)",
    re.IGNORECASE,
)

ACTION_RE = re.compile(
    r"(?:聯絡|聯繫|致電|撥打|來電|請洽).{0,12}(?:客服|支援|服務中心|專線|專員|\d{2,4}-?\d{3,4}-?\d{3,4})"
    r"|客服中心|支援中心|客服專線"
    r"|(?:點擊|點選|點此|點).{0,4}(?:連結|網址)"
    r"|https?://|www\."
    # no \b: 「至reurl.cc/…」 has no word boundary between a CJK character and a Latin letter
    r"|(?:bit\.ly|reurl\.cc|tinyurl\.com|lihi\d?\.cc|ppt\.cc|pse\.is|is\.gd|goo\.gl|cutt\.ly|rb\.gy)/"
    r"|請(?:盡速|儘速|立即|於.{0,16}?前)?(?:至.{0,30}?)?(?:登入|驗證|更新|確認|填寫|提供)"
    r"|回覆此簡訊|加\s?(?:入)?\s?LINE"
    r"|\b(?:verify|log\s*in|update|click|contact\s+(?:customer\s+)?(?:service|support))\b",
    re.IGNORECASE,
)

# How a family member addresses an elder.  A 您 that follows one, a few separators or words like
# 跟／陪／幫／帶／說 or 大人 apart (「媽，您…」「阿嬤，跟您說，您的…」「母親大人，您的…」「外公～～～您的…」),
# is the family member's, not a notice's (post review r2 seat 1 C4, r3 seat 1 C3).  Read after NFKC,
# where 「，」 is 「,」, 「～」 is 「~」 and 「…」 is 「...」.
_KIN = (
    r"(?:爸爸|媽媽|阿公|阿嬤|阿媽|奶奶|爺爺|外婆|外公|阿姨|叔叔|伯伯|姑姑|舅舅|公公|婆婆|岳父|岳母|阿伯"
    r"|伯父|伯母|嬸嬸|姑丈|姨丈|乾爹|乾媽|父親|母親|爹地|媽咪|小舅|大伯|舅媽|爸|媽)"
)
_KIN_GAP = r"(?:[\s,~!:。、.跟陪幫帶說給讓替向和與對請]|大人|您)"
_KIN_YOU_RE = re.compile(rf"(?<!提醒)(?<!提醒我)(?<!提醒我 )(?<!告訴)(?<!告訴我)(?<!通知)(?<!叫我)(?<!幫我){_KIN}{_KIN_GAP}{{0,10}}您")
# A header a family member writes is no official voice (Andrew 11/20: 【】 family notes are not scams):
# - a plain label, the whole header (「溫馨提醒」「重要通知」「提醒大家」…; post review r2 seat 1 C3);
# - a label or family word, and no sender or topic word (「提醒事項」「叮嚀」「行事曆」「小舅」「家族旅遊」;
#   r3 seat 1 C3).  A header that names who sends it or why (【郵局通知】【欠費通知】) still counts.
# Media placeholders main writes (main.py _MEDIA_PLACEHOLDERS) are not headers either.
_HEADER_LABEL = (
    r"(?:(?:溫馨|重要|緊急|特別|小|最新|友善)?"
    r"(?:提醒|通知|公告|注意|注意事項|事項|備忘錄?|待辦|分享|轉貼|轉發|轉知|提醒事項|待辦事項|叮嚀|備註|行事曆)(?:一下|大家)?"
    r"|重要|緊急|請注意)[!！]?"
)
_HEADER_FAMILY_WORD = (
    r"(?:爸|媽|阿公|阿嬤|阿媽|奶奶|爺爺|外婆|外公|(?<!大)哥(?!大)|姊|姐|弟|妹|家人|家族|家庭|全家(?!便利|超商|取貨)|老公|老婆|阿姨|叔叔"
    r"|伯|姑|舅|嬸|兒子|女兒|孫|媳婦|女婿|父母|父親|母親|長輩|親戚|聚餐|聚會|旅遊|行程|生日)"
)
_HEADER_SENDER_WORD = (
    r"(?:銀行|郵局|郵政|中心|電信|公司|服務|官方|系統|客服|支援|政府|醫院|診所|法院|警察|派出所|署|局"
    r"|台電|自來水|健保|監理|國稅|稅務|帳戶|帳號|帳單|欠費|繳費|電費|水費|瓦斯|停電|停水|包裹|物流|快遞"
    r"|訂單|交易|付款|中獎|退稅|退款|罰單|罰鍰|安全|驗證|會員|點數|禮品卡|信用卡)"
)


def _header(open_: str, close: str) -> str:
    body = rf"[^{close}]"
    family = rf"(?={body}{{0,16}}{_HEADER_FAMILY_WORD})(?!{body}{{0,16}}{_HEADER_SENDER_WORD}){body}{{0,16}}{close}"
    media = rf"(?!(?:圖片|影片|音訊|貼圖|照片|檔案){close})" if close == r"\]" else ""
    return rf"{open_}{media}(?!{_HEADER_LABEL}{close})(?!{family}){body}{{2,16}}{close}"


_HEADER = "(?:" + _header("【", "】") + "|" + _header(r"\[", r"\]") + ")"
# The 您… voice is also how a family member talks to an elder, so a message with a family address
# before 您 anywhere reads none of it (post review r2, seat 1 C4); the other voices always count.
_YOU_VOICE = (
    r"您(?:的|已|於|在|有|購買|訂購|申請|使用|近期|目前|所|帳|訂|好[,，。:]?\s?(?:您|我們|本))"
    r"|(?:我們|系統)已?發現您"
)
_OTHER_VOICE = (
    r"貴戶|親愛的(?:用戶|客戶|會員)"
    r"|(?:我們|系統|本公司)已?偵測到?|本公司已?發現"
    r"|為了?(?:保護|保障).{0,10}(?:帳戶|權益|安全)"
    r"|\byour\b|\bdear\s+(?:customer|user|member)\b"
)
_SENTENCE_HEADER = rf"(?:^|[。!?])\s?{_HEADER}"
TONE_RE = re.compile(rf"{_YOU_VOICE}|{_OTHER_VOICE}|{_SENTENCE_HEADER}", re.IGNORECASE)
_KIN_TONE_RE = re.compile(rf"{_OTHER_VOICE}|{_SENTENCE_HEADER}", re.IGNORECASE)

_GROUPS = (("trouble", TROUBLE_RE), ("action", ACTION_RE))

_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
# Phone numbers, with any of these between the digits (after NFKC): a space, 「.」, a hyphen or a dash.
_SEP = r"[\s.\-‐‑‒–—―−]"
# A time range (「1130-1200」「930 1030」) is no local number: both halves read as HHMM.
_TIME_RANGE = rf"(?:[01]?\d|2[0-3])[0-5]\d{_SEP}(?:[01]\d|2[0-3])[0-5]\d(?!\d)"
# No number starts right after a digit, 「/」, 「:」 or 「.」: 「12/01 1130-1200」 is a date and a time range.
_PHONE_RE = re.compile(
    rf"(?<![\d/:.])\d{{2,4}}{_SEP}?\d{{3,4}}{_SEP}?\d{{3,4}}"  # 02-0000-0000, 02.2720.8889, 0900000000
    r"|09\d{8}"
    rf"|(?:\+886{_SEP}?\d{{1,3}}|(?<![\d/:.])\(?0\d{{1,3}}\)?){_SEP}?\d{{3,4}}{_SEP}?\d{{3,4}}"  # (02)…, +886 …
    rf"|(?<![\d/:.])(?!{_TIME_RANGE})\d{{3,4}}{_SEP}\d{{4}}(?!\d)"  # 2720-8889, 412 8888 (no area code)
)
# A link, with or without http/www (a bare 「xxx-tw.top」 or 「reurl.cc/AbCd」 too).  No \b before it:
# a CJK character and a Latin letter have no word boundary between them.
_LINK_RE = re.compile(
    r"(?:https?://|www\.)\S+|(?<![a-z0-9.-])(?:[a-z0-9-]+\.)+[a-z]{2,24}(?![a-z0-9-])",
    re.IGNORECASE,
)


def normalize(text: object) -> str:
    """NFKC, invisible characters out, line breaks as 「。」, one space between words."""
    raw = unicodedata.normalize("NFKC", str(text or ""))
    raw = _INVISIBLE_RE.sub("", raw)
    raw = re.sub(r"[\r\n]+", "。", raw)
    raw = _CONTROL_RE.sub(" ", raw)
    return re.sub(r"\s+", " ", raw).strip()


def voice_view(normalized: str) -> str:
    """The text the tone group reads: every 您 of a family address and every link blanked, same length."""
    view = _KIN_YOU_RE.sub(lambda m: m.group(0).replace("您", "◇"), normalized)
    return _URL_RE.sub(lambda m: " " * len(m.group(0)), view)


def signals(text: object) -> str:
    """The groups present, in a fixed order, comma-joined (for tests and mutation checks)."""
    source = normalize(text)
    found = [name for name, pattern in _GROUPS if pattern.search(source)]
    if _KIN_YOU_RE.search(source):
        hit = _KIN_TONE_RE.search(voice_view(source)) or any(
            re.search(_YOU_VOICE, voice_view(normalize(line)))
            and (_PHONE_RE.search(normalize(line)) or _LINK_RE.search(normalize(line)))
            for line in _LINE_BREAK_RE.split(str(text or ""))
        )
    else:
        hit = TONE_RE.search(voice_view(source))
    if hit:
        found.append("tone")
    return ",".join(found)


@functools.lru_cache(maxsize=16)
def _looks_like(text: str) -> bool:
    return signals(text) == "trouble,action,tone"


def looks_like_scam_notice(text: object) -> bool:
    """True when all three groups are present.

    Remembered per text: should_reject asks again for every date of one long message (r3 seat 2 I1).
    """
    if isinstance(text, str):
        return _looks_like(text)
    return signals(text) == "trouble,action,tone"
