"""2026-12-22 Gemini 失敗時事件要結案（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md Bug 2、400 外漏）。

- PDF 遇到分鐘級 429：文字 PDF 改送 Claude（不再打 Gemini），Claude 沒回就不回、結案；掃描 PDF 不回、結案，
  不做圖片分析（Andrew 12/22 選「文字 PDF 走 Claude」）。
- 日額度用完的 PDF 路徑行為不變（特徵測試：改動前就會過）。
- 文字檔、引用影音遇到 Gemini 錯誤而沒有字可回時結案，不停在 processing。
- 400 不再把錯誤原文送進群組。
- 判斷「是不是 429」看錯誤碼，不在整段文字裡找數字。

檔案內容、回覆都是合成的。
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest


GROUP = "Csyntheticgroup0001"
TOKEN = "synthetic-reply-token"


def _pdf_bytes(text: str | None) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    if text:
        page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _event(message_id: str, file_name: str = "synthetic.pdf"):
    return SimpleNamespace(
        reply_token=TOKEN,
        message=SimpleNamespace(id=message_id, file_name=file_name),
        source=SimpleNamespace(group_id=GROUP, user_id="Usynthetic", type="group"),
    )


def _minute_429():
    from google.genai import errors

    return errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "message": "Quota exceeded for metric generate_content requests per minute",
                "status": "RESOURCE_EXHAUSTED",
                "details": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}],
            }
        },
    )


def _daily_429():
    from google.genai import errors

    return errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "message": "Quota exceeded",
                "status": "RESOURCE_EXHAUSTED",
                "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
            }
        },
    )


def _bad_request_400():
    from google.genai import errors

    return errors.ClientError(
        400,
        {"error": {"code": 400, "message": "Request contains an invalid argument: synthetic-internal-detail", "status": "INVALID_ARGUMENT"}},
    )


@pytest.fixture
def harness(monkeypatch):
    import claude_client
    import main

    calls: dict = {"reply": [], "closed": [], "claude": [], "analyze_image": [], "gemini_again": 0, "stored": []}

    def fake_reply(token, text, **kwargs):
        calls["reply"].append(text)
        return True

    def fake_close(group_id, message_ids):
        calls["closed"].append((group_id, list(message_ids)))
        return len(message_ids)

    def fake_claude(user_input, context, facts, persona_notes=None):
        calls["claude"].append(user_input)
        return calls.get("claude_answer")

    def no_more_gemini(*_a, **_k):
        calls["gemini_again"] += 1
        raise AssertionError("Gemini must not be called again after its 429")

    monkeypatch.setattr(main, "_reply", fake_reply)
    monkeypatch.setattr(main.memory, "mark_inbound_events_completed_no_reply", fake_close)
    # 2026-12-23（事後審查 BP1）：補結案只結還在處理中的列，走的是 active 版
    monkeypatch.setattr(main.memory, "mark_active_inbound_events_completed_no_reply", fake_close)
    monkeypatch.setattr(main.memory, "get_context", lambda *_a, **_k: [])
    monkeypatch.setattr(main.memory, "top_facts", lambda *_a, **_k: [])
    monkeypatch.setattr(main.memory, "append_turn", lambda *_a, **_k: None)
    monkeypatch.setattr(
        main.memory, "log_raw_message_meta", lambda *_a, **kw: calls["stored"].append(kw.get("description"))
    )
    monkeypatch.setattr(main, "_get_persona_notes", lambda *_a, **_k: [])
    monkeypatch.setattr(main, "_append_bot_turn", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_maybe_extract_facts", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_thinking_indicator", lambda *_a, **_k: nullcontext())
    monkeypatch.setattr(main, "_mark_quota_exhausted", lambda *_a, **_k: None)
    monkeypatch.setattr(main, "_guard_generated_reply", lambda text, *_a, **_k: text)
    monkeypatch.setattr(main, "_gemini_llm_chat", no_more_gemini)
    monkeypatch.setattr(claude_client, "chat", fake_claude)

    import media_pipeline

    monkeypatch.setattr(
        media_pipeline, "analyze_image", lambda *a, **k: calls["analyze_image"].append(1) or "synthetic description"
    )
    return SimpleNamespace(main=main, calls=calls, monkeypatch=monkeypatch)


def _drive_pdf(harness, data: bytes, error: Exception, *, quota_exhausted: bool = False):
    main = harness.main
    harness.monkeypatch.setattr(main, "_download_content", lambda _mid: data)
    harness.monkeypatch.setattr(main, "_quota_exhausted", lambda: quota_exhausted)

    def gemini_fails(*_a, **_k):
        raise error

    harness.monkeypatch.setattr(main, "_llm_chat", gemini_fails)
    main._handle_file_message(_event("MSGPDF0001"), GROUP)


# ── PDF 分鐘級 429 ─────────────────────────────────────────────────────────────────────


def test_text_pdf_minute_429_goes_to_claude_once(harness):
    harness.calls["claude_answer"] = "這份季報的重點：總共 3 項。"
    _drive_pdf(harness, _pdf_bytes("Synthetic quarterly report: total 3 items"), _minute_429())

    calls = harness.calls
    assert len(calls["claude"]) == 1
    assert "Synthetic quarterly report" in calls["claude"][0]
    assert calls["reply"] == ["這份季報的重點：總共 3 項。"]
    assert calls["stored"] == ["這份季報的重點：總共 3 項。"]
    assert calls["gemini_again"] == 0
    assert calls["closed"] == []


@pytest.mark.parametrize("claude_answer", [None, ""])
def test_text_pdf_minute_429_without_a_claude_answer_closes_silently(harness, claude_answer):
    harness.calls["claude_answer"] = claude_answer
    _drive_pdf(harness, _pdf_bytes("Synthetic quarterly report: total 3 items"), _minute_429())

    calls = harness.calls
    assert [text for text in calls["reply"] if text and text.strip()] == []
    assert calls["closed"] == [(GROUP, ["MSGPDF0001"])]
    assert calls["gemini_again"] == 0


def test_scanned_pdf_minute_429_closes_without_image_analysis(harness):
    _drive_pdf(harness, _pdf_bytes(None), _minute_429())

    calls = harness.calls
    assert calls["claude"] == []
    assert calls["analyze_image"] == []
    assert [text for text in calls["reply"] if text and text.strip()] == []
    assert calls["closed"] == [(GROUP, ["MSGPDF0001"])]


def _free_tier_requests_per_minute_429(quota_id="GenerateRequestsPerMinutePerProjectPerModel-FreeTier"):
    """免費層「每分鐘請求數」的 429：訊息含 free_tier_requests、quotaId 是 PerMinute、沒有 PerDay（事後審查 BP9）。"""
    from google.genai import errors

    return errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": (
                    "Quota exceeded for metric: generativelanguage.googleapis.com/"
                    "generate_content_free_tier_requests, limit: 10, model: gemini-2.5-flash"
                ),
                "details": [{"quotaId": quota_id}],
            }
        },
    )


def test_a_free_tier_requests_per_minute_429_goes_to_claude_not_the_daily_gate(harness):
    """事後審查 BP9（2026-12-23）：原生 PDF 那段的判斷順序——錯誤真的丟到這裡時，先看「沒有 PerDay 而且是 429」
    → 走 Claude，不打開整天的閘門。這是單元層級（`_llm_chat` 整個換掉）；修完再審第 1 輪 N1：正式呼叫鏈上這種
    免費層 429 會先被 `gemini_client.chat`／`_gemini_llm_chat` 接走、丟不到這裡，見
    test_pdf_free_tier_minute_429_chain.py。"""
    main = harness.main
    error = _free_tier_requests_per_minute_429()
    assert main._is_quota_error(error) is True  # 前提：這就是會被誤判成日額度的那一種
    gate_opened: list = []
    harness.monkeypatch.setattr(main, "_mark_quota_exhausted", lambda *_a, **_k: gate_opened.append(1))
    harness.calls["claude_answer"] = "這份季報的重點：總共 3 項。"

    _drive_pdf(harness, _pdf_bytes("Synthetic quarterly report: total 3 items"), error)

    calls = harness.calls
    assert len(calls["claude"]) == 1
    assert calls["reply"] == ["這份季報的重點：總共 3 項。"]
    assert calls["gemini_again"] == 0
    assert gate_opened == []


def test_a_free_tier_requests_per_day_429_still_opens_the_daily_gate(harness):
    """BP9 反方向：同樣的錯誤、quotaId 換成 PerDay 時照舊打開日額度閘門、不叫 Claude（也證明 str(e) 讀得到 quotaId）。"""
    main = harness.main
    error = _free_tier_requests_per_minute_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    assert "PerDay" in str(error)
    gate_opened: list = []
    harness.monkeypatch.setattr(main, "_mark_quota_exhausted", lambda *_a, **_k: gate_opened.append(1))

    _drive_pdf(harness, _pdf_bytes("Synthetic quarterly report: total 3 items"), error)

    assert gate_opened == [1]
    assert harness.calls["claude"] == []


# ── 日額度路徑不變（特徵測試：改動前就會過） ─────────────────────────────────────────────


def test_daily_quota_from_the_gemini_call_still_sends_the_quota_message(harness):
    main = harness.main
    harness.monkeypatch.setattr(main, "_quota_exhausted_message", lambda: "SYNTHETIC-QUOTA-MESSAGE")
    _drive_pdf(harness, _pdf_bytes("Synthetic quarterly report: total 3 items"), _daily_429())

    calls = harness.calls
    assert calls["reply"] == ["SYNTHETIC-QUOTA-MESSAGE"]
    assert calls["claude"] == []


def test_daily_quota_known_up_front_keeps_the_local_pdf_path(harness):
    main = harness.main
    prompts: list = []

    def local_chain(prompt, *_a, **_k):
        prompts.append(prompt)
        return "本機看過：總共 3 項。"

    data = _pdf_bytes("Synthetic quarterly report: total 3 items")
    harness.monkeypatch.setattr(main, "_download_content", lambda _mid: data)
    harness.monkeypatch.setattr(main, "_quota_exhausted", lambda: True)
    harness.monkeypatch.setattr(main, "_llm_chat", local_chain)
    main._handle_file_message(_event("MSGPDF0002"), GROUP)

    assert len(prompts) == 1
    assert "--- PDF 內容開始 ---" in prompts[0]
    assert "Synthetic quarterly report" in prompts[0]
    assert "[檔名：synthetic.pdf]" in prompts[0]
    # 事後審查 BP19（2026-12-23）：日額度路徑照計畫不動，提示和 Claude 路徑的 `_pdf_text_prompt` 是兩份；
    # 這裡釘住兩份逐字相同，日後只改一邊就會失敗。
    assert prompts[0] == main._pdf_text_prompt(data, "synthetic.pdf")[0]
    assert harness.calls["reply"] == ["本機看過：總共 3 項。"]
    assert harness.calls["claude"] == []


# ── 文字檔：沒有字可回就結案；400 不外漏 ────────────────────────────────────────────────


@pytest.mark.parametrize("error", [_minute_429, _bad_request_400])
def test_text_file_gemini_failure_closes_without_leaking(harness, error):
    main = harness.main
    harness.monkeypatch.setattr(main, "_download_content", lambda _mid: "合成的會議紀錄：三件事".encode("utf-8"))
    harness.monkeypatch.setattr(main, "_quota_exhausted", lambda: False)

    def gemini_fails(*_a, **_k):
        raise error()

    harness.monkeypatch.setattr(main, "_llm_chat", gemini_fails)
    main._handle_file_message(_event("MSGTXT0001", file_name="synthetic.txt"), GROUP)

    calls = harness.calls
    sent = [text for text in calls["reply"] if text and text.strip()]
    assert sent == []
    assert not any("synthetic-internal-detail" in (text or "") for text in calls["reply"])
    assert calls["closed"] == [(GROUP, ["MSGTXT0001"])]


def test_friendly_error_never_carries_the_raw_400_text():
    import main

    assert main._friendly_gemini_error(_bad_request_400()) == ""


# ── 引用影音的日額度分支也要結案 ─────────────────────────────────────────────────────


def test_quoted_media_daily_quota_closes_the_event(harness):
    main = harness.main
    harness.monkeypatch.setattr(main, "_quota_exhausted", lambda: False)
    harness.monkeypatch.setattr(main, "_download_content", lambda _mid: b"\x00synthetic-audio")

    def gemini_fails(*_a, **_k):
        raise _daily_429()

    harness.monkeypatch.setattr(main, "_llm_chat", gemini_fails)
    event = _event("MSGQUOTE001")
    main._handle_media_via_quote(event, GROUP, "這段在說什麼", "MSGAUDIO001", next(
        key for key, (mime, _name) in main._MEDIA_PLACEHOLDERS.items() if mime.startswith("audio/")
    ))

    calls = harness.calls
    assert [text for text in calls["reply"] if text and text.strip()] == []
    assert calls["closed"] == [(GROUP, ["MSGQUOTE001"])]


# ── 429 的判斷 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error, expected",
    [
        (lambda: _minute_429(), True),
        (lambda: _daily_429(), True),
        (lambda: Exception("RESOURCE_EXHAUSTED"), True),
        (lambda: Exception("429 RESOURCE_EXHAUSTED. quota"), True),
        (lambda: Exception("400 INVALID_ARGUMENT. input has 142917 tokens"), False),
        (lambda: Exception("request 4291 failed: 503 UNAVAILABLE"), False),
    ],
)
def test_rate_limit_is_read_from_the_error_code(error, expected):
    import main

    assert main._is_gemini_rate_limited(error()) is expected


def test_the_daily_quota_check_is_unchanged():
    import main

    assert main._is_quota_error(_daily_429()) is True
    assert main._is_quota_error(_minute_429()) is False


# ── plan 第 1 輪 R3：Claude 的字照樣過 `_guard_generated_reply` ──────────────────────────────────────


def test_the_claude_pdf_reply_goes_through_the_reply_guard(harness):
    seen: list = []

    def guard(text, *_a, **_k):
        seen.append(text)
        return ""  # the guard finds an unbacked phone number and drops the reply

    harness.monkeypatch.setattr(harness.main, "_guard_generated_reply", guard)
    harness.calls["claude_answer"] = "我查了最新公告，報名電話 02-1234-5678"
    _drive_pdf(harness, _pdf_bytes("Synthetic event notice"), _minute_429())

    calls = harness.calls
    assert seen == ["我查了最新公告，報名電話 02-1234-5678"]
    assert [text for text in calls["reply"] if text and text.strip()] == []
    assert calls["closed"] == [(GROUP, ["MSGPDF0001"])]


# ── plan 第 1 輪 R4：有字但被 `_reply` 擋下、token 沒登記時也要結案 ─────────────────────────────────


def test_a_suppressed_failure_text_still_closes_the_event(harness):
    main = harness.main

    def suppressing_reply(token, text, **kwargs):
        harness.calls["reply"].append(text)
        delivery = kwargs.get("primary_delivery")
        if delivery is not None:
            delivery["suppressed"] = True
        return False  # the system-status filter dropped it; nothing rode along

    harness.monkeypatch.setattr(main, "_reply", suppressing_reply)
    harness.monkeypatch.setattr(main, "_quota_exhausted_message", lambda: "SYNTHETIC-QUOTA-MESSAGE")
    _drive_pdf(harness, _pdf_bytes("Synthetic quarterly report"), _daily_429())

    assert harness.calls["reply"] == ["SYNTHETIC-QUOTA-MESSAGE"]
    assert harness.calls["closed"] == [(GROUP, ["MSGPDF0001"])]
