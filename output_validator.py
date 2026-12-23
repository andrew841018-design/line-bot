"""Local outbound factual-safety checks before text reaches LINE.

This module is intentionally deterministic and network-free.  It is the last
gate before delivery, not a replacement for source-aware answer generation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from zoneinfo import ZoneInfo

import reply_policy


_TW = ZoneInfo("Asia/Taipei")


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    text: str
    reason: str = ""


# 2026-12-22（ops/state/line_bot_reply_fixes_20261220）：這三條擋下時不再送「這則回覆在送出前被擋下…」，
# 和其他規則一樣不送字（送出端各自結案或略過）。家人自己寫、由程式照模板組出的文字不套這三條，見
# FAMILY_TEXT_SOURCES。
_STALE_TIME_SAFE_TEXT = ""

_INTERNAL_SOURCE_SAFE_TEXT = ""

_UNVERIFIED_CURRENT_DATA_SAFE_TEXT = ""

# 送出前檢查的來源分兩類（2026-12-22，計畫 B；改這兩份清單＝改信任邊界，要同時改
# test_family_text_outbound.py 的清單與白名單，並送審查）：
# - FAMILY_TEXT_SOURCES：程式的模板把群組裡家人講的事組成提醒、回條、行事曆清單送出（提醒事項由模型從群組訊息
#   抽取，行事曆與待辦由家人建立），不是模型對外的事實宣稱。「最新資料」「完整資料」「移民管理局」＋日期這類字
#   常出現在家人的提醒裡，套「未查證的現況資料」等三條規則只會把提醒擋掉。接受的風險：群組裡轉傳的內容（例如
#   轉傳的公告）被抽成提醒時，這三條不會擋它。其餘規則（內部推理外洩、空殼回覆…）照擋。
# - MODEL_TEXT_SOURCES：模型回覆、或內容可能含模型文字的路徑，三條規則照跑。
FAMILY_TEXT_SOURCES = frozenset(
    {
        "reminder_push",
        "reminder_push_piggyback_mentions",
        "reminder_confirmation_mentions",
        "event_reminder",
        "event_reminder_sdk",
        "calendar_query",
        "calendar_query_mentions",
        "todo",
        "anniversary",
        # `_reply` 收到 line_mentions.AllowsMemberMention（回條格式器組出的字，契約上不包模型回覆）時用這個
        "reply_receipt",
    }
)

MODEL_TEXT_SOURCES = frozenset(
    {
        # 預設值（呼叫端沒寫 source 時）
        "reply",
        "bot_memory",
        "line_push_client",
        "push_messages",
        "push",
        "text_message_with_mentions",
        # 模型回覆與待送佇列
        "reply_mentions",
        "reply_piggyback_mentions",
        "reply_push_fallback_mentions",
        "pending_push",
        "pending_push_mentions",
        "pending_peek",
        "legacy_pending_piggyback",
        "legacy_pending_image_piggyback",
        "legacy_pending_file_piggyback",
        "one_shot_reply",
        "process_pending_media",
        "feedback_push",
        "process_feedback",
        "weekly_review",
        # 運動提醒：被擋就整則丟掉（main._exercise_nudge_message），照一般回覆的規則檢查
        "exercise_nudge",
    }
)

# 健康推播（parent_health.<kind>）在 parent_health._push_group 自己先用一般規則檢查過；這裡照模型文字處理，
# 行為和改動前相同。
_MODEL_TEXT_SOURCE_PREFIXES = ("parent_health.",)


def is_family_text_source(source: str | None) -> bool:
    return str(source or "") in FAMILY_TEXT_SOURCES


def source_is_classified(source: str | None) -> bool:
    value = str(source or "")
    if value in FAMILY_TEXT_SOURCES or value in MODEL_TEXT_SOURCES:
        return True
    return any(value.startswith(prefix) for prefix in _MODEL_TEXT_SOURCE_PREFIXES)


_YOUTUBE_LINK_FAILURE_SAFE_TEXT = ""

_LOW_VALUE_REPLY_SAFE_TEXT = ""

_INTERNAL_TRACE_SAFE_TEXT = ""

_CURRENT_YEAR_CLAIM_PATTERNS = (
    re.compile(
        r"(?:現在|目前|當前|今天)[，,、\s]*(?:日期|時間|年份)?[，,、\s]*(?:是|為|=)\s*(20\d{2})\s*年?"
    ),
    re.compile(
        r"(?:現在|目前|當前|今天)[^\n。！？!?]{0,20}(20\d{2})[-/年][0-1]?\d(?:[-/月][0-3]?\d日?)?"
    ),
    re.compile(r"(?:現在|目前|當前)[^\n。！？!?]{0,10}已經是\s*(20\d{2})\s*年?"),
    re.compile(r"今年[^\n。！？!?]{0,8}(?:是|為|=)?\s*(20\d{2})\s*年?"),
    re.compile(r"\b(?:current year|today is|it is)\s*(20\d{2})\b", re.IGNORECASE),
)

_INTERNAL_SOURCE_RE = re.compile(
    r"(?:"
    r"(?:我的|我|咪寶|模型|系統|內部|本機)(?:資料庫|知識|訓練資料|資料集)[^\n。！？!?]{0,24}"
    r"(?:只到|截至|截止|更新到|停留在|最新到)"
    r"|(?:模型|系統|我的|咪寶)[^\n。！？!?]{0,8}知識截止"
    r"|knowledge\s+cutoff|training\s+data"
    r")",
    re.IGNORECASE,
)

_HIGH_RISK_CURRENT_DATA_RE = re.compile(
    r"(?:最新(?:公布|發布|資料|數據|統計)|官方(?:統計|數據|資料)|完整數據|完整資料|統計資料|國家移民管理局|移民管理局)"
)

_NUMERIC_FACT_RE = re.compile(
    r"(?:20\d{2}|[0-9０-９][0-9０-９,，.％%萬億千百百萬年月日人件筆元美元台幣新台幣]*|[一二三四五六七八九十百千萬億]+(?:人|件|筆|元|美元|台幣|新台幣|％|%))"
)

_VERIFICATION_HINT_RE = re.compile(
    r"(?:"
    r"https?://|www\.|"
    r"(?:資料|統計|數據)?(?:發布|公布)日期[:：]|"
    r"(?:資料|統計|數據)?截至[:：]?\s*20\d{2}|"
    r"資料日期[:：]\s*20\d{2}|"
    r"retrieved\s+20\d{2}|accessed\s+20\d{2}"
    r")",
    re.IGNORECASE,
)

_YOUTUBE_CONTEXT_RE = re.compile(
    r"(?:youtube|youtu\.be|shorts|直播|影片|連結|網址|網頁)", re.IGNORECASE,
)
_YOUTUBE_LINK_FAILURE_RE = re.compile(
    r"(?:"
    r"直接點擊|點擊觀看|自己點|自行點|請點擊連結|請打開原連結|請到\s*YouTube\s*查看|"
    r"點不開|打不開|看不了|連結壞了|"
    r"未提供預覽內容|"
    r"需透過連結本身才能得知|"
    r"無法解析(?:此)?直播|"
    r"無法(?:讀取|取得)[^\n。！？!?]{0,12}(?:YouTube|影片|直播|內容)|"
    r"(?:僅包含|只有|只能提供)\s*YouTube\s*的?一般網域資訊|"
    r"只能提供一般資訊|"
    r"無法像人類一樣觀看|"
    r"不能判斷這個直播|"
    r"提供更多關鍵字|請提供影片標題"
    r")",
    re.IGNORECASE,
)

_LINK_NONANSWER_RE = re.compile(
    r"(?:連結|網址|網頁|影片|內容)[^。！？!?\n]{0,18}(?:讀不到|抓不到|沒有取得|沒有.*具體內容)|"
    r"(?:無法|不能|沒辦法)[^。！？!?\n]{0,30}(?:根據|判斷|確認)[^。！？!?\n]{0,35}(?:連結|影片|主張|問題)|"
    r"(?:只有|僅有|僅包含|只能提供)[^。！？!?\n]{0,40}(?:一般資訊|網域資訊|平台資訊)|"
    r"(?:請|可嘗試|(?:如果|若)(?:您|你)?方便)[^。！？!?\n]{0,18}(?:提供|補充|補貼)[^。！？!?\n]{0,24}(?:標題|描述|截圖|關鍵字)|"
    r"(?:只取得|只拿到)[^。！？!?\n]{0,20}(?:metadata|標題|描述)|"
    r"(?:未取得|沒有取得|讀不到|抓不到)[^。！？!?\n]{0,15}(?:字幕|逐字稿|內容)|"
    r"連結解析流程沒有正確啟動|請重新貼一次連結|我會盡力協助查找|"
    r"(?:我會|我可以|我能)[^。！？!?\n]{0,45}(?:重新抓取|協助查找)|"
    r"^(?:直播|影片)內容隨時變動$|^具體涵蓋的主題、發布者及時效性$|"
    r"^若(?:您|你)是想查詢特定主題的(?:直播|影片)內容$|"
    r"^(?:請)?(?:稍後|晚點)(?:再試|重試)|^才能判斷$|"
    r"(?:這|此|該)[^。！？!?\n]{0,10}(?:是|為)[^。！？!?\n]{0,30}(?:youtube|shorts|短影音)[^。！？!?\n]{0,12}(?:連結|網址)",
    re.IGNORECASE,
)
# 2026-09-26「由於沒有取得影片的字幕…，無法判斷其具體論述…」: once the reply
# itself says the subtitles are missing, a subject-less "cannot judge" clause
# is the bot describing its missing material, not an evaluation.
_MISSING_TRANSCRIPT_RE = re.compile(
    r"(?:沒有|沒|未能?|無法)(?:取得|拿到|抓到|讀到|看到)?[^。！？!?\n，,]{0,12}(?:字幕|逐字稿)"
    r"|只(?:看得到|看到|拿到|取得)[^。！？!?\n，,]{0,8}(?:標題|描述)"
)
# The whole clause is only that status (「由於沒有取得影片的字幕或逐字稿」);
# 「這支影片沒有字幕會讓聽障者難以理解口白」 says something more.
_MISSING_TRANSCRIPT_STATUS_RE = re.compile(
    r"(?:由於|因為|因)?(?:目前|暫時)?(?:這支|這個|這則|該|此)?(?:影片|短片|連結|直播)?(?:目前|暫時)?"
    r"(?:沒有|沒|未能?|無法)(?:取得|拿到|抓到|讀到|看到)?(?:這支|該)?(?:影片)?的?"
    r"(?:字幕|逐字稿)(?:或(?:字幕|逐字稿))?(?:內容)?"
    r"|(?:目前)?只(?:看得到|看到|拿到|取得)(?:這支|該)?(?:影片)?的?(?:標題|描述)"
    r"(?:(?:和|與|、|及)(?:頻道|描述|標題))?(?:資訊|資料)?"
)
_SELF_CANNOT_ASSESS_RE = re.compile(
    r"^(?:由於|因此|所以|因而|也|進而)?(?:我|咪寶)?(?:暫時|目前)?(?:無法|不能|沒辦法)(?:進一步)?"
    r"(?:判斷|核實|確認|查證|證實|評估)"
)
# Next to that status, advice (「…所以建議先核對原始公告」) or a stated reason the
# claim is wrong (「無法判斷真假因為標題數字與官方統計不符」) is still an answer —
# a keyword inside what could not be judged (「無法判斷影片中的數據…」) is not,
# nor is asking the user to supply, repost or open the link themselves.
_FRAGMENT_ADVICE_RE = re.compile(
    r"建議|應該|應先|最好|記得|避免|小心|要注意|可以先|請先|先(?:比對|核對|查證|確認)"
)
_FRAGMENT_REASON_RE = re.compile(
    r"(?:因為|由於|原因是)[^。！？!?；;，,\n]*(?:不符|錯|誤|過時|不實|假)"
)
_FRAGMENT_DEFLECTION_RE = re.compile(
    r"提供|補充|補貼|重貼|重新貼|稍後|晚點|點擊|點開|自己點|自行點|自己看|自行觀看"
)


def _explained_after_colon(fragment: str) -> bool:
    """「無法判斷完整論述是否正確：標題把年利率誤寫成月利率」 gives the evidence."""
    parts = re.split(r"[：:]", fragment, maxsplit=1)
    if len(parts) < 2:
        return False
    rest = parts[1].strip()
    return (
        len(re.sub(r"[^\w]", "", rest)) >= 6
        and not _MISSING_TRANSCRIPT_STATUS_RE.fullmatch(rest)
        and not _SELF_CANNOT_ASSESS_RE.search(rest)
        and not _FRAGMENT_DEFLECTION_RE.search(rest)
    )
_LINK_TROUBLESHOOT_RE = re.compile(
    r"(?:設為私人|獲邀帳號|權限設定|地區限制|DNS|HTTP\s*[45]\d\d|"
    r"清除[^。！？!?\n]{0,8}快取|更新[^。！？!?\n]{0,8}瀏覽器|"
    r"(?:設定|新增|建立)[^。！？!?\n]{0,20}提醒|提醒時間)", re.IGNORECASE,
)


def is_link_failure_nonanswer(text: str) -> bool:
    """Reject status/deflection-only replies, retaining useful answer clauses."""
    if not _YOUTUBE_CONTEXT_RE.search(text or ""):
        return False
    # Echoed URLs or a source footer cannot rescue an otherwise empty answer.
    body = re.sub(r"https?://[^\s，。]+", "", text, flags=re.IGNORECASE)
    fragments = re.split(r"[。！？!?；;，,\n]+|但是?|不過|然而", body)
    missing_transcript = bool(_MISSING_TRANSCRIPT_RE.search(body))
    rejected = False
    for fragment in fragments:
        fragment = fragment.strip(" \t*#-，,:：")
        if not fragment or re.fullmatch(
            r"(?:來源|出處)(?:[:：]\s*(?:YouTube(?:\s*Shorts)?))?|"
            r"抱歉|很抱歉|不好意思|謝謝您的理解|因此|所以|如果方便|希望這有幫助", fragment,
            re.IGNORECASE,
        ):
            continue
        if _LINK_TROUBLESHOOT_RE.search(fragment):
            return False
        if missing_transcript:
            if _MISSING_TRANSCRIPT_STATUS_RE.fullmatch(fragment):
                rejected = True
                continue
            advice = bool(_FRAGMENT_ADVICE_RE.search(fragment)) and not _FRAGMENT_DEFLECTION_RE.search(fragment)
            if _SELF_CANNOT_ASSESS_RE.search(fragment):
                if advice or _FRAGMENT_REASON_RE.search(fragment) or _explained_after_colon(fragment):
                    return False
                rejected = True
                continue
            if advice and not _YOUTUBE_LINK_FAILURE_RE.search(fragment):
                return False
        if not (_YOUTUBE_LINK_FAILURE_RE.search(fragment) or _LINK_NONANSWER_RE.search(fragment)):
            return False
        rejected = True
    return rejected

_CHECKIN_COMMITMENT_RE = re.compile(
    r"(?:我|我們|大家)\s*"
    r"(?:一定會|會)?\s*"
    r"(?:好好|記得|準時|確實|乖乖|按時|去)?\s*"
    r"(?:打卡|簽到|報到)"
)
_ACK_PREFIX_RE = re.compile(
    r"^\s*(?:好(?:喔|哦|啊|啦)?|好的|收到|了解|知道了|ok|OK|沒問題|放心)"
    r"[，,、。！!\s]*"
)
_USEFUL_CHECKIN_CONTEXT_RE = re.compile(
    r"(?:已設定|設定提醒|⏰\s*提醒|提醒[（(:：]|將於|預計|建議|地點|入口|期限|截至|"
    r"資料|規定|規則|需要|前完成|後補|時間[:：]|日期[:：]|20\d{2}[-/年])"
)
_LOW_VALUE_HELPLESS_RE = re.compile(
    r"(?:"
    r"有一定道理(?:，|,)?但需要進一步查證|"
    r"需要進一步查證(?:和|與)?具體分析|"
    r"需要(?:多方面|更多資訊|更完整資訊|綜合)考量|"
    r"需要更多資訊才能判斷|"
    r"保持健康的生活方式|"
    r"均衡飲食[、，,](?:並)?適度運動|"
    r"尋求專業(?:醫師|人士|協助)|"
    r"諮詢專業(?:醫師|人士|意見)|"
    r"視情況而定|"
    r"因人而異"
    r")"
)
_CONCRETE_HELP_RE = re.compile(
    r"(?:"
    r"https?://|www\.|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?:/\S*)?|"
    r"20\d{2}|[0-9０-９]{1,3}(?:[:：][0-9０-９]{2}|[/.-][0-9０-９]|[%％]|"
    r"\s*(?:元|萬|億|人|件|筆|次|天|小時|分鐘|公里|km|KM))|"
    r"第[一二三四五六七八九十百]+[點項]|"
    r"(?:來源|出處|依據|資料日期|截至|發布日期)[:：]|"
    r"(?:已設定|設定提醒|提醒[:：]|預約編號|驗證碼|接送網址)|"
    r"(?:第一步|第二步|第三步|步驟|先.+再|先.+最後|做法[:：]|處理方式[:：])|"
    r"(?:打給|聯絡|申請|取消|改期|上傳|截圖|保存|不要入金|停止交易)"
    r")",
    re.IGNORECASE,
)
_INTERNAL_TRACE_RE = re.compile(
    r"(?:"
    r"^\s*(?:\[\[?\s*)?(?:思考|推理|內心獨白|草稿|系統思考)(?:\s*\]?\])?\s*(?:[:：]|$)"
    r"|^\s*\[\[?\s*分析\s*\]?\]\s*[:：]?"
    r"|^\s*(?:reasoning|thought|analysis)\s*(?:[:：]|$)"
    r"|^\s*<\s*(?:thinking|analysis|reasoning)\s*>"
    r"|^\s*```(?:thinking|analysis|reasoning)"
    r"|使用者貼了一個|判斷問題類型|處理連結內容|遵循規則|執行 concise_search|^\s*回覆結構\s*[:：]"
    r"|^\s*(?:思緒|內部判斷|判斷結果)\s*[:：]"
    r"|^\s*[（(]?(?:保持沉默|靜默)[）)。.!！\s]*$|(?:不產生(?:實際)?回覆|這則訊息不需要回覆)|(?:我|咪寶|助手|助理|bot)(?:應該|應|會|決定|選擇)?(?:保持沉默|靜默|不回覆)|(?:因此|所以)[，,\s]*(?:應該|應)?保持沉默|^\s*(?:決定|選擇)(?:不回覆|不回應)|(?:這|此)[^。！？!?\n]{0,24}(?:訊息|閒聊)[^。！？!?\n]{0,12}(?:不用|不必|無需|不需)(?:回覆|回應)"
    r"|The user (?:posted|shared|sent)|I need to determine|response structure"
    r")",
    re.IGNORECASE | re.MULTILINE,
)


def _fold_width_digits(text: str) -> str:
    return text.translate(str.maketrans("０１２３４５６７８９", "0123456789"))


def _runtime_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(tz=_TW)
    if now.tzinfo is None:
        return now.replace(tzinfo=_TW)
    return now.astimezone(_TW)


def _stale_current_year_reason(text: str, *, now: datetime) -> str:
    current_year = now.year
    folded = _fold_width_digits(text)
    for pattern in _CURRENT_YEAR_CLAIM_PATTERNS:
        for match in pattern.finditer(folded):
            try:
                claimed_year = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if claimed_year != current_year:
                return f"stale_current_year:{claimed_year}!={current_year}"
    return ""


# 2026-12-22（計畫 B v2 Bug 1 第 3 點）：「沒有附官方資料」是說沒有，不是宣稱有。命中詞前面緊接著
# 「沒有／沒／未＋附、附上、提供、找到、查到、看到、引用」或「查不到／找不到」，中間可夾一兩個「任何、相關、
# 最新、具體、可靠的」，才算否定。
_NEGATION_TAIL_RE = re.compile(
    r"(?:(?:沒有|沒|未)(?:附上|附|提供|找到|查到|看到|引用)|查不到|找不到)"
    r"(?:任何|相關|最新|具體|可靠的){0,2}$"
)
# 否定詞前面是這些就不算否定：有沒有、是不是、並非沒有、不是沒有。
_NEGATION_CANCELLERS = ("有", "是", "非", "不")
# 同一子句裡、否定詞前面任何位置出現這些反問或雙重否定的詞，也不算否定（plan 第 1 輪 R5：「難道沒有查到官方
# 統計？去年就有 3 萬人」「誰說沒有找到官方統計，3 萬人」）。清單補不完，剩下的照擋（寧可多擋）。
_RHETORICAL_RE = re.compile(
    r"難道|誰說|豈|絕非|不可能|怎麼會|怎會|哪有|並不是|並非|不是|不會|有沒有|是不是|有無"
)
_QUESTION_END = ("？", "?")
# 「沒有附官方資料或最新統計」：第二個命中詞和前一個否定的命中詞只隔一個並列詞時，沿用前一個否定。
_COORDINATOR_RE = re.compile(r"^(?:或是|或者|或|和|與|及|、)$")
# 子句的邊界（同一子句在命中詞後面還有數字主張，就不算單純說沒有）。
_CLAUSE_BOUNDARY_RE = re.compile(r"[，,。！？!?；;\n]")


def _clause_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """The clause around text[start:end]: from after the previous boundary to the next boundary."""
    clause_start = 0
    for boundary in _CLAUSE_BOUNDARY_RE.finditer(text, 0, start):
        clause_start = boundary.end()
    next_boundary = _CLAUSE_BOUNDARY_RE.search(text, end)
    clause_end = next_boundary.start() if next_boundary else len(text)
    return clause_start, clause_end


# 事後審查 BP2（2026-12-23）：否定成立後，命中詞到子句尾只能剩「並列詞＋並列的命中詞」（「沒有附官方資料或
# 最新統計」）。還有別的字就不算單純說沒有：「我沒看到官方統計有變，仍是 3 萬人」否定的是「變了沒」，整句其實
# 在說官方統計是 3 萬人；句尾「嗎／呢」的反問（「你是說沒有查到官方統計嗎」）也在這裡被排除。
_COORDINATED_HITS_ONLY_RE = re.compile(
    r"^(?:\s*(?:或是|或者|或|和|與|及|、)\s*(?:" + _HIGH_RISK_CURRENT_DATA_RE.pattern + r"))*\s*$"
)
# 轉折詞開頭的子句（「…，但目前大約有 3 萬人」）：和否定的那個子句相鄰、又含數字時，數字是在說現況，不算單純說沒有。
# 只收這幾個詞（「只說」不是轉折）。
_CONTRAST_OPENER_RE = re.compile(r"^\s*(?:但是|但|不過|可是|然而|只是)")


# 只有轉折詞、沒有別的字的子句（「…，不過，目前大約有 3 萬人」的「不過」）。
_BARE_CONTRAST_RE = re.compile(r"^\s*(?:但是|但|不過|可是|然而|只是)\s*$")


def _clause_after(text: str, clause_end: int) -> tuple[int, int] | None:
    """The first non-empty clause after the boundary at text[clause_end] (None at the end of the text).

    修完再審第 1 輪 N2（2026-12-23）：「。」後面緊接換行時，兩個邊界字中間是空子句；跳過空子句才看得到下一句。
    """
    position = clause_end
    while position < len(text):
        next_start, next_end = _clause_bounds(text, position + 1, position + 1)
        if text[next_start:next_end].strip():
            return next_start, next_end
        position = next_end
    return None


def _clause_before(text: str, clause_start: int) -> tuple[int, int] | None:
    """The first non-empty clause before the boundary at text[clause_start - 1] (None at the start of the text)."""
    position = clause_start
    while position > 0:
        previous_start, previous_end = _clause_bounds(text, position - 1, position - 1)
        if text[previous_start:previous_end].strip():
            return previous_start, previous_end
        position = previous_start
    return None


def _only_says_there_is_none(folded: str, hit: re.Match, clause_start: int, clause_end: int) -> bool:
    """A negated hit (「沒有查到官方統計」) that is really just saying there is none (事後審查 BP2)."""
    if not _COORDINATED_HITS_ONLY_RE.match(folded[hit.end():clause_end]):
        return False  # 同一子句在命中詞後面還有述語或數字主張
    if folded[clause_end:clause_end + 1] in _QUESTION_END:
        return False  # 「沒有查到官方統計？」是反問，不是說沒有
    if _NUMERIC_FACT_RE.search(folded[clause_start:hit.start()]):
        return False  # 同一子句、命中詞前面已經有數字主張
    # 轉折詞連著否定的子句（自己開頭、或前後緊鄰的非空子句開頭）：轉折那一側整段文字裡有數字，就是在說現況。
    # 修完再審第 1 輪 N2（2026-12-23）：原本只看緊鄰的一個子句，「。\n」中間的空子句、自成一個子句的「不過」
    # 都會讓數字落在看的範圍外而放行；改成看轉折那一側剩下的整段（寧可多擋，和 80c41aa 一致）。
    clause = folded[clause_start:clause_end]
    previous = _clause_before(folded, clause_start)
    contrast_before = _CONTRAST_OPENER_RE.match(clause) is not None
    if previous is not None and _BARE_CONTRAST_RE.match(folded[previous[0]:previous[1]]):
        contrast_before = True  # 「目前大約 3 萬人申請，不過，我沒有查到最新官方統計」
    if contrast_before and _NUMERIC_FACT_RE.search(folded[:clause_start]):
        return False  # 「目前大約 3 萬人申請，但我沒有查到最新官方統計」
    following = _clause_after(folded, clause_end)
    if following is not None and _CONTRAST_OPENER_RE.match(folded[following[0]:following[1]]):
        if _NUMERIC_FACT_RE.search(folded[following[0]:]):
            return False  # 「我沒有查到最新官方統計，但目前大約有 3 萬人申請」
    return True


def _claims_current_or_official_data(folded: str) -> bool:
    """True when at least one 「最新資料／官方統計…」 in the text is not just saying there is none."""
    previous_negated_end: int | None = None
    for hit in _HIGH_RISK_CURRENT_DATA_RE.finditer(folded):
        clause_start, clause_end = _clause_bounds(folded, hit.start(), hit.end())
        prefix = folded[clause_start:hit.start()]
        negated = False
        tail = _NEGATION_TAIL_RE.search(prefix)
        if tail is not None:
            before_negation = prefix[: tail.start()]
            negated = not before_negation.endswith(_NEGATION_CANCELLERS) and not _RHETORICAL_RE.search(
                before_negation
            )
        elif previous_negated_end is not None and previous_negated_end >= clause_start:
            between = folded[previous_negated_end:hit.start()].strip()
            negated = bool(_COORDINATOR_RE.match(between))
        if negated:
            negated = _only_says_there_is_none(folded, hit, clause_start, clause_end)
        if not negated:
            return True
        previous_negated_end = hit.end()
    return False


def _high_risk_current_data_without_verification(text: str) -> bool:
    folded = _fold_width_digits(text)
    return (
        _claims_current_or_official_data(folded)
        and bool(_NUMERIC_FACT_RE.search(folded))
        and not bool(_VERIFICATION_HINT_RE.search(folded))
    )


def _youtube_link_failure_without_context(text: str) -> bool:
    return is_link_failure_nonanswer(_fold_width_digits(text))


def _low_value_checkin_commitment_reply(text: str) -> bool:
    folded = _fold_width_digits(text)
    compact = re.sub(r"\s+", "", folded)
    if not compact:
        return False
    if _USEFUL_CHECKIN_CONTEXT_RE.search(folded):
        return False
    if not _CHECKIN_COMMITMENT_RE.search(folded):
        return False
    return bool(_ACK_PREFIX_RE.match(folded)) or len(compact) <= 36


def _low_value_helpless_reply(text: str) -> bool:
    folded = _fold_width_digits(text)
    compact = re.sub(r"\s+", "", folded)
    if not compact:
        return False
    if not _LOW_VALUE_HELPLESS_RE.search(folded):
        return False
    if _CONCRETE_HELP_RE.search(folded):
        return False
    return len(compact) <= 220


def _internal_trace_reply(text: str) -> bool:
    head = (text or "").lstrip()[:2500]
    if not head:
        return False
    if _INTERNAL_TRACE_RE.search(head):
        return True
    strong_markers = (
        "我需要判斷使用者",
        "I need to determine",
        "The user posted",
        "The user shared",
        "The user sent",
    )
    if any(marker.lower() in head.lower() for marker in strong_markers):
        return True
    markers = (
        "我應該先",
        "我會嘗試",
        "如果搜尋",
        "第一句判斷句",
        "規則 6",
        "Google 搜尋該連結",
        "concise_search",
    )
    return sum(1 for marker in markers if marker in head) >= 2


def validate_outbound_text(
    text: str, *, now: datetime | None = None, family_text: bool = False
) -> ValidationResult:
    """Validate a LINE-bound text message.

    The validator blocks only patterns that are highly likely to be harmful or
    noisy: stale runtime-year assertions, model/database cutoff claims, latest
    or official-statistics claims without a verifiable source hint, YouTube
    deflection text, short bot-as-human check-in commitments, and generic
    filler that does not add concrete help.  It does not attempt to prove every
    fact in arbitrary prose.

    ``family_text``: the text is something the family wrote, put together by a template (see
    FAMILY_TEXT_SOURCES).  The stale-year, internal-source and unverified-current-data rules are model
    claims checks and do not apply to it; every other rule does.

    回傳的 ``text`` 只有兩種：通過時是原文，擋下時是空字（2026-12-22 起固定句都改成 ""；2026-12-23 事後審查
    BP14 補記）。呼叫端「擋下後被改了字」的分支（例如 `safe_text != text` 降級成純文字）現在只剩空字這一種
    情況，留著無害；不要再讓擋下時回一段替代文字，那些地方會把它當成可以送的字。
    """
    original = text or ""
    if not original.strip():
        return ValidationResult(ok=True, text=original)

    # A printed placeholder such as 「（輸出空字串）」 is never a reply (2026-10-04).
    if reply_policy.is_printed_placeholder(original):
        return ValidationResult(ok=False, text="", reason="empty_output_marker")

    runtime = _runtime_now(now)
    if _internal_trace_reply(original):
        return ValidationResult(
            ok=False,
            text=_INTERNAL_TRACE_SAFE_TEXT,
            reason="internal_trace_leak",
        )

    if _youtube_link_failure_without_context(original):
        return ValidationResult(ok=False, text="", reason="youtube_link_failure")

    reason = "" if family_text else _stale_current_year_reason(original, now=runtime)
    if reason:
        return ValidationResult(ok=False, text=_STALE_TIME_SAFE_TEXT, reason=reason)

    if not family_text and _INTERNAL_SOURCE_RE.search(_fold_width_digits(original)):
        return ValidationResult(
            ok=False,
            text=_INTERNAL_SOURCE_SAFE_TEXT,
            reason="internal_source_claim",
        )

    if _low_value_checkin_commitment_reply(original):
        return ValidationResult(
            ok=False,
            text=_LOW_VALUE_REPLY_SAFE_TEXT,
            reason="low_value_checkin_commitment",
        )

    if _low_value_helpless_reply(original):
        return ValidationResult(
            ok=False,
            text=_LOW_VALUE_REPLY_SAFE_TEXT,
            reason="low_value_helpless_reply",
        )

    if not family_text and _high_risk_current_data_without_verification(original):
        return ValidationResult(
            ok=False,
            text=_UNVERIFIED_CURRENT_DATA_SAFE_TEXT,
            reason="unverified_current_or_official_data",
        )

    return ValidationResult(ok=True, text=original)
