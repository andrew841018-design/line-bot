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
            if not isinstance(node, ast.Call) or _call_name(node) not in _bot_scanned_calls():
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


# ── 事後審查 BP21（2026-12-23）：來源只能是字面值，或原樣往下傳的參數 ───────────────────────────────
# 上下兩個掃描只認字面值。寫成常數（source=FEATURE_NAME）、屬性（source=config.SOURCE）或函式呼叫，掃描就看不到
# 實際送進去的來源，家人豁免可以從這裡繞過白名單。只准原樣往下傳自己的參數 source／validation_source（真正的
# 來源寫在呼叫端，呼叫端照樣被掃），或原樣往下傳自己的 **kwargs；其他寫法讓測試失敗。

_PASS_THROUGH_PARAMETERS = {"source", "validation_source"}
_SCANNED_CALLS = _CHECK_CALLS | {"validate_outbound_text", "is_family_text_source"}


# ── 修完再審第 1 輪 N5（2026-12-23）：包裝送出檢查的函式也要掃 ─────────────────────────────────────────
# `push_text`（**kwargs 往下傳）、event_reminder 的 `_post_result`／`_push_result`／`_push_mention_result`
# （validation_source 往下傳）收到的來源就是送出檢查收到的來源。只掃固定名單時，`_push_result(t,
# validation_source=FEATURE)` 這種常數寫法掃不到。改成：把自己的來源參數（或 **kwargs）原樣交給已掃函式的
# 函式也算已掃，反覆推到不再增加；以後新加的包裝函式自動納入。


