"""每日重點整理：送出時的認領、重查、排版（digest_send）。例句全是合成的。"""

import pytest

import digest_send as dsend
import digest_store as ds
import memory

G = "G-family"
_REAL_PAUSED_ROLES = dsend.paused_roles
_REAL_OUTBOUND_OK = dsend._outbound_ok


@pytest.fixture(autouse=True)
def _digest_on(monkeypatch):
    monkeypatch.setenv(dsend.MODE_ENV, "on")
    monkeypatch.setattr(dsend, "paused_roles", lambda group: set())
    monkeypatch.setattr(dsend, "_outbound_ok", lambda text: True)


def _item(text="回診", src=("m1",), cat="schedule", **extra):
    item = {
        "cat": cat, "text": text, "when_day": "2026-12-23", "when_time": "15:00",
        "said_day": "2026-12-22", "labels": ["成員甲"], "src_ids": list(src),
        "quoted_ids": [], "parent_roles": [], "source_org": "", "state": ds.PENDING,
    }
    item.update(extra)
    return item


def _commit(items, day="2026-12-22"):
    assert ds.claim_run(G, day, 0, 2_000_000_000)
    ds.commit_run(G, day, items, model="claude")


def _states():
    with memory._lock, memory._conn() as c:
        return [tuple(r) for r in c.execute("SELECT text, state, reason FROM digest_items ORDER BY id")]


def test_off_or_dry_run_never_touches_the_db(monkeypatch):
    calls = []
    monkeypatch.setattr(ds, "has_pending", lambda group: calls.append(group) or True)
    for value in ("", "off", "dry_run", "On ", "typo"):
        monkeypatch.setenv(dsend.MODE_ENV, value)
        if value.strip().lower() == "on":
            continue
        assert dsend.take(G) is None
    assert calls == []


def test_format_line_computes_weekday_and_speaker():
    line = dsend.format_line(_item(text="回診，記得帶健保卡"))
    assert line == "・12/23（三） 15:00 回診，記得帶健保卡（成員甲，12/22 說）"  # privacy-safe-fixture


def test_render_groups_by_category_in_fixed_order():
    text = dsend.render([_item(text="買牛奶", cat="ask"), _item(text="回診", cat="schedule")])
    assert text.index("📅 行程與約定") < text.index("🙋 要回應或去做的事")
    assert text.startswith("📌 今日重點（12/22）")


def test_render_header_spans_days():
    text = dsend.render([_item(said_day="2026-12-20"), _item(said_day="2026-12-22")])
    assert text.startswith("📌 今日重點（12/20–12/22）")


def test_take_claims_renders_and_settles_sent():
    _commit([_item(text="回診"), _item(text="買牛奶", cat="ask", src=("m2",))])
    claim = dsend.take(G)
    assert claim is not None
    assert "回診" in claim.text and "買牛奶" in claim.text
    dsend.settle(claim, ds.SENT)
    assert [s for _t, s, _r in _states()] == [ds.SENT, ds.SENT]
    assert dsend.take(G) is None


def test_partial_unsent_drops_only_that_item():
    _raw("m7", "我週六要去動小手術", 1000)
    _raw("m9", "週六誰可以幫忙載貨", 1001)
    _commit([_item(text="週六小手術", src=("m7",)), _item(text="週六幫忙載貨", src=("m9",))])
    ds.record_unsent(G, "m7")
    claim = dsend.take(G)
    assert "週六幫忙載貨" in claim.text
    assert "小手術" not in claim.text
    assert _states()[0][1:] == (ds.WITHDRAWN, "source_unsent")


def test_item_whose_quoted_message_was_unsent_is_dropped():
    _commit([_item(text="下週開刀", src=("m2",), quoted_ids=["m1"])])
    ds.record_unsent(G, "m1")
    assert dsend.take(G) is None
    assert _states()[0][1:] == (ds.WITHDRAWN, "source_unsent")


def test_pause_after_producing_is_honoured_at_send_time(monkeypatch):
    _commit([_item(text="回診", cat="health", parent_roles=["爸爸"]), _item(text="買牛奶", cat="ask")])
    monkeypatch.setattr(dsend, "paused_roles", lambda group: {"爸爸"})
    claim = dsend.take(G)
    assert "回診" not in claim.text
    assert _states()[0][1:] == (ds.WITHDRAWN, "health_paused")


def test_unreadable_health_state_keeps_health_items_waiting(monkeypatch):
    _commit([_item(text="回診", cat="health", parent_roles=["媽媽"])])
    monkeypatch.setattr(dsend, "paused_roles", lambda group: None)
    assert dsend.take(G) is None
    assert _states()[0][1] == ds.PENDING


def test_items_without_parent_roles_ignore_pause(monkeypatch):
    _commit([_item(text="週六聚餐", cat="schedule")])
    monkeypatch.setattr(dsend, "paused_roles", lambda group: {"爸爸"})
    assert "週六聚餐" in dsend.take(G).text


