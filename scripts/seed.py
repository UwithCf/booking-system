"""初始化数据库并写入示例数据。

用法：
    python scripts/seed.py                              # 建表 + 示例房间 + 管理员（随机初始密码）
    BOOKING_ADMIN_PASSWORD=强密码 python scripts/seed.py  # 用环境变量显式指定初始密码
    python scripts/seed.py --no-admin                   # 不建管理员

管理员账号 admin 的初始密码不再写死在代码/文档里：要么由
`BOOKING_ADMIN_PASSWORD` 显式给出，要么随机生成 24 位并**只打印一次**。
新建的管理员带「首次登录必须改密」标记。

老库升级：不需要重建管理员。`init_db()` 会自动把密码 hash 仍是旧默认值
`admin12345` 的管理员打上「必须改密」标记；已经改过密码的账号不受影响。
"""

from __future__ import annotations

import argparse
import os
import secrets
import string
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.db import connect, init_db
from app.services.auth import AuthError, register

DEFAULT_DB = _ROOT / "instance" / "booking.sqlite3"

ROOMS = [
    # (name, building, capacity, kind, open, close, note)
    ("A101 自习室", "一教", 30, "study", 8, 22, "配有插座"),
    ("A102 自习室", "一教", 24, "study", 8, 22, ""),
    ("B201 研讨间", "二教", 1, "study", 9, 21, "需整间预约"),
    ("实验楼 302", "实验楼", 1, "lab", 8, 18, "需穿实验服"),
]


def _initial_admin_password() -> tuple[str, str]:
    """返回 (初始密码, 来源说明)。绝不返回代码里写死的默认值。"""
    provided = os.environ.get("BOOKING_ADMIN_PASSWORD")
    if provided:
        return provided, "由环境变量 BOOKING_ADMIN_PASSWORD 指定"
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(24)), "随机生成，仅本次打印"


def main() -> int:
    parser = argparse.ArgumentParser(description="初始化预约系统数据库")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径")
    parser.add_argument("--no-admin", action="store_true", help="不创建管理员账号")
    args = parser.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    applied = init_db(db_path)
    print(f"数据库已初始化: {db_path}")
    # 老库升级时把补了哪些结构说出来。静默升级最坑的情况是「以为跑过了、
    # 其实连的是另一个库」，之后所有报错都指向 no such column。
    for line in applied:
        print(f"  已升级 {line}")
    if not applied:
        print("  库结构已是最新，无需升级")

    conn = connect(db_path)
    failed = False
    try:
        added = 0
        with conn:
            for name, building, cap, kind, op, cl, note in ROOMS:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO room "
                    "(name, building, capacity, kind, open_period, close_period, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, building, cap, kind, op, cl, note),
                )
                added += cur.rowcount
        print(
            f"房间: 新增 {added} 个，现有 {conn.execute('SELECT COUNT(*) c FROM room').fetchone()['c']} 个"
        )

        if not args.no_admin:
            exists = conn.execute('SELECT 1 FROM "user" WHERE role = ?', ("admin",)).fetchone()
            if exists:
                print("管理员已存在，跳过创建")
            else:
                password, source = _initial_admin_password()
                try:
                    register(
                        conn,
                        "admin",
                        "系统管理员",
                        password,
                        role="admin",
                        must_change_password=True,
                    )
                    print("管理员已创建: 学号 admin")
                    print(f"  初始密码: {password}（{source}）")
                    # 不要在这里用 ⚠ 之类的符号：中文 Windows 控制台默认是
                    # GBK 编码，打印非 GBK 字符会抛 UnicodeEncodeError，
                    # 让脚本在「已经建好管理员」之后以失败退出，
                    # 使用者会误以为整个初始化失败了。
                    print("  [注意] 该密码不再出现在文档里；首次登录会强制要求修改")
                except AuthError as exc:
                    print(f"创建管理员失败: {exc.message}")
                    print("  [错误] 未创建管理员：请先处理占用学号 admin 的账号后重新运行")
                    failed = True
    finally:
        conn.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