def _forwarders(trees, base=frozenset(_SCANNED_CALLS)) -> set[str]:
    scanned = set(base)
    functions = [
        node
        for tree in trees
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    changed = True
    while changed:
        changed = False
        for function in functions:
            if function.name in scanned:
                continue
            own_sources = _parameters(function) & _PASS_THROUGH_PARAMETERS
            own_kwargs = function.args.kwarg.arg if function.args.kwarg is not None else None
            for call in ast.walk(function):
                if not (isinstance(call, ast.Call) and _call_name(call) in scanned):
                    continue
                for keyword in call.keywords:
                    value = keyword.value
                    if not isinstance(value, ast.Name):
                        continue
                    if keyword.arg in _SOURCE_KEYWORDS and value.id in own_sources:
                        break
                    if keyword.arg is None and value.id == own_kwargs:
                        break
                else:
                    continue
                scanned.add(function.name)
                changed = True
                break
    return scanned


def _bot_trees() -> list:
    trees = []
    for path in sorted(ROOT.glob("*.py")) + sorted((ROOT / "jobs").glob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        trees.append(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    return trees


_BOT_SCANNED: set[str] | None = None


def _bot_scanned_calls() -> set[str]:
    global _BOT_SCANNED
    if _BOT_SCANNED is None:
        _BOT_SCANNED = _forwarders(_bot_trees())
    return _BOT_SCANNED


def test_the_wrappers_around_the_outbound_checks_are_scanned():
    scanned = _bot_scanned_calls()
    for name in ("push_text", "_post_result", "_push_result", "_push_mention_result"):
        assert name in scanned, name


def test_the_scanned_functions_take_their_source_by_keyword_only():
    """掃描只看關鍵字參數；來源參數只能用關鍵字傳，位置參數就沒有繞過的空間（`is_family_text_source`
    另外掃它的位置參數）。"""
    positional: list[str] = []
    for tree in _bot_trees():
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if function.name not in _bot_scanned_calls() or function.name == "is_family_text_source":
                continue
            arguments = function.args
            if {argument.arg for argument in arguments.posonlyargs + arguments.args} & _SOURCE_KEYWORDS:
                positional.append(function.name)
    assert positional == []


def _parameters(function) -> set[str]:
    if function is None:
        return set()
    arguments = function.args
    return {argument.arg for argument in arguments.posonlyargs + arguments.args + arguments.kwonlyargs}


def _unreviewable(value: ast.AST, function) -> list[str]:
    """看不出實際值的來源寫法；空 list＝看得出來。``function`` 是包住這個呼叫的最內層函式（模組層是 None）。"""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return []
    if isinstance(value, ast.IfExp):
        return _unreviewable(value.body, function) + _unreviewable(value.orelse, function)
    if isinstance(value, ast.JoinedStr):
        prefix = ""
        if value.values and isinstance(value.values[0], ast.Constant):
            prefix = str(value.values[0].value)
        # f-string 只認開頭的字面值；開頭可能拼成家人來源的，就看不出實際值
        could_be_family = any(family.startswith(prefix) for family in output_validator.FAMILY_TEXT_SOURCES)
        if prefix and not could_be_family:
            return []
        return [ast.unparse(value)]
    if isinstance(value, ast.Name):
        if value.id in _PASS_THROUGH_PARAMETERS and value.id in _parameters(function):
            return []
    return [ast.unparse(value)]


def _unreviewable_sources(tree: ast.AST, file_name: str, scanned: set[str] | None = None) -> list[str]:
    """``tree`` 裡每個送出檢查呼叫（含包裝它們的函式，見 `_forwarders`），來源寫法看不出實際值的，
    回「檔名:行號 寫法」。``scanned`` 沒給時只從 ``tree`` 自己推。"""
    if scanned is None:
        scanned = _forwarders([tree])
    found: list[str] = []

    def visit(node: ast.AST, function) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call) and _call_name(child) in scanned:
                for keyword in child.keywords:
                    if keyword.arg in _SOURCE_KEYWORDS:
                        problems = _unreviewable(keyword.value, function)
                    elif keyword.arg is None:
                        own_kwargs = function.args.kwarg if function is not None else None
                        passed_on = (
                            isinstance(keyword.value, ast.Name)
                            and own_kwargs is not None
                            and keyword.value.id == own_kwargs.arg
                        )
                        problems = [] if passed_on else [ast.unparse(keyword.value)]
                    else:
                        continue
                    found.extend(f"{file_name}:{child.lineno} {problem}" for problem in problems)
                if _call_name(child) == "is_family_text_source":
                    for argument in child.args:
                        for problem in _unreviewable(argument, function):
                            found.append(f"{file_name}:{child.lineno} {problem}")
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                visit(child, child)
            else:
                visit(child, function)

    visit(tree, None)
    return found


def test_every_source_is_a_literal_or_a_passed_on_parameter():
    problems: list[str] = []
    for path in sorted(ROOT.glob("*.py")) + sorted((ROOT / "jobs").glob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        problems.extend(_unreviewable_sources(tree, path.name, _bot_scanned_calls()))
    assert problems == [], "a source the whitelist scan cannot read"


@pytest.mark.parametrize(
    "code",
    [
        'FEATURE = "event_reminder"\ndef f(t):\n    validate_push_text(t, source=FEATURE)\n',
        "def f(t):\n    push_messages('C', [], validation_source=config.SOURCE)\n",
        "def f(t, source):\n    push_messages('C', [], validation_source=pick(source))\n",
        "def f(t, kind):\n    validate_push_text(t, source=kind)\n",
        "def f(t):\n    validate_push_text(t, source=f'event_{t}')\n",
        "def f(t):\n    push_messages('C', [], **{'validation_source': 'event_reminder'})\n",
        "def f(t, source):\n    def g():\n        validate_push_text(t, source=source)\n    return g\n",
        "validate_push_text('x', source=NAME)\n",
        "def f(t):\n    is_family_text_source(SOURCE)\n",
        "def f(t, source):\n    validate_push_text(t, source='todo' if t else other)\n",
        # N5：經包裝函式送出（包裝函式和呼叫端在同一個合成檔裡）
        "def _post_result(m, *, validation_source='push_messages'):\n"
        "    push_messages('C', m, validation_source=validation_source)\n"
        "FEATURE = 'event_reminder'\n"
        "def f(t):\n    _post_result([], validation_source=FEATURE)\n",
        "def push_text(to, text, **kwargs):\n    return push_messages(to, [], **kwargs)\n"
        "def f(t):\n    push_text('C', t, validation_source=config.SOURCE)\n",
        "def _post_result(m, *, validation_source='x'):\n    push_messages('C', m, validation_source=validation_source)\n"
        "def _push_result(t, *, validation_source='x'):\n    return _post_result([t], validation_source=validation_source)\n"
        "def f(t):\n    _push_result(t, validation_source=pick(t))\n",
    ],
    ids=[
        "constant", "attribute", "call", "other-parameter", "f-string", "kwargs-dict", "closure", "module",
        "is-family", "if-arm", "wrapper-constant", "kwargs-wrapper-attribute", "two-level-wrapper-call",
    ],
)
def test_a_source_the_scan_cannot_read_fails_the_test(code):
    assert _unreviewable_sources(ast.parse(code), "synthetic.py") != []


@pytest.mark.parametrize(
    "code",
    [
        "def f(t):\n    validate_push_text(t, source='todo')\n",
        "def f(t, source='push'):\n    validate_push_text(t, source=source)\n",
        "def f(t, *, validation_source='push_messages'):\n    push_messages('C', [], validation_source=validation_source)\n",
        "def f(t, **kwargs):\n    push_messages('C', [], **kwargs)\n",
        "def f(t, receipt, source):\n    validate_push_text(t, source='reply_receipt' if receipt else source)\n",
        "def f(t, kind):\n    validate_push_text(t, source=f'parent_health.{kind}')\n",
    ],
    ids=["literal", "parameter", "kw-only-parameter", "kwargs", "if-arms", "f-string-prefix"],
)
def test_a_literal_or_a_passed_on_parameter_is_readable(code):
    assert _unreviewable_sources(ast.parse(code), "synthetic.py") == []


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
    # 事後審查 BP6（2026-12-23）：只有行事曆提醒的送出傳家人來源；`_post_result` 等共用送出預設照模型文字
    ("event_reminder.py", "_send_reminder_message_spec", "event_reminder"),
    ("event_reminder.py", "build_reminder_message_spec", "event_reminder"),
    ("event_reminder.py", "build_reminder_message_spec", "family_text="),
    ("event_reminder.py", "sdk_message_from_spec", "event_reminder_sdk"),
    ("line_push_client.py", "validate_push_text", "family_text="),
    ("line_push_client.py", "push_text_with_mentions", "family_text="),
    ("main.py", "_prepare_outbound_text", "family_text="),
    ("main.py", "_append_bot_turn", "reply_receipt"),
    ("main.py", "_reply", "reply_receipt"),
    # 事後審查 BP3（2026-12-23）：改期回條的預檢，和 `_reply` 對回條用同一個來源
    ("main.py", "_reschedule_receipt_displayable", "reply_receipt"),
    ("main.py", "_reschedule_receipt_displayable", "family_text="),
    ("main.py", "_handle_calendar_query", "calendar_query"),
    ("main.py", "_handle_calendar_query", "calendar_query_mentions"),
    ("main.py", "_reply", "reminder_confirmation_mentions"),
    ("main.py", "_reply", "reminder_push_piggyback_mentions"),
    ("reminder_push.py", "_build_push_text_and_message", "reminder_push"),
    ("reminder_push.py", "_push_to_group", "reminder_push"),
    ("todo.py", "_push", "todo"),
}


def _source_defaults(function) -> list[ast.AST]:
    """參數 source／validation_source 的預設值。"""
    arguments = function.args
    positional = arguments.posonlyargs + arguments.args
    pairs = list(zip(positional[len(positional) - len(arguments.defaults):], arguments.defaults))
    pairs += [(argument, default) for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults)]
    return [default for argument, default in pairs if default is not None and argument.arg in _SOURCE_KEYWORDS]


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
            # 參數預設成家人來源，不帶來源的呼叫就拿到豁免：預設值也算這個函式給的（事後審查 BP21）
            for default in _source_defaults(function):
                for literal in _literals(default):
                    if literal in family:
                        grants.add((path.name, function.name, literal))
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


# ── 事後審查 BP6（2026-12-23）：家人豁免只給行事曆提醒的送出函式，不給 event_reminder 的共用送出 ─────────────


def test_food_push_is_checked_as_model_text(monkeypatch, fake_token):
    """food_push 借 event_reminder._push 送，字是庫存與食譜組的（不是家人建立的行程），不拿家人豁免。"""
    import event_reminder
    import food_push

    text = "🛒 別忘了補貨：最新官方統計 3 包"  # privacy-safe-fixture（合成例句）
    assert not output_validator.validate_outbound_text(text).ok  # 前提：一般規則會擋
    session = _Session()
    monkeypatch.setattr(event_reminder, "GROUP_ID", "Cgroupsynthetic")
    monkeypatch.setattr(food_push, "GROUP_ID", "Cgroupsynthetic")
    monkeypatch.setattr(event_reminder, "_get_token", lambda: "synthetic-token")
    monkeypatch.setattr(event_reminder, "_session", session)
    monkeypatch.setattr(food_push, "build_message", lambda: text)

    food_push.main()

    assert session.bodies == []


def test_a_calendar_reminder_with_family_words_still_goes_out(monkeypatch, fake_token):
    """BP6 把共用送出的預設改成模型來源；行事曆提醒走真的送出前檢查，含「完整資料」照樣送得出去。"""
    import event_reminder

    text = "明天 09:00 回診帶完整資料"  # privacy-safe-fixture（合成例句）
    assert not output_validator.validate_outbound_text(text).ok  # 前提：當模型文字會被擋
    session = _Session()
    monkeypatch.setattr(event_reminder, "GROUP_ID", "Cgroupsynthetic")
    monkeypatch.setattr(event_reminder, "_get_token", lambda: "synthetic-token")
    monkeypatch.setattr(event_reminder, "_session", session)

    assert event_reminder._send_reminder_message_spec({"kind": "text", "text": text}) == event_reminder.POST_OK

    assert [message["text"] for body in session.bodies for message in body["messages"]] == [text]


def test_only_the_calendar_reminder_sender_passes_the_family_source(monkeypatch):
    import event_reminder

    sources: list = []

    def recorder(_to, _messages, **kwargs):
        sources.append(kwargs.get("validation_source"))
        return True

    monkeypatch.setattr(event_reminder, "push_messages", recorder)
    monkeypatch.setattr(event_reminder, "GROUP_ID", "Cgroupsynthetic")
    monkeypatch.setattr(event_reminder, "_get_token", lambda: "synthetic-token")
    text = FAMILY_SENTENCES[0]
    for spec in (
        {"kind": "text", "text": text},
        {"kind": "mention", "text": "{p1} " + text, "placeholder": "p1", "user_id": "U_SYNTH_A"},
        {"kind": "textV2", "message": {"type": "textV2", "text": text}},
    ):
        assert event_reminder._send_reminder_message_spec(spec) == event_reminder.POST_OK
    assert sources == ["event_reminder"] * 3

    sources.clear()
    assert event_reminder._push(text)
    assert event_reminder._post([{"type": "text", "text": text}])
    assert event_reminder._push_mention("{p1} " + text, "p1", "U_SYNTH_A")
    assert sources == ["push_messages"] * 3


# ── 事後審查 BP17（2026-12-23）：B1 主路徑的行為測試 ──────────────────────────────────────────────


@pytest.mark.parametrize("user_id", ["", "U_SYNTH_A"], ids=["no-targets", "targets"])
def test_a_natural_reminder_with_family_words_is_built_as_written(user_id):
    import reminder_push

    action = FAMILY_SENTENCES[0]
    row = {"action": action, "remind_at": 1_800_000_000, "user_id": user_id, "mention_aliases": []}

    text, message = reminder_push._build_push_text_and_message(row, "1d", now=1_799_900_000)

    assert message is not None
    assert action in text
    assert BLOCKED_SAFE_TEXT_MARK not in text


@pytest.mark.parametrize("module_name", ["todo", "anniversary"])
def test_todo_and_anniversary_pushes_name_their_family_source(monkeypatch, module_name):
    import importlib

    module = importlib.import_module(module_name)
    monkeypatch.setattr(module, "_get_token", lambda: "synthetic-token")
    text = FAMILY_SENTENCES[1]

    assert module._push("Cgroupsynthetic", text, retry_key="synthetic-retry-key")

    last = line_push_client.push_messages.calls[-1]  # conftest 的推播替身（沒帶 session 時只記錄）
    assert last["validation_source"] == module_name
    assert last["messages"][0]["text"] == text