def test_health_item_filed_as_schedule_is_still_withheld(monkeypatch):
    """計畫第 2 輪 P2：模型把回診歸成行程，job 仍記了家長角色，送出時照樣擋。"""
    _commit([_item(text="週四下午兩點回診", cat="schedule", parent_roles=["爸爸"])])
    monkeypatch.setattr(dsend, "paused_roles", lambda group: {"爸爸"})
    assert dsend.take(G) is None
    assert _states()[0][1:] == (ds.WITHDRAWN, "health_paused")


def test_overflow_is_never_claimed():
    _commit([_item(text=f"事項{i}" + "字" * 30, src=(f"m{i}",)) for i in range(40)])
    claim = dsend.take(G, max_utf16=400)
    assert claim is not None
    assert dsend.utf16_len(claim.text) <= 400
    states = [s for _t, s, _r in _states()]
    assert states.count(ds.SENDING) == len(claim.item_ids)
    assert states.count(ds.PENDING) == 40 - len(claim.item_ids)


def test_failed_outbound_check_rejects_only_that_item(monkeypatch):
    _commit([_item(text="壞的"), _item(text="好的", src=("m2",))])
    monkeypatch.setattr(dsend, "_outbound_ok", lambda text: "壞的" not in text)
    claim = dsend.take(G)
    assert "好的" in claim.text
    assert _states()[0][1:] == (ds.REJECTED, "outbound_check")


def test_settle_twice_counts_once():
    _commit([_item()])
    claim = dsend.take(G)
    dsend.settle(claim, ds.UNCERTAIN)
    dsend.settle(claim, ds.PENDING)
    assert _states()[0][1] == ds.UNCERTAIN


def test_two_takes_never_share_items():
    _commit([_item(text="甲事"), _item(text="乙事", src=("m2",))])
    first = dsend.take(G)
    second = dsend.take(G)
    assert first is not None
    assert second is None


