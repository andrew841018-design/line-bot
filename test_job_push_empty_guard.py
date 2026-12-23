"""2026-12-22 背景推播遇到被擋成空字的文字時不送（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md Bug 1 第 4 點）。

送出前檢查擋下後回空字；以前這四支照樣組 TextMessage(text="") 送給 LINE（會被拒收）。
事後審查 BP16（2026-12-23）：改用一句真的會被擋的合成句走到底，不再把檢查換成回空字的替身。
"""

# privacy-safe-fixture（合成例句）

from __future__ import annotations

import importlib

import pytest

import line_push_client

# 模型文字來源會被「未查證的現況資料」擋下的合成句
BLOCKED_TEXT = "最新官方統計約 3 萬人"


@pytest.mark.parametrize("source", ["feedback_push", "process_feedback", "weekly_review", "process_pending_media"])
def test_the_synthetic_sentence_is_really_blocked_for_these_jobs(source):
    """前提：這句在四支 job 的來源下真的被擋成空字（不然下面的測試測不到東西）。"""
    assert line_push_client.validate_push_text(BLOCKED_TEXT, source=source) == ""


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
    monkeypatch.setattr(module, "ApiClient", _Boom)
    monkeypatch.setattr(module, "line_configuration", lambda *_a, **_k: object())
    getattr(module, function_name)("Csyntheticgroup0003", BLOCKED_TEXT, *extra_args)


def test_pending_media_treats_a_blocked_reply_as_handled(monkeypatch):
    """被擋＝已處理（plan 第 1 輪 N6）：回 True 讓這筆清掉，不呼叫 LINE。"""
    import line_token_refresh
    from jobs import process_pending_media

    monkeypatch.setattr(line_token_refresh, "get_line_token", lambda: "synthetic-token")
    from linebot.v3 import messaging

    opened: list = []

    class _Recorder:
        def __init__(self, *_a, **_k):
            opened.append(1)
            raise AssertionError("LINE must not be called for an empty text")

    monkeypatch.setattr(messaging, "ApiClient", _Recorder)
    assert process_pending_media._send_to_group("Csyntheticgroup0003", BLOCKED_TEXT) is True
    assert opened == []  # the job swallows exceptions, so check the call itself
