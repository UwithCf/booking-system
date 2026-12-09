"""定时任务：释放超时未签到的预约，并收尾已经结束的预约。

PythonAnywhere 的定时任务（Tasks 页面）是**付费功能**：2026-01-15 之后注册的
免费账号没有它，只有之前注册的老号还保留「每天一次」。付费版与老免费号填入：

    /home/<用户名>/.virtualenvs/<环境>/bin/python /home/<用户名>/<项目>/scripts/release_expired.py

新注册的免费号没有定时任务，替代办法是后台管理页的「立刻释放超时预约」按钮
（`POST /api/admin/release-expired`），它调用的是与这里同一组函数。

**释放的判据是「时段开始时间 + 宽限期」，不是「预约创建时间」。** 这一点
决定了这个脚本能不能低频运行：如果判据是创建时间，那么用户早上约了
晚上的位置，脚本半夜一跑就把它释放了，等于预约功能完全失效。按现在的
判据，一次运行只会释放「已经开始并且超过宽限期还没签到」的预约，下次
再跑也不会误伤未来的预约，所以低频率运行是安全的——只是被占用的名额
可能多等一会儿才归还。

除了释放，它还会把「已签到且时段已经结束」的预约标记为 `completed`。
这两件事都是「时间驱动的状态收尾」，必须跑在同一个定时任务里：漏掉
后者的话，签过到的预约会永远停在 `confirmed`，后台看着像「还没结束」，
而实际上人早就走了。

它只处理状态为 `confirmed` 的预约；已取消的、已经收过尾的都不动。

顺带清理过期的登录失败记录（`login_attempt`）。这件事必须挂在这个已有
的定时任务里：`purge_old_attempts()` 不调用也不影响**正确性**（查询带了
时间下界），但表只增不减，会一直长下去。给它单独建一个定时任务没有意义，
反正这里每次都会连同一个库。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.db import connect
from app.services.auth import purge_old_attempts
from app.services.booking import complete_finished, release_expired


def main() -> int:
    db_path = os.environ.get("BOOKING_DB", str(_ROOT / "instance" / "booking.sqlite3"))
    conn = connect(db_path)
    try:
        released = release_expired(conn)
        completed = complete_finished(conn)
        purged = purge_old_attempts(conn)
        print(
            f"已释放 {released} 个超时预约，已结束 {completed} 个到期预约，"
            f"已清理 {purged} 条过期登录失败记录"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
