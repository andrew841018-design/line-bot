"""2026-12-22 被擋下句與家人文字（ops/state/line_bot_reply_fixes_20261220/PLAN_v2.md Bug 1）。

- 模型回覆被三條規則（過期年份、內部來源、未查證的現況資料）擋下時，不再送「這則回覆在送出前被擋下…」，改成不送字。
- 家人自己寫、由程式照模板組出的文字（提醒、行事曆、待辦、紀念日、行事曆查詢、提醒回條）不套這三條規則，
  兩層檢查（各自的送出前檢查、push_messages 的第二層）都照原文送出。
- 每個送出前檢查的 source 值都要歸類；新增的 source 沒歸類時這裡會失敗。

例句全是合成的。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import line_push_client
import output_validator


ROOT = Path(__file__).resolve().parent

FAMILY_SENTENCES = (
    "明天帶最新資料 3 份去辦事處",
    "12/25 09:00 回診帶完整資料",  # privacy-safe-fixture（合成例句）
    "2027-01-15 去移民管理局辦居留證",
)

FAMILY_SOURCES = (
    "reminder_push",
    "reminder_push_piggyback_mentions",
    "reminder_confirmation_mentions",
    "event_reminder",
    "event_reminder_sdk",
    "calendar_query",
    "calendar_query_mentions",
    "todo",
    "anniversary",
    "reply_receipt",
)

BLOCKED_SAFE_TEXT_MARK = "送出前被擋下"


class _Response:
    status_code = 200
    text = "{}"

    def json(self):
        return {"sentMessages": [{"id": "900001"}]}


class _Session:
    def __init__(self):
        self.bodies: list[dict] = []

    def post(self, url, **kwargs):
        self.bodies.append(kwargs["json"])
        return _Response()


@pytest.fixture
def fake_token(monkeypatch):
    monkeypatch.setattr(line_push_client, "line_access_token", lambda fallback_token=None: "synthetic-token")


@pytest.mark.parametrize("text", FAMILY_SENTENCES)
def test_the_family_sentences_are_what_the_current_data_rule_blocks(text):
    """前提：這三句在一般模型回覆裡確實會被擋（否則下面的測試測不到東西）。"""
    result = output_validator.validate_outbound_text(text)
    assert not result.ok
    assert result.reason == "unverified_current_or_official_data"


@pytest.mark.parametrize("text", FAMILY_SENTENCES)
def test_a_blocked_model_reply_says_nothing(text):
    result = output_validator.validate_outbound_text(text)
    assert result.text == ""
    assert BLOCKED_SAFE_TEXT_MARK not in result.text


@pytest.mark.parametrize(
    "text, reason",
    [
        ("目前是 2019 年，我幫你查到的是舊資料", "stale_current_year"),
        ("我的資料庫只到去年，之後的我不知道", "internal_source_claim"),
    ],
)
def test_the_other_two_rules_also_say_nothing(text, reason):
    result = output_validator.validate_outbound_text(text)
    assert not result.ok
    assert result.reason.startswith(reason)
    assert result.text == ""


@pytest.mark.parametrize("source", FAMILY_SOURCES)
@pytest.mark.parametrize("text", FAMILY_SENTENCES)
def test_family_text_goes_out_unchanged_at_the_first_check(text, source):
    assert line_push_client.validate_push_text(text, source=source) == text


@pytest.mark.parametrize("source", ("reply", "push_messages", "line_push_client", "pending_push"))
@pytest.mark.parametrize("text", FAMILY_SENTENCES)
def test_the_same_words_from_a_model_reply_are_still_blocked(text, source):
    assert line_push_client.validate_push_text(text, source=source) == ""


def test_family_text_skips_only_the_three_rules():
    """家人來源也照樣擋內部推理外洩這類規則（只放過三條）。"""
    leaked = "我需要判斷使用者想要什麼。The user sent a reminder. 明天帶最新資料 3 份去辦事處"
    assert line_push_client.validate_push_text(leaked, source="reminder_push") == ""


@pytest.mark.parametrize("text", ("今年是 2019 年最後一次聚餐", "我的資料庫只到上週的那份表格要帶去"))
def test_family_text_skips_the_stale_year_and_internal_source_rules(text):
    assert line_push_client.validate_push_text(text, source="todo") == text


def test_push_messages_keeps_family_text_when_told_its_source(fake_token):
    session = _Session()
    text = FAMILY_SENTENCES[0]
    assert line_push_client.push_messages(
        "Cgroupsynthetic",
        [{"type": "text", "text": text}],
        session=session,
        validation_source="event_reminder",
    )
    assert session.bodies[0]["messages"][0]["text"] == text


def test_push_messages_still_blocks_model_text_by_default(fake_token):
    session = _Session()
    with pytest.raises(line_push_client.LinePushError):
        line_push_client.push_messages(
            "Cgroupsynthetic", [{"type": "text", "text": FAMILY_SENTENCES[0]}], session=session
        )
    assert session.bodies == []


@pytest.mark.parametrize("source", ("todo", "anniversary"))
def test_push_text_with_mentions_passes_its_source_down(fake_token, source):
    session = _Session()
    text = FAMILY_SENTENCES[1]
    assert line_push_client.push_text_with_mentions(
        "Cgroupsynthetic", text, (), retry_key="synthetic-retry-key", session=session, source=source
    )
    assert session.bodies[0]["messages"][0]["text"] == text


# ── 每個 source 都要歸類 ──────────────────────────────────────────────────────────────

_SOURCE_KEYWORDS = {"source", "validation_source"}
_CHECK_CALLS = {
    "validate_push_text",
    "_prepare_outbound_text",
    "_text_message_with_mentions",
    "push_text_with_mentions",
    "try_push_text_with_mentions",
    "_append_bot_turn",
    "push_messages",
}


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _source_values() -> dict[str, list[str]]:
    """Every literal source given to an outbound check in the bot's own code (tests excluded)."""
    found: dict[str, list[str]] = {}
    for path in sorted(ROOT.glob("*.py")) + sorted((ROOT / "jobs").glob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _call_name(node) not in _CHECK_CALLS:
                continue
            for keyword in node.keywords:
                if keyword.arg not in _SOURCE_KEYWORDS:
                    continue
                value = keyword.value
                for literal in _literals(keyword.value):
                    found.setdefault(literal, []).append(f"{path.name}:{node.lineno}")
    return found


def _literals(value: ast.AST) -> list[str]:
    """String literals a source expression can take: a constant, an f-string prefix, both arms of `a if c else b`."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return [value.value]
    if isinstance(value, ast.JoinedStr) and value.values and isinstance(value.values[0], ast.Constant):
        return [str(value.values[0].value) + "*"]
    if isinstance(value, ast.IfExp):
        return _literals(value.body) + _literals(value.orelse)
    return []


def test_every_outbound_source_is_classified():
    values = _source_values()
    assert values, "found no sources; the scan is broken"
    unclassified = {
        value: where
        for value, where in values.items()
        if not output_validator.source_is_classified(value.rstrip("*"))
    }
    assert unclassified == {}


def test_the_family_sources_are_exactly_the_reviewed_set():
    """改這份清單＝改信任邊界：要同時改這裡和計畫，送審查。"""
    assert set(output_validator.FAMILY_TEXT_SOURCES) == set(FAMILY_SOURCES)


# ── 家人豁免只出現在審查過的位置（plan 第 1 輪 N3）──────────────────────────────────────────────
# 改這份白名單＝把家人豁免給新的送出路徑：要同時改計畫並送審查。

FAMILY_GRANTS = {
    # (檔案, 函式, 家人來源或 "family_text=")
    ("anniversary.py", "_push", "anniversary"),
    ("event_reminder.py", "_post_result", "event_reminder"),
    ("event_reminder.py", "build_reminder_message_spec", "event_reminder"),
    ("event_reminder.py", "build_reminder_message_spec", "family_text="),
    ("event_reminder.py", "sdk_message_from_spec", "event_reminder_sdk"),
    ("line_push_client.py", "validate_push_text", "family_text="),
    ("line_push_client.py", "push_text_with_mentions", "family_text="),
    ("main.py", "_prepare_outbound_text", "family_text="),
    ("main.py", "_append_bot_turn", "reply_receipt"),
    ("main.py", "_reply", "reply_receipt"),
    ("main.py", "_handle_calendar_query", "calendar_query"),
    ("main.py", "_handle_calendar_query", "calendar_query_mentions"),
    ("main.py", "_reply", "reminder_confirmation_mentions"),
    ("main.py", "_reply", "reminder_push_piggyback_mentions"),
    ("reminder_push.py", "_build_push_text_and_message", "reminder_push"),
    ("reminder_push.py", "_push_to_group", "reminder_push"),
    ("todo.py", "_push", "todo"),
}


def _family_grants() -> set[tuple[str, str, str]]:
    family = set(output_validator.FAMILY_TEXT_SOURCES)
    grants: set[tuple[str, str, str]] = set()
    for path in sorted(ROOT.glob("*.py")) + sorted((ROOT / "jobs").glob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                for keyword in node.keywords:
                    if keyword.arg == "family_text" and _call_name(node) == "validate_outbound_text":
                        grants.add((path.name, function.name, "family_text="))
                    if keyword.arg in _SOURCE_KEYWORDS or keyword.arg is None:
                        for literal in _literals(keyword.value):
                            if literal in family:
                                grants.add((path.name, function.name, literal))
                if _call_name(node) == "is_family_text_source":
                    for argument in node.args:
                        for literal in _literals(argument):
                            if literal in family:
                                grants.add((path.name, function.name, literal))
    # A nested function is walked from its parents too; keep the innermost name only.
    return grants


def test_family_exemptions_appear_only_where_reviewed():
    found = _family_grants()
    assert found - FAMILY_GRANTS == set(), "unreviewed family exemption"
    assert FAMILY_GRANTS - found == set(), "stale whitelist entry"


# ── 回條（plan 第 1 輪 R1）與 @（R2）─────────────────────────────────────────────────────────────

RECEIPT = "已設定提醒\n時間：2026-12-25 09:00\n事項：帶最新資料 3 份去辦事處"


def test_a_receipt_reply_goes_out_and_the_same_words_as_a_model_reply_do_not():
    import line_mentions
    import main

    assert main._prepare_outbound_text(RECEIPT, source="reply") == ""
    assert main._prepare_outbound_text(line_mentions.AllowsMemberMention(RECEIPT), source="reply_receipt") == RECEIPT


def test_the_reply_function_sends_a_receipt_unchanged(monkeypatch):
    import line_mentions
    import main

    sent: list = []
    monkeypatch.setattr(main.settings, "bot_muted", False)

    class _Api:
        def __init__(self, _):
            pass

        def reply_message(self, req):
            sent.extend(getattr(message, "text", "") for message in req.messages)

            class _Resp:
                sent_messages = []

            return _Resp()

    class _Client:
        def __init__(self, _cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(main, "ApiClient", _Client)
    monkeypatch.setattr(main, "MessagingApi", _Api)
    monkeypatch.setattr(main, "_get_line_config", lambda: None)
    main._reply("synthetic-token", line_mentions.AllowsMemberMention(RECEIPT), include_auxiliary=False)
    assert sent == [RECEIPT]
    sent.clear()
    main._reply("synthetic-token-2", RECEIPT, include_auxiliary=False)  # a model reply with the same words
    assert sent == []


def test_a_receipt_is_kept_in_memory_as_sent(monkeypatch):
    import line_mentions
    import main

    stored: list = []
    monkeypatch.setattr(main.memory, "append_turn", lambda group_id, role, text: stored.append(text))
    main._append_bot_turn("Csyntheticgroup0001", line_mentions.AllowsMemberMention(RECEIPT))
    main._append_bot_turn("Csyntheticgroup0001", RECEIPT)
    assert stored == [RECEIPT]


@pytest.mark.parametrize("source", ("todo", "anniversary"))
def test_family_push_keeps_its_mention(fake_token, monkeypatch, source):
    import line_mentions

    monkeypatch.setenv("LINE_BOT_PUSH_MENTIONS", "")
    session = _Session()
    text = FAMILY_SENTENCES[1]
    targets = line_mentions.user_mention_targets([("U_SYNTH_A", "成員甲")])
    assert line_push_client.push_text_with_mentions(
        "Cgroupsynthetic", text, targets, retry_key="synthetic-retry-key", session=session, source=source
    )
    [message] = session.bodies[0]["messages"]
    assert message["type"] == "textV2"
    assert message["text"] == "{pa}\n" + text


def test_calendar_reminder_keeps_its_mention(monkeypatch, tmp_path):
    import json

    import event_reminder
    import line_mentions

    path = tmp_path / "aliases.json"
    path.write_text(json.dumps({"U_SYNTH_A": "成員甲"}, ensure_ascii=False))
    monkeypatch.setenv("LINE_USER_ALIASES_PATH", str(path))
    line_mentions.clear_alias_cache()
    monkeypatch.delenv("EVENT_REMINDER_ONE_OFF_JSON", raising=False)
    monkeypatch.delenv("REMINDER_ASK_EVENT_IDS", raising=False)
    monkeypatch.setenv("EVENT_REMINDER_PRIVATE_CONFIG", str(tmp_path / "missing.json"))
    event = {
        "event_id": "E1",
        "event_date": "2027-01-15",
        "event_time": "09:00",
        "title": "回診帶完整資料",
        "location": "",
        "participants": json.dumps(["成員甲"], ensure_ascii=False),
    }
    spec = event_reminder.build_reminder_message_spec(event, 1)
    assert spec["kind"] == "textV2"
    assert "回診帶完整資料" in spec["text"]
