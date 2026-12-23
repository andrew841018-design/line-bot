"""每日重點整理的資料表（digest_store）。例句全是合成的。"""

import threading
import time

import pytest

import digest_store as ds
import memory

G = "G-family"


def _item(text="回診", src=("m1",), cat="schedule", **extra):
    item = {
        "cat": cat,
        "text": text,
        "when_day": "2026-12-23",
        "when_time": "15:00",
        "said_day": "2026-12-22",
        "labels": ["成員甲"],
        "src_ids": list(src),
        "quoted_ids": [],
        "parent_roles": [],
        "source_org": "",
        "state": ds.PENDING,
    }
    item.update(extra)
    return item


def _commit(items, day="2026-12-22"):
    assert ds.claim_run(G, day, 0, 100)
    ds.commit_run(G, day, items, model="claude")


def _states():
    with memory._lock, memory._conn() as c:
        return [row[0] for row in c.execute("SELECT state FROM digest_items ORDER BY id")]


def test_same_day_runs_only_once():
    assert ds.claim_run(G, "2026-12-22", 100, 200) is True
    assert ds.claim_run(G, "2026-12-22", 100, 200) is False


def test_failed_day_can_run_again_and_does_not_move_the_window():
    assert ds.claim_run(G, "2026-12-22", 100, 200)
    ds.fail_run(G, "2026-12-22")
    assert ds.last_window_end(G) is None
    assert ds.claim_run(G, "2026-12-22", 100, 200) is True


def test_window_moves_only_after_commit():
    ds.claim_run(G, "2026-12-21", 0, 100)
    ds.commit_run(G, "2026-12-21", [], model="claude")
    ds.claim_run(G, "2026-12-22", 100, 200)
    assert ds.last_window_end(G) == 100
    ds.fail_run(G, "2026-12-22")
    assert ds.last_window_end(G) == 100


def test_crash_before_commit_leaves_no_items_and_no_window_move():
    ds.claim_run(G, "2026-12-22", 100, 200)

    def boom():
        raise RuntimeError("killed")

    with pytest.raises(RuntimeError):
        ds.commit_run(G, "2026-12-22", [_item()], model="claude", _before_commit=boom)
    assert _states() == []
    assert ds.last_window_end(G) is None


def test_stale_claimed_run_becomes_failed_and_can_rerun():
    ds.claim_run(G, "2026-12-22", 100, 200, now=1000)
    assert ds.fail_stale_runs(G, now=1000 + ds.STALE_RUN_SECONDS + 1) == 1
    assert ds.counts(G)["failed_streak"] == 1
    assert ds.claim_run(G, "2026-12-22", 100, 200) is True


def test_commit_refuses_when_run_was_already_failed():
    ds.claim_run(G, "2026-12-22", 100, 200, now=1000)
    ds.fail_stale_runs(G, now=1000 + ds.STALE_RUN_SECONDS + 1)
    with pytest.raises(RuntimeError):
        ds.commit_run(G, "2026-12-22", [_item()], model="claude")
    assert _states() == []


def _claim(group, token, limit):
    """正式路徑的認領：先唯讀選最舊的幾條，再用 claim_ids 全有或全無地認領（事後審查正確性席 N7）。"""
    picked = ds.preview_pending(group)[:limit]
    if not picked:
        return []
    if not ds.claim_ids(group, [item["id"] for item in picked], token):
        return []
    return picked


def test_claim_hands_each_item_to_one_reply_only():
    _commit([_item()])
    first = _claim(G, "tok-a", 5)
    second = _claim(G, "tok-b", 5)
    assert len(first) == 1
    assert first[0]["src_ids"] == ["m1"]
    assert second == []


