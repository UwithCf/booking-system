"""定时任务：释放超时未签到的预约。

PythonAnywhere 免费版支持「每天一次」的定时任务（Tasks 页面），
填入：

    /home/<用户名>/.virtualenvs/<环境>/bin/python /home/<用户名>/<项目>/scripts/release_expired.py

注意：免费版只能每天跑一次，这意味着名额最长可能被占 24 小时。
真实使用建议：
- 用 PythonAnywhere 付费版（支持 hourly task），或
- 部署到支持 cron 的机器（VPS / Railway worker）

如果暂时只能每天跑一次，也可以在有用户访问时顺带触发（见下方
`maybe_run()`），但要小心别让每个请求都跑一次全表扫描。
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import os  # noqa: E402

from app.db import connect  # noqa: E402
from app.services.booking import release_expired  # noqa: E402


def main() -> int:
    db_path = os.environ.get("BOOKING_DB", str(_ROOT / "instance" / "booking.sqlite3"))
    conn = connect(db_path)
    try:
        count = release_expired(conn)
        print(f"已释放 {count} 个超时预约")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
