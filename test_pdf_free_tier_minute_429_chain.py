"""修完再審第 1 輪 N1（2026-12-23）：免費層「每分鐘請求數」的 429 走真的 Gemini 呼叫鏈時，原生 PDF 那段
（main.py `_handle_file_message` 的 except，事後審查 BP9）根本走不到。

這種 429 的訊息含 free_tier_requests：`gemini_client.chat` 把它當日額度、換 lite 模型再讀一次 PDF；lite 也 429
時 `_gemini_llm_chat` 把它當日額度、打開整天的閘門、走備援鏈（另一個額度的 Gemini 最後一層），不會往上丟。
所以 PDF 不會改送 Claude。這裡把現況釘住：要讓這種 429 也改送 Claude，得改共用的 `_gemini_llm_chat`／
`gemini_client.chat`（GP2 A9 待辦），不在計畫 B 範圍。

對照：每分鐘 token 數的 429（訊息沒有 free_tier_requests）會丟到那段，文字 PDF 改送 Claude（下面第二支，從
`_handle_file_message` 跑到底）。

只換掉最底層的 Gemini 用戶端（沿用 test_gemini_last_tier 的 FakeGemini）；PDF、回覆都是合成的。
"""

from __future__ import annotations

import fitz
import pytest
from google.genai import errors
from google.genai import types as gtypes

import main
from test_gemini_last_tier import LITE, MAIN, TIER, resp, tier  # noqa: F401  （tier 是 fixture）

ANSWER = "這份合成季報的重點：總共 3 項。"


def _free_tier_minute_429() -> errors.ClientError:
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
                "details": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}],
            }
        },
    )


def _pdf_parts() -> list:
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Synthetic quarterly report: total 3 items")
    data = doc.tobytes()
    doc.close()
    return [
        gtypes.Part.from_bytes(data=data, mime_type="application/pdf"),
        "使用者傳了一個檔案：synthetic.pdf。請分析其內容並回應。",
    ]


@pytest.fixture
def gate(monkeypatch):
    monkeypatch.setattr(main, "_quota_exhausted_until_ts", 0.0)
    opened: list = []
    original = main._mark_quota_exhausted

    def mark(*args, **kwargs):
        opened.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(main, "_mark_quota_exhausted", mark)
    return opened


def test_free_tier_minute_429_never_escapes_to_the_pdf_branch(tier, gate):  # noqa: F811
    error = _free_tier_minute_429()
    assert main._is_quota_error(error) is True  # 前提：會被當成日額度的那一種
    assert "PerDay" not in str(error)
    fake = tier(
        chat={MAIN: error, LITE: error, TIER: resp(ANSWER)},
        generate={MAIN: error, LITE: error, TIER: resp(ANSWER)},
    )

    reply = main._gemini_llm_chat(_pdf_parts(), [], [], [])  # 不丟例外：原生 PDF 那段的 except 走不到

    assert reply == ANSWER  # 由另一個額度的 Gemini（最後一層）讀 PDF 回答
    tried = fake.created + fake.generated
    assert MAIN in tried and LITE in tried  # gemini_client 先換 lite 再試一次
    assert gate == [1]  # 整天的閘門被打開（舊行為，GP2 A9）


# ── 對照：每分鐘 token 數的 429 會丟到原生 PDF 那段，文字 PDF 改送 Claude（Andrew 12/22「文字 PDF 走 Claude」）──

from test_gemini_failure_closes_event import GROUP, _event, _pdf_bytes, harness  # noqa: E402,F401

_ORIGINAL_GEMINI_LLM_CHAT = main._gemini_llm_chat


def _tokens_per_minute_429() -> errors.ClientError:
    return errors.ClientError(
        429,
        {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Resource has been exhausted (e.g. check quota).",
                "details": [{"quotaId": "GenerateContentInputTokensPerModelPerMinute-FreeTier"}],
            }
        },
    )


def test_tokens_per_minute_429_reaches_the_pdf_branch_and_goes_to_claude(harness, tier, gate):  # noqa: F811
    import claude_client

    error = _tokens_per_minute_429()
    assert main._is_quota_error(error) is False
    monkeypatch = harness.monkeypatch
    monkeypatch.setattr(main, "_gemini_llm_chat", _ORIGINAL_GEMINI_LLM_CHAT)  # harness 換掉了，這裡要真的那支
    claude_inputs: list = []

    def fake_claude(user_input, context, facts, persona_notes=None):
        if not isinstance(user_input, str):
            return None  # Claude 那條路不收 PDF 原檔，交給 Gemini
        claude_inputs.append(user_input)
        return ANSWER

    monkeypatch.setattr(claude_client, "chat", fake_claude)
    fake = tier(chat={MAIN: error}, generate={MAIN: error})
    monkeypatch.setattr(main, "_download_content", lambda _mid: _pdf_bytes("Synthetic quarterly report: total 3 items"))
    monkeypatch.setattr(main, "_quota_exhausted", lambda: False)

    main._handle_file_message(_event("MSGPDFCHAIN1"), GROUP)

    assert fake.created + fake.generated == [MAIN]  # Gemini 只試一次，沒換 lite
    assert gate == []  # 沒打開整天的閘門
    assert len(claude_inputs) == 1 and "Synthetic quarterly report" in claude_inputs[0]
    assert harness.calls["reply"] == [ANSWER]