def test_concurrent_takes_send_only_one_digest():
    """計畫第 2 輪 P13：同一秒兩則留言，只有一則帶得到重點。"""
    import threading

    _commit([_item(text=f"事項{i}", src=(f"m{i}",)) for i in range(12)])
    barrier = threading.Barrier(2)
    results = []
    original = ds.preview_pending

    def slow_preview(group):
        rows = original(group)
        barrier.wait(timeout=5)
        return rows

    import pytest as _pytest

    mp = _pytest.MonkeyPatch()
    mp.setattr(ds, "preview_pending", slow_preview)
    try:
        threads = [threading.Thread(target=lambda: results.append(dsend.take(G))) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        mp.undo()
    sent = [claim for claim in results if claim is not None]
    assert len(sent) == 1
    assert [s for _t, s, _r in _states()].count(ds.SENDING) == len(sent[0].item_ids)


def _raw(message_id, text, created_at):
    with memory._lock, memory._conn() as c:
        c.execute(
            "INSERT INTO raw_messages(group_id, message_id, user_id, text, created_at) VALUES (?, ?, ?, ?, ?)",
            (G, message_id, "U1", text, created_at),
        )


def test_later_unsent_message_not_listed_as_source_still_withdraws_item():
    """計畫第 2 輪 P1：甲說要動手術（7）、乙說載他去（9），條目 src 只填 9；之後 7 被收回。"""
    _raw("m7", "我週六要去動小手術", 1000)
    _raw("m9", "週六我載你去", 1001)
    _commit([_item(text="週六甲動小手術，乙載去", src=("m9",))])
    ds.record_unsent(G, "m7")
    assert dsend.take(G) is None
    assert _states()[0][1:] == (ds.WITHDRAWN, "source_unsent")


def test_later_unsent_unrelated_message_does_not_withdraw():
    _raw("m7", "哈哈好可愛的貓", 1000)
    _raw("m9", "週六幫忙載貨", 1001)
    _commit([_item(text="週六誰可以幫忙載貨", src=("m9",))])
    ds.record_unsent(G, "m7")
    assert "載貨" in dsend.take(G).text


def test_later_unsent_message_already_purged_withdraws_conservatively():
    _commit([_item(text="週六誰可以幫忙載貨", src=("m9",))])
    ds.record_unsent(G, "gone")
    assert dsend.take(G) is None
    assert _states()[0][1] == ds.WITHDRAWN


def test_unsent_before_item_was_made_is_ignored(monkeypatch):
    _raw("m7", "週六幫忙載貨嗎", 1000)
    ds.record_unsent(G, "m7")
    with memory._lock, memory._conn() as c:
        c.execute("UPDATE digest_unsent SET unsent_at = 1")
    _commit([_item(text="週六誰可以幫忙載貨", src=("m9",))])
    assert "載貨" in dsend.take(G).text


def test_a_combined_digest_that_fails_the_check_still_sends_what_it_can(monkeypatch):
    """事後審查 I5／N2：合起來過不了送出前檢查時，少一條再試；不能每次都選同一批、永遠卡住。"""
    _commit([_item(text="回診"), _item(text="買牛奶", cat="ask", src=("m2",)), _item(text="載貨", cat="ask", src=("m3",))])
    monkeypatch.setattr(dsend, "_outbound_ok", lambda text: text.count("・") <= 1)
    claim = dsend.take(G)
    assert claim is not None and len(claim.item_ids) == 1
    dsend.settle(claim, "sent")
    second = dsend.take(G)
    assert second is not None and len(second.item_ids) == 1 and second.item_ids != claim.item_ids


def test_a_single_item_that_fails_only_when_rendered_alone_is_rejected_not_stuck(monkeypatch):
    _commit([_item(text="回診")])
    calls = []
    monkeypatch.setattr(dsend, "_outbound_ok", lambda text: calls.append(text) or len(calls) == 1)
    assert dsend.take(G) is None
    assert [state for _, state, _ in _states()] == [ds.REJECTED]


def test_items_waiting_on_unreadable_pause_state_do_not_block_the_queue(monkeypatch):
    """事後審查 N2：讀不到家長狀態的健康條目留著，但不能擋住後面可送的條目。"""
    health = [_item(text=f"回診{n}", cat="health", src=(f"h{n}",), parent_roles=["爸爸"]) for n in range(dsend.CLAIM_LIMIT)]
    _commit(health + [_item(text="買牛奶", cat="ask", src=("m9",))])
    monkeypatch.setattr(dsend, "paused_roles", lambda group: None)
    claim = dsend.take(G)
    assert claim is not None and "買牛奶" in claim.text and "回診" not in claim.text


def _commit_window(items, start, end, day="2026-12-22"):
    assert ds.claim_run(G, day, start, end)
    ds.commit_run(G, day, items, model="claude")


def test_unsent_message_the_bot_never_stored_only_affects_recent_windows():
    """反例席 I6、正確性席 N1：bot 沒收到的那則被收回，只撤掉收回期限內那幾次整理的條目。"""
    import time as _time

    now = int(_time.time())
    old_end = now - dsend.UNSEND_MAX_AGE_SECONDS - 60
    _commit_window([_item(text="舊的一條", src=("m1",))], old_end - 86400, old_end, day="2026-12-01")
    _commit_window([_item(text="新的一條", src=("m2",))], now - 3600, now, day="2026-12-22")
    ds.record_unsent(G, "never-stored")
    claim = dsend.take(G)
    assert claim is not None and "舊的一條" in claim.text and "新的一條" not in claim.text
    assert ("新的一條", ds.WITHDRAWN, "source_unsent") in _states()


def test_label_brackets_are_not_doubled():
    """正確性席 N10。"""
    line = dsend.format_line(_item(text="社區大掃除", labels=["（不確定是誰）"]))
    assert "（（" not in line and "（不確定是誰，12/22 說）" in line


def test_labels_with_links_or_phone_numbers_are_not_shown():
    """安全席 F10。"""
    for label in ("line.me/ti/abc", "小明0900000000", "https://x.example"):
        line = dsend.format_line(_item(text="社區大掃除", labels=[label]))
        assert label not in line and "不確定是誰" in line


def test_real_pause_state_withholds_parent_health_items(monkeypatch):
    """替代席 I7、正確性席 N11：不換替身，真的讀 consent 表的暫停狀態。"""
    import time as _time

    import parent_health_db

    monkeypatch.setattr(dsend, "paused_roles", _REAL_PAUSED_ROLES)
    parent_health_db.set_consent(G, "爸爸", "paused", user_id="UDAD", changed_by="UDAD", now=_time.time())
    _commit([_item(text="抽血", cat="health", parent_roles=["爸爸"]), _item(text="買牛奶", cat="ask", src=("m2",))])
    claim = dsend.take(G)
    assert claim is not None and "買牛奶" in claim.text and "抽血" not in claim.text
    assert ("抽血", ds.WITHDRAWN, "health_paused") in _states()


def test_real_outbound_check_accepts_a_normal_digest(monkeypatch):
    """替代席 I7：至少一個不換替身的送出前檢查。"""
    monkeypatch.setattr(dsend, "_outbound_ok", _REAL_OUTBOUND_OK)
    assert dsend._outbound_ok(dsend.render([_item(text="社區大掃除")]))
    _commit([_item(text="社區大掃除")])
    claim = dsend.take(G)
    assert claim is not None and "社區大掃除" in claim.text


def test_any_parent_item_is_withheld_when_either_parent_is_paused(monkeypatch):
    """D18 ①：送出時任一位家長暫停中就不送看不出是誰的健康條目。"""
    monkeypatch.setattr(dsend, "paused_roles", lambda group: {"媽媽"})
    _commit([_item(text="回診", cat="health", parent_roles=[dsend.ANY_PARENT]), _item(text="買牛奶", cat="ask", src=("m2",))])
    claim = dsend.take(G)
    assert claim is not None and "買牛奶" in claim.text and "回診" not in claim.text
    assert ("回診", ds.WITHDRAWN, "health_paused") in _states()
