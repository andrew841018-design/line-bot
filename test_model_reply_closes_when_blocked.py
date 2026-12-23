"""修完再審第 1 輪 N3（2026-12-23）：媒體、檔案、語音的模型回覆一律經 `_reply_or_close_if_blocked` 送出。

模型回覆被送出前檢查擋下、reply token 又已不在登記表（處理超過 10 分鐘、期間有新訊息登記）時，直接呼叫
`_reply` 結不了案，事件停在 processing（事後審查 BP11 原本只改了 4 處）。helper 本身的行為由
test_gemini_failure_closes_event.py 與 test_inbound_close_active_only.py 測；這裡掃 main.py，確認這幾個
函式裡把「變數」（模型產生的字）直接交給 `_reply` 的只剩日額度本機路徑那一處（計畫 B 寫明不動）。
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

HANDLERS = {
    "_handle_audio_message",
    "_media_pipeline_fallback",
    "_handle_quoted_media_description_fallback",
    "_audio_asr_fallback",
    "_handle_media_via_quote",
    "_reply_pdf_via_claude",
    "_handle_file_message",
}
# 日額度本機路徑（`_quota_exhausted()` 那段）：計畫 B 寫明行為不變。
ALLOWED_DIRECT = Counter({("_handle_file_message", "reply_text"): 1})


def _direct_variable_replies() -> Counter:
    tree = ast.parse(Path(__file__).with_name("main.py").read_text(encoding="utf-8"))
    found: Counter = Counter()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in HANDLERS:
            continue
        for call in ast.walk(node):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "_reply"):
                continue
            if len(call.args) >= 2 and isinstance(call.args[1], ast.Name):
                found[(node.name, call.args[1].id)] += 1
    return found


def test_every_handler_is_still_in_main():
    tree = ast.parse(Path(__file__).with_name("main.py").read_text(encoding="utf-8"))
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert HANDLERS <= names


def test_model_replies_go_through_the_close_if_blocked_helper():
    assert _direct_variable_replies() == ALLOWED_DIRECT
