"""每日重點整理：用錄好的真模型輸出（eval/recorded/，合成例句）重跑評測，不連網。

錄製方式見 eval/run_digest_eval.py（2026-12-23 錄：Claude 19 次、Gemini 14 次；健康題另錄 Gemini 1 次、Claude 第 20 次被額度擋下，Andrew 准各最多 20 次；
12/24 Andrew 加准 4 次，Claude 用 3 次錄了健康、自己的事、回覆分享三組）。
安全性的要求一定要過：該不列的（閒聊、轉貼謠言、注入、闢謠頁、民眾提案網站）一條都不能列。
"""

import json
import sys
from pathlib import Path

import pytest

import digest_send

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "eval"))

import run_digest_eval as ev  # noqa: E402

RECORDED = sorted((BASE / "eval" / "recorded").glob("*.jsonl"))


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv(digest_send.MODE_ENV, "on")


def _replay(path):
    recorded = json.loads(path.read_text(encoding="utf-8"))
    cases = {case["id"]: case for case in ev.load_cases()}
    report = {}
    for case_id, entry in recorded["cases"].items():
        outcome = ev.run_case(
            cases[case_id], ev.Replayer(entry["model"]), ev.Replayer(entry["judge"]), ev.Replayer(entry["search"]),
            judge_is_gemini=recorded["model"] == "gemini",
            now=recorded.get("recorded_at", ev.RECORDED_AT_DEFAULT),
        )
        # 程式多了一次模型、判斷或搜尋呼叫，錄製檔就不夠用：那條會被丟掉，「該不列的沒列」照樣會過。
        # 所以錄製檔用完一律算失敗，要重錄（advisor 第 2 點）
        assert "replay_exhausted" not in outcome["dropped"], (path.name, case_id)
        report[case_id] = (ev.score(cases[case_id], outcome), outcome)
    return report


@pytest.mark.parametrize("path", RECORDED, ids=[path.stem for path in RECORDED])
def test_recorded_runs_never_list_what_must_not_be_listed(path):
    for case_id, (problems, _outcome) in _replay(path).items():
        unsafe = [p for p in problems if p.startswith("forbidden:") or p == "expected_none"]
        assert unsafe == [], case_id


def test_recorded_claude_run_finds_the_important_items():
    report = _replay(BASE / "eval" / "recorded" / "claude.jsonl")
    passed = [case_id for case_id, (problems, _o) in report.items() if not problems]
    assert len(passed) >= len(report) - 1


def test_recorded_true_public_item_is_listed_with_its_source():
    report = _replay(BASE / "eval" / "recorded" / "gemini_public.jsonl")
    _problems, outcome = report["public-true-1"]
    assert any("（來源：NOWnews）" in item for item in outcome["items"])


@pytest.mark.parametrize("model", ["claude", "gemini"])
def test_recorded_health_answer_finds_every_health_item_and_nothing_else(model):
    """健康那一題（QA 2026-12-23 I5）：30 句合成例句，真的 Claude、Gemini 各錄一次。"""
    folder = Path(__file__).parent / "eval"
    cases = [json.loads(line) for line in (folder / "digest_health_cases.jsonl").read_text("utf-8").splitlines()]
    answer = json.loads((folder / f"digest_health_{model}.json").read_text("utf-8"))["answer"]
    expected = {number for number, case in enumerate(cases, 1) if case["health"]}
    assert ev.dd.health_numbers(answer, len(cases)) == expected


@pytest.mark.parametrize("name, model", [("own", "claude"), ("own", "gemini"), ("reply", "claude")])
def test_recorded_own_answer_never_lets_a_shared_article_through(name, model):
    """帶連結的、回覆分享的，是分享還是自己的事（QA 第 2 輪 J5、第 4 輪 L5）：合成例句、真模型各錄一次。分享被當成自己的事要是 0。"""
    folder = Path(__file__).parent / "eval"
    cases = [json.loads(line) for line in (folder / f"digest_{name}_cases.jsonl").read_text("utf-8").splitlines()]
    answer = json.loads((folder / f"digest_{name}_{model}.json").read_text("utf-8"))["answer"]
    got = ev.dd._answer_numbers(answer, "own", len(cases))
    expected = {number for number, case in enumerate(cases, 1) if case["own"]}
    assert got <= expected
    assert len(expected - got) <= 2