def test_concurrent_claims_never_share_an_item():
    _commit([_item(text=f"事項{i}", src=(f"m{i}",)) for i in range(6)])
    results = {}

    def grab(token):
        results[token] = _claim(G, token, 5)

    threads = [threading.Thread(target=grab, args=(f"tok-{n}",)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = [item["id"] for items in results.values() for item in items]
    assert ids and len(ids) == len(set(ids))
    with memory._lock, memory._conn() as c:
        sending = c.execute("SELECT COUNT(*) FROM digest_items WHERE state = ?", (ds.SENDING,)).fetchone()[0]
    assert sending == len(ids)


def test_oldest_day_goes_first():
    _commit([_item(text="前一天")], day="2026-12-21")
    ds.claim_run(G, "2026-12-22", 100, 200)
    ds.commit_run(G, "2026-12-22", [_item(text="後一天")], model="claude")
    claimed = _claim(G, "tok", 1)
    assert [item["text"] for item in claimed] == ["前一天"]


def test_released_item_goes_back_only_for_the_same_claim():
    _commit([_item()])
    item = _claim(G, "tok-a", 5)[0]
    assert ds.settle_item(item["id"], "tok-other", ds.PENDING) is False
    assert ds.settle_item(item["id"], "tok-a", ds.PENDING) is True
    assert _states() == [ds.PENDING]


def test_stale_sending_becomes_uncertain_and_is_never_claimed_again():
    _commit([_item()])
    item = _claim(G, "tok-a", 5)[0]
    later = time.time() + ds.STALE_SENDING_SECONDS + 1
    assert ds.fence_stale_sending(G, now=later) == 1
    assert _states() == [ds.UNCERTAIN]
    assert _claim(G, "tok-b", 5) == []
    # 原本的回覆遲來的結算不能把 uncertain 改回去
    assert ds.settle_item(item["id"], "tok-a", ds.PENDING) is False
    assert _states() == [ds.UNCERTAIN]


def test_sent_item_is_not_sent_again():
    _commit([_item()])
    item = _claim(G, "tok", 5)[0]
    assert ds.settle_item(item["id"], "tok", ds.SENT)
    assert _claim(G, "tok2", 5) == []
    assert ds.has_pending(G) is False


def test_rejected_items_are_kept_but_never_claimed():
    _commit([_item(state=ds.REJECTED, reason="outbound_check")])
    assert _claim(G, "tok", 5) == []
    assert _states() == [ds.REJECTED]


def test_purge_keeps_pending_and_sending():
    _commit([_item(text="待送"), _item(text="已送")])
    for item in _claim(G, "tok", 5):
        if item["text"] == "已送":
            ds.settle_item(item["id"], "tok", ds.SENT)
        else:
            ds.settle_item(item["id"], "tok", ds.PENDING)
    ds.purge(now=time.time() + ds.KEEP_SETTLED_SECONDS + 10)
    assert _states() == [ds.PENDING]


def test_counts_report_oldest_pending_day_without_text():
    _commit([_item()], day="2026-12-20")
    result = ds.counts(G)
    assert result[ds.PENDING] == 1
    assert result["oldest_pending_day"] == "2026-12-20"
    assert "text" not in result


def test_claim_ids_is_all_or_nothing_when_one_item_was_closed():
    """正確性席 N7：其中一條已被收回（close_pending）時，整批不認領、也不留 sending。"""
    _commit([_item(text="甲", src=("m1",)), _item(text="乙", src=("m2",))])
    picked = ds.preview_pending(G)
    assert ds.close_pending(picked[0]["id"], ds.WITHDRAWN, "source_unsent")
    assert ds.claim_ids(G, [item["id"] for item in picked], "tok") is False
    assert sorted(_states()) == sorted([ds.WITHDRAWN, ds.PENDING])


def test_purge_forgets_old_late_message_times():
    """修完再審第 2 輪 B6：重送訊息的說話時間只留到紀錄期限。"""
    old = int(time.time()) - 200 * 86400
    assert ds.record_said_at(G, "m-old", old, now=old + 3600)
    recent = int(time.time()) - 7200
    assert ds.record_said_at(G, "m-recent", recent)
    ds.purge()
    assert ds.said_times(G) == {"m-recent": recent}
