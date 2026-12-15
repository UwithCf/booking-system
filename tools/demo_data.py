"""演示数据库：为截图与人工验收准备一份「看起来像真在用」的数据。

与 `scripts/seed.py` 的区别：那个只建空房间和管理员，适合线上初始化；
这个会额外造学生、预约记录和不同状态，用于生成 README 截图。

用法：
    python tools/demo_data.py --db instance/demo.sqlite3
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.clock import local_now, local_today, now_text  # noqa: E402
from app.db import connect, init_db  # noqa: E402
from app.services import booking as booking_svc  # noqa: E402
from app.services.auth import register  # noqa: E402
from scripts.seed import ROOMS  # noqa: E402

# 仅用于本地演示库：每次运行都会先删库重建，跟线上初始化用的
# scripts/seed.py 没有任何关系。这些是公开的演示口令（README 与截图脚本依赖），
# 绝不要把 demo 库上传到公网或当作线上数据库使用。
DEMO_ADMIN_PASSWORD = "DemoAdmin2026!"

STUDENTS = [
    ("2023010101", "林知遥", "pass12345"),
    ("2023010102", "陈嘉禾", "pass12345"),
    ("2023010103", "周允行", "pass12345"),
    ("2023010104", "苏晚棠", "pass12345"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="生成演示数据库")
    parser.add_argument("--db", default=str(_ROOT / "instance" / "demo.sqlite3"))
    args = parser.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    init_db(db_path)

    conn = connect(db_path)
    try:
        with conn:
            for name, building, cap, kind, op, cl, note in ROOMS:
                conn.execute(
                    "INSERT OR IGNORE INTO room "
                    "(name, building, capacity, kind, open_period, close_period, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, building, cap, kind, op, cl, note),
                )
            # 第二栋楼的两个房间，让网格看起来更有实感
            conn.execute(
                "INSERT OR IGNORE INTO room (name, building, capacity, kind, open_period, "
                "close_period, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("C305 讨论室", "三教", 8, "study", 10, 20, "适合小组讨论"),
            )

        conn.close()
        conn = connect(db_path)
        with conn:
            # 演示库要立刻能截图，所以不打「必须改密」标记；线上库走 seed.py，
            # 那里创建的 admin 必须改密后才能用业务接口。
            register(
                conn,
                "admin",
                "系统管理员",
                DEMO_ADMIN_PASSWORD,
                role="admin",
                must_change_password=False,
            )
            for no, name, pwd in STUDENTS:
                register(conn, no, name, pwd)

        # 造预约：把今天与明天的若干时段填成不同状态
        users = {
            r["student_no"]: r["id"] for r in conn.execute('SELECT id, student_no FROM "user"')
        }
        rooms = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM room")}
        days = [(local_today() + timedelta(days=i)).isoformat() for i in range(2)]

        # 只在「还没开始」的时段里造数据。今天的早班时段此刻已经过去了，
        # 服务层会以 past_period 拒绝——直接按现在的时间过滤，比事后补救干净。
        now = local_now()
        candidates = []
        for room in conn.execute("SELECT * FROM room WHERE active = 1 ORDER BY kind, name"):
            for day in days:
                for period in range(room["open_period"], room["close_period"]):
                    start = datetime.combine(date.fromisoformat(day), time()) + timedelta(
                        hours=period
                    )
                    if start > now:
                        candidates.append((room["id"], room["name"], day, period))

        # 优先填今天剩下的时段，其次明天，这样首页网格看起来是「正在被使用」的
        candidates.sort(key=lambda c: (c[2], c[3], c[1]))
        for i, (room_id, room_name, day, period) in enumerate(candidates[:14]):
            no = STUDENTS[i % len(STUDENTS)][0]
            try:
                booking_svc.book(conn, users[no], room_id, day, period)
            except booking_svc.BookingError as exc:
                print(f"  跳过 {no} {room_name} {day} {period}: {exc.code}")

        # 造一个已取消的记录；若最早/最晚预约已开始，再补一条签到记录，让状态色块都出现。
        first = conn.execute(
            "SELECT id FROM booking WHERE status = 'confirmed' ORDER BY id LIMIT 1"
        ).fetchone()
        if first:
            conn.execute(
                "UPDATE booking SET status = 'cancelled', close_reason = 'user_cancelled' "
                "WHERE id = ?",
                (first["id"],),
            )
        # 只给已经开始的预约写签到时间；候选时段全是未来时段，直接写会造出
        # 「未到时间就签到」的不合法状态。当前时间没有进行中的演示时段时跳过。
        second = conn.execute(
            "SELECT id, day, period FROM booking WHERE status = 'confirmed' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if second:
            start = datetime.combine(date.fromisoformat(second["day"]), time()) + timedelta(
                hours=second["period"]
            )
            if start <= now:
                conn.execute(
                    "UPDATE booking SET checked_in_at = ? WHERE id = ?",
                    (now_text(now), second["id"]),
                )

        total = conn.execute("SELECT COUNT(*) c FROM booking").fetchone()["c"]
        print(f"演示库已生成: {db_path}")
        print(f"  房间 {len(rooms) + 1} 个 · 学生 {len(STUDENTS)} 名 · 预约 {total} 条")
        print(f"  管理员 admin / {DEMO_ADMIN_PASSWORD} · 学生 2023010101 / pass12345")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
