"""定时任务：释放超时未签到的预约，并收尾已经结束的预约。

PythonAnywhere 的定时任务（Tasks 页面）是**付费功能**：2026-01-15 之后注册的
免费账号没有它，只有之前注册的老号还保留「每天一次」。付费版与老免费号填入：

    /home/<用户名>/.virtualenvs/<环境>/bin/python /home/<用户名>/<项目>/scripts/release_expired.py \
        --db /home/<用户名>/<项目>/instance/booking.sqlite3

数据库路径的优先级：`--db` 参数 > `BOOKING_DB` 环境变量 > 默认
`<项目>/instance/booking.sqlite3`。Windows 计划任务 / PythonAnywhere Tasks 的
shell 不会自动继承 Web App 里的环境变量，自定义了 `BOOKING_DB` 时必须显式传
`--db`（或 `BOOKING_DB=...`）。**脚本拒绝在数据库文件不存在或缺少必要表时
继续运行**：`sqlite3.connect` 默认会自动新建一个空文件，随后的查询只会报
`no such table`，看起来像代码坏了，实际是连错了库——现在会在建连接之前就
明确报错并非零退出，不留下空库。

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

import argparse
import os
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.db import connect
from app.services.auth import purge_old_attempts
from app.services.booking import complete_finished, release_expired

# 脚本与后台按钮跑的三件事依赖这些表；缺任何一张都说明连到了空库/错库。
REQUIRED_TABLES = ("user", "booking", "login_attempt", "slot", "room", "setting")


def resolve_db_path(db_arg: str | None = None) -> Path:
    """按 `--db` > `BOOKING_DB` > 默认路径的优先级确定数据库文件。"""
    if db_arg:
        return Path(db_arg).expanduser()
    from_env = os.environ.get("BOOKING_DB")
    if from_env:
        return Path(from_env).expanduser()
    return _ROOT / "instance" / "booking.sqlite3"


def validate_db(path: Path) -> str | None:
    """检查数据库文件存在且包含必要的表。

    返回错误说明；没问题时返回 None。这里必须用只读连接，且在任何
    `connect()` 之前完成——`sqlite3.connect` 会悄悄创建不存在的空文件。
    """
    if not path.exists():
        return f"数据库文件不存在: {path}（不会自动创建空库；请检查 --db 或 BOOKING_DB）"
    if not path.is_file():
        return f"数据库路径不是文件: {path}"
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return f"无法读取数据库 {path}: {exc}"
    present = {row[0] for row in rows}
    missing = [name for name in REQUIRED_TABLES if name not in present]
    if missing:
        return f"数据库 {path} 缺少必要的表: {', '.join(missing)}（是否连到了空库或错的库？）"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="释放超时未签到的预约并收尾已结束的预约")
    parser.add_argument(
        "--db",
        default=None,
        help="数据库文件路径；不传时依次取 BOOKING_DB 环境变量、默认 instance/booking.sqlite3",
    )
    args = parser.parse_args(argv)
    db_path = resolve_db_path(args.db)
    error = validate_db(db_path)
    if error:
        print(f"[错误] {error}", file=sys.stderr)
        return 2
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
