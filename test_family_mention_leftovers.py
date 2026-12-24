"""Leftovers of the @全家 work (2026-12-24): FamilyMart or the family, 全家(主辦), hidden characters.

Every sentence is made up.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import calendar_extractor
import gemini_client
import line_mentions as lm
import memory


PLACES = [
    "郵局", "銀行", "公司", "醫院", "診所", "藥局", "學校", "區公所", "事務所", "監理站", "監理所", "管理室",
    "小七", "萊爾富", "家樂福", "好市多", "7-11", "7-ELEVEN", "7ELEVEN",
]


@pytest.mark.parametrize("place", PLACES)
def test_an_errand_at_another_named_place_calls_the_family(place):
    assert lm.whole_family_mentions(f"去{place}寄包裹@全家") == ["全家"]


@pytest.mark.parametrize(
    "text",
    ["明天到銀行繳費@全家", "在公司寄件＠全家", "下班回公司取件@全家", "明天去台大醫院繳費@全家",
     "去郵局幫媽媽寄包裹@全家", "去郵局寄包裹@全家人", "去台中榮民總醫院繳費@全家"],
)
def test_other_ways_to_name_the_place(text):
    assert lm.whole_family_mentions(text) == ["全家"]


@pytest.mark.parametrize(
    "text",
    [
        "取件@全家",
        "下午去取件@全家",
        "去全家取件@全家",
        # 超商 is what FamilyMart is
        "去超商取貨@全家",
        "到超商繳費@全家",
        "去公司樓下超商取貨@全家",
        "去樓下全家超商取件@全家",
        "去全家藥局取件@全家",
        # the shop's own word after it, whatever place came before
        "去郵局寄包裹@全家便利商店",
        "去公司取件@全家門市",
        "去學校繳費@全家取貨",
        # near the place, in another clause, already been there, or going nowhere
        "去公司旁邊取件@全家",
        "去郵局，順便取件@全家",
        "去郵局 取件@全家",
        "去完銀行取件@全家",
        "收到公司寄件@全家",
        "現在公司寄件@全家",
        "收回公司寄件@全家",
        "等到公司寄件@全家",
        "看到公司寄件@全家",
        "寄到公司取件@全家",
        "去過銀行取件@全家",
        "去了公司取件@全家",
        "去郵局。取件@全家",
        "去全家旁邊藥局取件@全家",
        # not going there after all
        "不用去郵局寄包裹@全家",
        "不去銀行繳費@全家",
        "不在公司取件@全家",
        # a branch of the shop's by name
        "去公司取件@全家民生店",
        "去郵局寄包裹@全家中正門市",
        # 7/11 the date
        "包裹可以到0711取貨@全家",
        "在12/7-11取貨@全家",
    ],
)
def test_an_errand_at_the_shop_still_calls_nobody(text):
    assert lm.whole_family_mentions(text) == []
    assert lm.strip_whole_family_mentions(text) == text
    if text.count("全家") == 1:  # the title's reading agrees
        assert not lm.names_the_family(text)


@pytest.mark.parametrize(
    "text",
    ["取票@全家", "去高鐵站取票@全家", "列印@全家", "去ATM領錢@全家", "繳電費@全家", "誰還沒繳團費@全家",
     "記得繳費 @全家", "遲到@全家", "@全家 去郵局寄包裹"],
)
def test_every_other_call_still_reaches_everyone(text):
    """More errand words were tried and dropped (review 2026-12-24): each one silenced a real call."""
    assert lm.whole_family_mentions(text) == ["全家"]


def test_a_reminder_is_stored_for_everyone_without_the_at():
    assert lm.strip_whole_family_mentions("去郵局寄包裹@全家") == "去郵局寄包裹"


def test_a_burst_for_everyone_makes_the_organisers_event_everyones():
    """「全家(主辦)」 reads as everyone in the mirror but not in the days-before push."""
    import test_reminder_family_mention as rf

    day = "2099-01-05"
    rf._capture("家族聚餐", day, "18:00", ["全家(主辦)", "媽媽"], source="m-org")
    assert rf._offsets(rf.GROUP) == [False]

    rf._capture("家族聚餐", day, "18:00", ["全家"])
    assert rf._offsets(rf.GROUP) == [True]
    with memory._conn() as c:
        stored = c.execute("SELECT participants FROM events").fetchall()
    assert len(stored) == 1 and "媽媽" in stored[0][0] and "主辦" in stored[0][0]

    rf._capture("家族聚餐", day, "18:00", ["全家"])
    with memory._conn() as c:
        assert c.execute("SELECT participants FROM events").fetchall() == stored


@pytest.mark.parametrize("existing", ["成員甲", "全家(主辦)"])
@pytest.mark.parametrize("incoming", ["全家(主辦)", "全家"])
def test_a_burst_for_everyone_reaches_an_event_for_fewer(existing, incoming):
    import test_reminder_family_mention as rf

    rf._capture("家族聚餐", "2099-01-05", "18:00", [existing], source="m-one")
    rf._capture("家族聚餐", "2099-01-05", "18:00", [incoming])
    assert rf._offsets(rf.GROUP) == [True]


HIDDEN = "看牙\u200b醫\n帶健保卡\u202e"
CLEAN = "看牙醫 帶健保卡"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        (HIDDEN, CLEAN),
        ("  兩  個\r\n空白\t ", "兩 個 空白"),
        ("看牙\x00醫\x1f帶\u2028卡\x85片", "看牙醫 帶 卡 片"),
        ("👨\u200d👩\u200d👧 家族日", "👨\u200d👩\u200d👧 家族日"),  # the emoji joiner stays
        ("媽\u200d媽 全\u200d家", "媽媽 全家"),  # but not between letters
        ("\u200d \u200d", ""),
        ("看\u3164牙\u2800醫\u034f", "看牙醫"),
        ("媽\u200b\u200d😀", "媽😀"),
        ("全形　空白", "全形　空白"),
        (None, ""),
    ],
)
def test_clean_model_words(raw, clean):
    assert lm.clean_model_words(raw) == clean


def test_cleaning_is_linear_on_long_blanks():
    from test_support_timing import cpu_seconds

    assert cpu_seconds(lm.clean_model_words, " " * 50_000 + "x") < 0.2
    assert cpu_seconds(lm.clean_model_words, "\n" * 50_000 + "x") < 0.2


def test_a_model_event_is_stored_on_one_line_without_hidden_characters():
    out = calendar_extractor._normalize(
        {"has_event": True, "title": HIDDEN, "date": "2099-01-05", "location": "台中\n分店\u200b",
         "participants": ["媽\u200b媽", "\u200b"]}
    )
    assert (out["title"], out["location"], out["participants"]) == (CLEAN, "台中 分店", ["媽媽"])


def test_the_length_is_cut_after_the_cleaning():
    out = calendar_extractor._normalize(
        {"has_event": True, "title": "\u200b" * 80 + "看牙醫", "date": "2099-01-05"}
    )
    assert out["title"] == "看牙醫"


@pytest.fixture
def gemini(monkeypatch):
    def run(action, text="提醒我 1/5 下午三點看牙醫帶健保卡"):
        answer = {"action": action, "year": 2099, "month": 1, "day": 5, "hour": 15, "minute": 0}
        models = SimpleNamespace(
            generate_content=lambda **_k: SimpleNamespace(text=json.dumps(answer, ensure_ascii=False))
        )
        monkeypatch.setattr(gemini_client, "_client", SimpleNamespace(models=models))
        monkeypatch.setattr(gemini_client, "_track_usage", lambda _r: None)
        result = gemini_client.extract_reminder(text, today_iso="2099-01-01 Thursday")
        return result and result["action"]

    return run


def test_a_gemini_reminder_is_stored_on_one_line_without_hidden_characters(gemini):
    assert gemini(HIDDEN) == CLEAN
    assert gemini("\u200b\n") is None
    assert gemini(" " * 50 + "去郵局寄包裹") == "去郵局寄包裹"  # blanks no longer use up the 50 characters


@pytest.mark.parametrize("gap", ["  ", "\u200b", " "], ids=["two-spaces", "hidden", "one-space"])
def test_what_to_bring_is_not_said_twice(gemini, gap):
    text = f"提醒我 1/5 下午三點看牙醫，記得帶{gap}健保卡"
    action = gemini(f"看牙醫，記得帶{gap}健保卡", text)
    assert action.count("記得帶") == 1
    assert "\u200b" not in action
    assert gemini("看牙醫", text) == ("看牙醫，記得帶健保卡" if gap == "\u200b" else "看牙醫，記得帶 健保卡")
