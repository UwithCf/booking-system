"""定时任务：释放超时未签到的预约。

PythonAnywhere 免费版支持「每天一次」的定时任务（Tasks 页面），
填入：

    /home/<用户名>/.virtualenvs/<环境>/bin/python /home/<用户名>/<项目>/scripts/release_expired.py

注意：免费版只能每天跑一次，这意味着名额最长可能被多占一天。
真实使用建议：
- 用 PythonAnywhere 付费版（支持 hourly task），或
- 部署到支持 cron 的机器（VPS / Railway worker）

**释放的判据是「时段开始时间 + 宽限期」，不是「预约创建时间」。** 这一点
决定了这个脚本能不能每天只跑一次：如果判据是创建时间，那么用户早上约了
晚上的位置，脚本半夜一跑就把它释放了，等于预约功能完全失效。按现在的
判据，一次运行只会释放「已经开始并且超过宽限期还没签到」的预约，下次
再跑也不会误伤未来的预约，所以低频率运行是安全的——只是被占用的名额
可能多等一会儿才归还。

它只释放状态为 `confirmed` 且从没签到过的预约；已取消、已签到的都不动。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.db import connect
from app.services.booking import release_expired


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
