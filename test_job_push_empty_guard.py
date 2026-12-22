"""2026-12-22 背景推播遇到被擋成空字的文字時不送（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md Bug 1 第 4 點）。

送出前檢查擋下後回空字；以前這四支照樣組 TextMessage(text="") 送給 LINE（會被拒收）。
"""

from __future__ import annotations

import importlib

import pytest


class _Boom:
    def __init__(self, *_a, **_k):
        raise AssertionError("LINE must not be called for an empty text")


@pytest.mark.parametrize(
    "module_name, function_name, extra_args",
    [
        ("feedback_push", "_push", ()),
        ("process_feedback", "_push", ()),
        ("weekly_review", "_push_to_line", ()),
    ],
)
def test_job_does_not_push_an_empty_text(monkeypatch, module_name, function_name, extra_args):
    module = importlib.import_module(module_name)
    monkeypatch.setattr(module, "validate_push_text", lambda *_a, **_k: "")
    monkeypatch.setattr(module, "ApiClient", _Boom)
    monkeypatch.setattr(module, "line_configuration", lambda *_a, **_k: object())
    getattr(module, function_name)("Csyntheticgroup0003", "合成的推播內容", *extra_args)


def test_pending_media_treats_a_blocked_reply_as_handled(monkeypatch):
    """被擋＝已處理（plan 第 1 輪 N6）：回 True 讓這筆清掉，不呼叫 LINE。"""
    import line_push_client
    import line_token_refresh
    from jobs import process_pending_media

    monkeypatch.setattr(line_token_refresh, "get_line_token", lambda: "synthetic-token")
    monkeypatch.setattr(line_push_client, "validate_push_text", lambda *_a, **_k: "")
    from linebot.v3 import messaging

    opened: list = []

    class _Recorder:
        def __init__(self, *_a, **_k):
            opened.append(1)
            raise AssertionError("LINE must not be called for an empty text")

    monkeypatch.setattr(messaging, "ApiClient", _Recorder)
    assert process_pending_media._send_to_group("Csyntheticgroup0003", "合成的回覆") is True
    assert opened == []  # the job swallows exceptions, so check the call itself
