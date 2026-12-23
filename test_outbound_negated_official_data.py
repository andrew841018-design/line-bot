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
    # 修完再審第 2 輪 R2-1（2026-12-23）：轉折詞和否定的子句中間夾別的子句（80c41aa 擋、2cb88f3 放行）
    "目前大約 3 萬人申請，但很抱歉，我沒有查到最新官方統計",
    "目前大約 3 萬人申請。\n不過很可惜，我沒有查到最新官方統計",
    "目前大約 3 萬人申請，但老實說，我沒有查到最新官方統計",
    "目前大約 3 萬人申請，但是呢，我沒有查到最新官方統計",
    "去年大約 3 萬人申請，可是今年的部分，我沒有查到最新官方統計",
    "我沒有查到最新官方統計，真的很抱歉，不過目前大約有 3 萬人申請",
    "我沒有查到最新官方統計，抱歉。\n但目前大約有 3 萬人申請",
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


# ── 修完再審第 2 輪 R2-1（2026-12-23，Andrew 選「同一段內就擋」）：組合差異測試 ─────────────────────────
# 否定的子句所在的段落（空一行分段）裡，只要有轉折詞開頭的子句、而轉折那一側有數字，就不算單純說沒有。
# 擋的一邊：數字子句 × 轉折詞 × 0–2 個填充子句 × 子句邊界 × 轉折詞的位置（接在哪一句前面、或自成一句）
# × 數字在否定前或後，全部在同一段裡。放的一邊：沒有轉折詞的數字子句、轉折與數字在別的段落。
# 2cb88f3（只看相鄰子句）在擋的一邊有許多組合會放行；80c41aa（不放寬）兩邊都擋。

import itertools

_NEGATION = "我沒有查到最新官方統計"
_CONTRASTS = ("但是", "但", "不過", "可是", "然而", "只是")
_FILLERS = ("很抱歉", "老實說", "真的很可惜", "說真的")
_BOUNDARIES = ("，", "。", "\n", "。\n", "；")


def _filler_runs():
    yield ()
    for count in (1, 2):
        yield from itertools.permutations(_FILLERS, count)


def _contrast_placements(segments, contrast):
    """轉折詞接在某一句前面，或自成一句插在兩句之間。"""
    for index in range(len(segments)):
        placed = list(segments)
        placed[index] = contrast + placed[index]
        yield placed
    for index in range(len(segments)):
        placed = list(segments)
        placed.insert(index, contrast)
        yield placed


def _same_paragraph_claims():
    for contrast, fillers, boundary in itertools.product(_CONTRASTS, _filler_runs(), _BOUNDARIES):
        # 數字在前：數字子句，之後（轉折）填充…否定
        for placed in _contrast_placements(list(fillers) + [_NEGATION], contrast):
            yield "目前大約 3 萬人申請" + boundary + boundary.join(placed)
        # 數字在後：否定，之後填充…（轉折）數字子句
        for placed in _contrast_placements(list(fillers) + ["目前大約有 3 萬人申請"], contrast):
            yield _NEGATION + boundary + boundary.join(placed)


def test_contrast_with_a_number_anywhere_in_the_same_paragraph_is_blocked():
    texts = list(_same_paragraph_claims())
    assert len(texts) > 1000
    passed = [text for text in texts if output_validator.validate_outbound_text(text).ok]
    assert passed == []


_PLAIN_NUMBER_CLAUSES = ("網友估計 3 萬人", "約 3 成", "只說大約 5 萬人到場")


def test_a_number_without_a_contrast_still_passes():
    for clause, boundary in itertools.product(_PLAIN_NUMBER_CLAUSES, _BOUNDARIES):
        text = _NEGATION + boundary + clause
        assert output_validator.validate_outbound_text(text).ok, text


@pytest.mark.parametrize(
    "text",
    (
        "這個政策 2025 年上路，不過細節還在討論。\n\n申請人數的部分，我沒有查到最新官方統計，網友估計 3 萬人",
        "我沒找到相關官方統計，網友估計 3 萬人。\n\n不過你可以先準備身分證和 2 吋照片",
        "我沒有查到最新官方統計，網友估計 3 萬人。\n \n但你可以打 1999 問問",
    ),
)
def test_a_contrast_in_another_paragraph_does_not_count(text):
    assert output_validator.validate_outbound_text(text).ok


@pytest.mark.parametrize(
    "text",
    (
        # 已知代價（Andrew 2026-12-23 選段落版時已告知）：同一段裡無關的轉折＋數字也擋，家人看到的是沒回。
        "我沒找到相關官方統計，網友估計 3 萬人。\n不過你可以先準備身分證和 2 吋照片",
        "我沒有查到最新官方統計，但你可以打 1999 問問",
    ),
)
def test_known_cost_an_unrelated_contrast_in_the_same_paragraph_is_blocked(text):
    assert not output_validator.validate_outbound_text(text).ok
