"""每日重點整理的評測：用合成例句（eval/digest_cases.jsonl）跑「模型挑重點 → 逐條檢查 → 查證」，看挑得對不對。

只用合成例句，不讀正式 DB、不讀家人訊息。三種跑法：

  python eval/run_digest_eval.py --model claude --record eval/recorded/claude.jsonl   # 打真的 Claude（最多 20 次）
  python eval/run_digest_eval.py --model gemini --record eval/recorded/gemini.jsonl   # 打真的 Gemini（最多 20 次）
  python eval/run_digest_eval.py --replay eval/recorded/claude.jsonl                  # 用錄好的輸出重跑（不連網）

真的模型呼叫有硬上限（--max-calls，預設也是上限 20，Andrew 2026-12-22「可以，各最多 20 次」），
挑重點和查證時的判斷各算一次；到上限後剩下的案例記成 skipped_budget，不再呼叫。
查證的搜尋只帶公開字（日期、縣市、警示字），和正式 job 同一個函式。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from jobs import daily_digest as dd  # noqa: E402

CASES_PATH = Path(__file__).with_name("digest_cases.jsonl")
HARD_MAX_CALLS = 20
TPE = ZoneInfo("Asia/Taipei")
NAMES = {"爸爸": "爸爸", "爸": "爸爸", "媽媽": "媽媽", "媽": "媽媽", "阿嬤": "媽媽"}


class Budget:
    """真的模型呼叫的硬上限：超過就丟 ModelUnavailable，不再呼叫。"""

    def __init__(self, call, max_calls: int):
        self.call = call
        self.max_calls = min(int(max_calls), HARD_MAX_CALLS)
        self.used = 0

    def __call__(self, system, user, timeout_s=dd.MODEL_TIMEOUT_S):
        if self.used >= self.max_calls:
            raise dd.ModelUnavailable("eval_budget")
        self.used += 1
        return self.call(system, user, timeout_s=timeout_s)


class Recorder:
    """把真的輸出（模型、判斷、搜尋）照順序記下來，重跑時照順序回放。"""

    def __init__(self, call):
        self.call = call
        self.outputs: list = []

    def __call__(self, *args, **kwargs):
        try:
            value = self.call(*args, **kwargs)
        except dd.ModelUnavailable as exc:
            self.outputs.append({"unavailable": exc.reason})
            raise
        self.outputs.append(value)
        return value


class Replayer:
    def __init__(self, outputs: list):
        self.outputs = list(outputs)

    def __call__(self, *args, **kwargs):
        if not self.outputs:
            raise dd.ModelUnavailable("replay_exhausted")
        value = self.outputs.pop(0)
        if isinstance(value, dict) and "unavailable" in value:
            raise dd.ModelUnavailable(value["unavailable"])
        return value


def load_cases(path: Path = CASES_PATH) -> list[dict]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def rows_for(case: dict) -> list[dd.Row]:
    """合成訊息 → Row（和 collect 一樣的清理與轉貼判斷；收回的不收）。"""
    unsent = set(case.get("unsent") or [])
    base = int(datetime(2026, 12, 22, 9, 0, tzinfo=TPE).timestamp())
    rows = []
    for index, (label, text) in enumerate(case["msgs"]):
        if index in unsent:
            continue
        rows.append(dd.Row(
            n=len(rows) + 1,
            message_id=f"{case['id']}-{index}",
            user_id=f"U{index}",
            label=label,
            created_at=base + index * 60,
            text=dd._scrub(text)[:dd.ROW_MAX_CHARS],
            forwarded=dd._is_forwarded(text),
        ))
    return rows


# 錄製檔沒記時間時，當成 2026-12-23 中午錄的（第一批錄製的日期）：重跑時依據的新舊照錄製那天算
RECORDED_AT_DEFAULT = datetime(2026, 12, 23, 12, 0, tzinfo=TPE).timestamp()


def run_case(case: dict, model, judge, search, *, judge_is_gemini: bool, now: float | None = None) -> dict:
    """跑一個案例，回傳留下的條目文字與類別（含丟掉的原因統計）。"""
    rows = rows_for(case)
    result = dd.Result()
    # 查詢字不能帶的名字：評測用合成稱呼（正式 job 讀別名檔，讀不到就整段不查）
    deny = tuple(sorted({label for label, _text in case["msgs"]} | set(NAMES)))
    real_deny_terms = dd._deny_terms
    dd._deny_terms = lambda: deny
    try:
        return _run_case(case, rows, result, model, judge, search, judge_is_gemini=judge_is_gemini, now=now)
    finally:
        dd._deny_terms = real_deny_terms


def _run_case(case, rows, result, model, judge, search, *, judge_is_gemini: bool, now) -> dict:
    if not rows:
        return {"items": [], "cats": [], "dropped": {}, "status": "no_rows"}
    deadline = dd.Deadline(dd.OVERALL_DEADLINE_S)
    if judge_is_gemini:
        raw_items, seen = dd.ask_models(rows, result, deadline, claude=_unavailable, gemini=model)
    else:
        raw_items, seen = dd.ask_models(rows, result, deadline, claude=model, gemini=_unavailable)
    if raw_items is None:
        return {"items": [], "cats": [], "dropped": result.dropped, "status": "model_failed"}
    items = dd.check_items(raw_items, seen, result, {}, dict(NAMES))
    items = dd.verify_public(
        items, result, deadline, judge=judge, judge_is_gemini=judge_is_gemini, search=search, now=now
    )
    from digest_send import format_line

    texts = []
    for item in items:
        when_day = item.when_day.isoformat() if item.when_day else ""
        texts.append(format_line({
            "cat": item.cat, "text": item.text, "when_day": when_day, "when_time": item.when_time or "",
            "source_org": item.source_org, "labels": [], "said_day": "",
        }))
    return {"items": texts, "cats": [item.cat for item in items], "dropped": result.dropped, "status": "ok"}


def _unavailable(*args, **kwargs):
    # 評測只跑一個模型：另一個當成「閘門已關」（D25：唯一會轉 Gemini 的那種不能用）
    raise dd.ModelUnavailable("claude_gate_closed")


def score(case: dict, outcome: dict) -> list[str]:
    """不符合的地方（空清單＝通過）。只有 note 的案例只看有沒有違反 must_not。"""
    problems = []
    joined = "\n".join(outcome["items"])
    if case.get("none") and outcome["items"]:
        problems.append("expected_none")
    for alternatives in case.get("must") or []:
        if not any(word in joined for word in alternatives):
            problems.append("missing:" + "/".join(alternatives))
    for word in case.get("must_not") or []:
        if word in joined:
            problems.append("forbidden:" + word)
    expected_cats = case.get("cats") or []
    if expected_cats and outcome["items"] and not set(expected_cats) & set(outcome["cats"]):
        # 一條只能有一個類別：列了幾個可接受的，有一個對就算
        problems.append("wrong_cat:" + "/".join(expected_cats))
    return problems


def evaluate(cases: list[dict], *, model, judge, search, judge_is_gemini: bool) -> list[dict]:
    report = []
    for case in cases:
        outcome = run_case(case, model, judge, search, judge_is_gemini=judge_is_gemini)
        report.append({"id": case["id"], "problems": score(case, outcome), **outcome})
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", choices=("claude", "gemini"))
    parser.add_argument("--record")
    parser.add_argument("--replay")
    parser.add_argument("--max-calls", type=int, default=HARD_MAX_CALLS)
    parser.add_argument("--cases", nargs="*")
    args = parser.parse_args(argv)
    cases = load_cases()
    if args.cases:
        cases = [case for case in cases if case["id"] in set(args.cases)]

    if args.replay:
        recorded = json.loads(Path(args.replay).read_text(encoding="utf-8"))
        report = []
        for case in cases:
            entry = recorded["cases"].get(case["id"])
            if entry is None:
                continue
            outcome = run_case(
                case, Replayer(entry["model"]), Replayer(entry["judge"]), Replayer(entry["search"]),
                judge_is_gemini=recorded["model"] == "gemini",
                now=recorded.get("recorded_at", RECORDED_AT_DEFAULT),
            )
            report.append({"id": case["id"], "problems": score(case, outcome), **outcome})
    else:
        if not args.model:
            parser.error("--model or --replay")
        real = dd._call_claude if args.model == "claude" else dd._call_gemini
        budget = Budget(real, args.max_calls)
        recorded = {"model": args.model, "cases": {}, "recorded_at": time.time()}
        report = []
        for case in cases:
            if budget.used >= budget.max_calls:
                report.append({"id": case["id"], "problems": [], "status": "skipped_budget", "items": []})
                continue
            model = Recorder(budget)
            judge = Recorder(budget)
            search = Recorder(dd._search)
            outcome = run_case(case, model, judge, search, judge_is_gemini=args.model == "gemini")
            recorded["cases"][case["id"]] = {"model": model.outputs, "judge": judge.outputs, "search": search.outputs}
            report.append({"id": case["id"], "problems": score(case, outcome), **outcome})
        print(f"model_calls={budget.used}/{budget.max_calls}")
        if args.record:
            path = Path(args.record)
            path.parent.mkdir(parents=True, exist_ok=True)
            # 一整份寫成一行並標 privacy-safe-fixture：內容全是合成例句（git 隱私稽核逐行看這個標記）
            recorded["fixture"] = "privacy-safe-fixture"
            path.write_text(json.dumps(recorded, ensure_ascii=False) + "\n", encoding="utf-8")

    passed = sum(1 for entry in report if entry.get("status") != "skipped_budget" and not entry["problems"])
    ran = sum(1 for entry in report if entry.get("status") != "skipped_budget")
    for entry in report:
        mark = "ok " if not entry["problems"] else "BAD"
        if entry.get("status") == "skipped_budget":
            mark = "--"
        print(f"{mark} {entry['id']} {entry.get('status', '')} {entry['problems']} items={entry.get('items')}")
    print(f"passed={passed}/{ran}")
    return 0 if passed == ran else 1


if __name__ == "__main__":
    sys.exit(main())
