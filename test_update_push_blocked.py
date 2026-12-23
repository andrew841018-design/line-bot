"""更新公告被送出前檢查擋下時（2026-12-22）：不送、草稿移開、只通知一次，下一輪不重試。

改前（計畫 B 之前）：擋下的公告換成「送出前被擋下」那句推進群組，還回報已推出。
計畫 B 之後、這個修正之前：不送了，但草稿留著，每天 09:00 重試、每次都發 Discord。
"""

from __future__ import annotations

import pytest

# privacy-safe-fixture（合成例句）
BLOCKED_DRAFT = "咪寶更新：明天帶最新資料 3 份去辦事處"


@pytest.fixture
def update_push(tmp_path, monkeypatch):
    import line_bot_update_push as lup
    import line_push_client
    import output_validator

    # 前提：這句真的會被一般送出前檢查擋下（不是家人原話的來源）
    assert not output_validator.validate_outbound_text(BLOCKED_DRAFT).ok

    draft = tmp_path / "pending_line_push.txt"
    draft.write_text(BLOCKED_DRAFT)
    monkeypatch.setattr(lup, "PENDING_FILE", draft)
    # 2026-12-23（事後審查 BP10）：被擋的草稿放 BLOCKED_DIR、檔名帶時間；舊常數 BLOCKED_FILE 也指到 tmp，
    # 在舊碼上跑這些測試時不會寫進工作目錄
    monkeypatch.setattr(lup, "BLOCKED_DIR", tmp_path, raising=False)
    monkeypatch.setattr(lup, "BLOCKED_FILE", tmp_path / "line_push_blocked.txt", raising=False)
    monkeypatch.setattr(lup, "GROUP_ID", "G1")
    monkeypatch.setattr(lup, "_get_line_token", lambda: "token")
    monkeypatch.setattr(line_push_client, "line_access_token", lambda fallback_token=None: "token")

    class NoNetwork:
        def post(self, *_args, **_kwargs):
            raise AssertionError("a blocked announcement must not reach LINE")

    # conftest 把沒帶 session 的推播換成只記錄的替身；帶 session 才走真的 push_messages（含送出前檢查）
    real_push_text = line_push_client.push_text
    monkeypatch.setattr(lup, "push_text", lambda to, text, **kw: real_push_text(to, text, session=NoNetwork(), **kw))
    sent: list[str] = []
    monkeypatch.setattr(lup, "_notify_discord", lambda msg: sent.append(msg))
    return lup, draft, tmp_path, sent


def _parked(folder):
    return sorted(folder.glob("line_push_blocked*.txt"))


def test_blocked_announcement_is_parked_and_alerted_once(update_push):
    lup, draft, folder, sent = update_push

    assert lup.main() == 1  # 沒送出，照實回報
    assert not draft.exists()  # 草稿移開：明天不會再試
    [blocked] = _parked(folder)
    assert blocked.read_text() == BLOCKED_DRAFT  # 內容原封不動留著給人改
    assert len(sent) == 1
    assert "擋下" in sent[0] and "沒有送出" in sent[0]
    assert blocked.name in sent[0]  # 通知寫出實際的檔名
    assert "pending" not in sent[0].lower()  # 同 test_discord_pending_disabled 的 Discord 用字

    assert lup.main() == 0  # 下一輪：沒有草稿，不重試、不再通知
    assert len(sent) == 1


def test_a_second_blocked_draft_does_not_overwrite_the_first(update_push):
    """事後審查 BP10（2026-12-23）：以前固定檔名、`replace` 會蓋掉還沒處理的上一份被擋草稿。"""
    lup, draft, folder, sent = update_push
    second = "咪寶更新：下週帶完整資料 2 份去辦事處"  # privacy-safe-fixture（合成例句）

    assert lup.main() == 1
    draft.write_text(second)  # 還沒處理第一份，另一份草稿又寫進來（同一秒內也一樣）
    assert lup.main() == 1

    assert sorted(path.read_text() for path in _parked(folder)) == sorted([BLOCKED_DRAFT, second])
    assert len(sent) == 2


def test_a_draft_that_cannot_be_moved_is_still_reported(update_push, monkeypatch):
    """搬移失敗（權限、磁碟）也要發 Discord、回 1，草稿留在原處。"""
    lup, draft, folder, sent = update_push
    missing = folder / "no-such-folder"
    monkeypatch.setattr(lup, "BLOCKED_DIR", missing, raising=False)
    monkeypatch.setattr(lup, "BLOCKED_FILE", missing / "line_push_blocked.txt", raising=False)

    assert lup.main() == 1

    assert draft.read_text() == BLOCKED_DRAFT
    assert len(sent) == 1
    assert "擋下" in sent[0] and "沒有送出" in sent[0]
    assert "pending" not in sent[0].lower()


def test_suppressed_push_is_still_a_line_push_error(monkeypatch):
    """新的例外是 LinePushError 的子類別：既有的 except LinePushError 照樣接得到。"""
    import line_push_client

    monkeypatch.setattr(line_push_client, "line_access_token", lambda fallback_token=None: "token")
    assert issubclass(line_push_client.LinePushSuppressed, line_push_client.LinePushError)
    with pytest.raises(line_push_client.LinePushSuppressed) as info:
        line_push_client.push_text("G1", BLOCKED_DRAFT, fallback_token="token", session=object())
    assert info.value.status_code == 400
