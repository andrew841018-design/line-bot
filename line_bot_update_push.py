"""LINE bot 累積更新公告自動推播（launchd 每天觸發）。

設計：
- 讀 `pending_line_push.txt`（accumulated 更新內容草稿）
- 試 LINE push：
    - 200 → 清空 pending 檔 + Discord DM 通知 Andrew「終於推出去了」
    - 429（月配額爆）→ 留 pending 檔，明天自動重試
    - 被送出前檢查擋下（2026-12-22）→ 草稿移到 `line_push_blocked_<時間>.txt`、Discord 通知一次，不重試；
      搬不走時草稿留著、照樣通知（2026-12-23）
    - 其他錯誤 → log 警告，留 pending 檔
- 沒 pending 檔 / 空檔案 → no-op 直接離開
- 每天跑一次（09:00），月初 quota 重置那天會自動成功
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).parent
load_dotenv(BASE / ".env")
sys.path.insert(0, str(BASE))

from line_push_client import LinePushError, LinePushSuppressed, line_access_token, push_text  # noqa: E402

PENDING_FILE = BASE / "pending_line_push.txt"
# 被送出前檢查擋下的草稿放這裡（2026-12-22）。檔名帶時間（2026-12-23，事後審查 BP10）：固定檔名時，還沒處理的
# 上一份被擋草稿會被下一份蓋掉，兩個檔都在 .gitignore，救不回來。
BLOCKED_DIR = BASE
GROUP_ID = os.environ.get("LINE_ALLOWED_GROUP_ID") or os.environ.get(
    "ALLOWED_GROUP_ID", ""
)


def _get_line_token() -> str:
    """v3 stateless 優先，fallback long-lived。"""
    return line_access_token()


def _notify_discord(text: str) -> None:
    """成功/失敗都通知 Andrew Discord DM（不影響主流程）。"""
    try:
        from notify_discord import send_dm
        send_dm(text)
    except Exception:
        pass


def _blocked_path(now: datetime | None = None) -> Path:
    """這次被擋草稿要放的檔：line_push_blocked_YYYYMMDD-HHMMSS.txt；同一秒已有就加 -1、-2…，不覆蓋。"""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    candidate = BLOCKED_DIR / f"line_push_blocked_{stamp}.txt"
    suffix = 1
    while candidate.exists():
        candidate = BLOCKED_DIR / f"line_push_blocked_{stamp}-{suffix}.txt"
        suffix += 1
    return candidate


def main() -> int:
    if not PENDING_FILE.exists():
        print("[line_bot_update_push] no pending file, skip")
        return 0
    msg = PENDING_FILE.read_text().strip()
    if not msg:
        print("[line_bot_update_push] pending file empty, skip")
        return 0
    if not GROUP_ID:
        print("[line_bot_update_push] LINE_ALLOWED_GROUP_ID 未設定", file=sys.stderr)
        return 1
    token = _get_line_token()
    if not token:
        print("[line_bot_update_push] no LINE token", file=sys.stderr)
        return 1
    try:
        push_text(GROUP_ID, msg[:4900], timeout=15, fallback_token=token)
    except LinePushSuppressed:
        # 2026-12-22：公告被送出前檢查擋下，什麼都沒送。重試也一樣會被擋，所以把草稿移開、只通知一次，
        # 不每天 09:00 重試、重複通知；改寫後放回草稿檔，下一次排程就會推。
        blocked_file = _blocked_path()
        try:
            PENDING_FILE.replace(blocked_file)
        except OSError as move_error:
            # 2026-12-23（事後審查 BP10）：搬不走也要讓 Andrew 知道；草稿留在原處，下一次排程會再被擋、再通知。
            print(
                "[line_bot_update_push] blocked by outbound validation; "
                f"could not move the draft ({type(move_error).__name__})",
                file=sys.stderr,
            )
            _notify_discord(
                "⚠️ LINE 群更新公告被送出前檢查擋下，沒有送出。"
                f"草稿搬不走（{type(move_error).__name__}），還在原本的草稿檔；改寫前每次排程都會再擋、再通知。"
            )
            return 1
        print(f"[line_bot_update_push] blocked by outbound validation, moved draft to {blocked_file.name}")
        _notify_discord(
            "⚠️ LINE 群更新公告被送出前檢查擋下，沒有送出。"
            f"草稿已移到 {blocked_file.name}，改寫後放回原本的草稿檔，下一次排程會再推。"
        )
        return 1
    except LinePushError as e:
        if e.status_code == 429:
            # 月配額仍爆，明天再試
            print("[line_bot_update_push] 429 monthly quota exhausted, retry tomorrow")
            return 0
        # 其他狀態
        print(
            f"[line_bot_update_push] HTTP {e.status_code or 'ERR'}: {e.response_text[:200]}",
            file=sys.stderr,
        )
        _notify_discord(
            f"⚠️ LINE 群更新公告 push 失敗 HTTP {e.status_code or 'ERR'}：{e.response_text[:200]}"
        )
        return 1
    else:
        # 成功 → 清空 pending、通知 Andrew
        PENDING_FILE.unlink(missing_ok=True)
        head = msg.split("\n", 1)[0][:80]
        _notify_discord(
            f"✅ LINE 群更新公告已推出：\n首行：{head}\n（草稿檔已清空）"
        )
        print(f"[line_bot_update_push] OK pushed, cleared {PENDING_FILE.name}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
