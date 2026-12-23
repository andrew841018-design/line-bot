"""2026-12-22「說沒有官方資料」不算宣稱官方資料（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md Bug 1 第 3 點）。

否定只在命中詞前面緊接「沒有／沒／未＋附、附上、提供、找到、查到、看到、引用」或「查不到／找不到」時成立，
中間可夾「任何、相關、最新、具體、可靠的」；前面是「有」「是」「並非」「不是」時不算；同一子句在命中詞後面
還有數字主張就不放行；「或、和、與、及、、」並列時沿用前一個否定。
事後審查 BP2（2026-12-23）收緊：命中詞到子句尾只能剩並列詞與並列的命中詞；同一子句命中詞前面有數字、
否定的子句和含數字的相鄰子句用「但／不過／可是／然而／只是」轉折時，也不算否定。

應擋與應放的例句來自四席事前審查（全是合成的）。
"""

from __future__ import annotations

import pytest

import output_validator


SHOULD_PASS = (
    "沒有附上任何官方資料，約 3 成",
    "沒有附任何官方資料，約 3 成",
    "文章沒有附任何最新官方數據，約 3 成",
    "查不到官方統計，約 3 成",
    "找不到官方統計，大約 2 成的人這樣說",
    "沒有附官方資料或最新統計，約 3 成",
    "原文沒有提供官方數據，只說大約 5 萬人到場",
    "我沒找到相關官方統計，網友估計 3 萬人",
)

SHOULD_BLOCK = (
    "有沒有官方統計？有，去年 3 萬人",
    "有沒有官方統計？有，全台 3 萬人",
    "你問有沒有官方資料？有，共 3 萬人",
    "是不是官方資料？是，全台約 3 萬人",
    "並非官方統計有誤，實際是 3 萬人",
    "這並非沒有官方統計，去年是 3 萬人",
    "這不是沒有官方統計，官方說約 3 萬人",
    "不是官方資料沒寫，是 3 萬人",
    "有無官方統計？有，3 萬人",
    "現在沒有官方統計的 3 萬人那麼多",
    "沒有最新公布的 3 萬人那麼高",
    "我沒看到官方統計低於 3 萬人",
    "沒有附官方資料，但官方統計有 3 萬人",
    "官方統計有 3 萬人",
    # plan 第 1 輪 R5：反問與雙重否定
    "難道沒有查到官方統計？去年就有 3 萬人",
    "誰說沒有找到官方統計，去年 3 萬人",
    "絕非沒有查到官方統計，總數是 3 萬人",
    "不可能沒找到官方統計，去年 3 萬人",
    # 事後審查 BP2（2026-12-23）：命中詞後面同一子句還有述語（否定的是「變了沒」，不是「有沒有資料」）
    "我沒看到官方統計有變，仍是 3 萬人",
    "沒有查到最新統計更新，所以 2025 年還是 3 萬人",
    "目前沒有看到官方統計推翻，去年移民 3 萬人",
    # 轉折詞後面、或命中詞前面已經有數字主張
    "我沒有查到最新官方統計，但目前大約有 3 萬人申請",
    "目前大約 3 萬人申請，但我沒有查到最新官方統計",
    # 句尾「嗎／呢」的反問
    "你是說沒有查到官方統計嗎，去年就有 3 萬人",
    # 修完再審第 1 輪 N2（2026-12-23）：「。」後面接換行（中間是空子句）、轉折詞自成一個子句
    "我沒有查到最新官方統計。\n但目前大約有 3 萬人申請",
    "我沒有查到最新官方統計，不過，目前大約有 3 萬人申請",
    "目前大約 3 萬人申請。\n但我沒有查到最新官方統計",
    "目前大約 3 萬人申請，不過，我沒有查到最新官方統計",
    "我沒有查到最新官方統計。\n但\n目前大約有 3 萬人申請",
    "我沒有查到最新官方統計，但目前，大約有 3 萬人申請",
)


@pytest.mark.parametrize("text", SHOULD_PASS)
def test_saying_there_is_no_official_data_is_not_a_claim(text):
    result = output_validator.validate_outbound_text(text)
    assert result.ok, result.reason
    assert result.text == text


@pytest.mark.parametrize("text", SHOULD_BLOCK)
def test_a_real_claim_is_still_blocked(text):
    result = output_validator.validate_outbound_text(text)
    assert not result.ok
    assert result.reason == "unverified_current_or_official_data"
    assert result.text == ""


def test_a_source_hint_still_lets_a_real_claim_through():
    text = "官方統計有 3 萬人（資料日期：2026-11-30）"
    assert output_validator.validate_outbound_text(text).ok
