"""变异测试：验证并发测试真的能抓到超卖缺陷。

用途
----
测试全绿不代表测试有效。如果并发测试写错了（比如实际没并发、或者
断言太松），把生产代码改坏它照样绿。

本项目验证过程中有个重要发现：只把「原子条件更新」换成 check-then-act
**不会**导致测试变红 —— 因为 `BEGIN IMMEDIATE` 已经在事务开始就取得
写锁，所有写事务被完全串行化，中间那句 SELECT 读到的必然是最新值。
也就是说并发正确性实际由两层保证：

  第 1 层：`BEGIN IMMEDIATE`          串行化所有写事务
  第 2 层：`UPDATE ... WHERE 条件`     原子判断+自增

所以变异必须**同时**拆掉两层，才能构造出真实的竞态。脚本按这个前提
做变异，如果测试仍然绿，说明测试无效。

运行：python tools/mutation_check.py
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOOKING = PROJECT_ROOT / "app" / "services" / "booking.py"
DB = PROJECT_ROOT / "app" / "db.py"

# --- 变异 1：拆掉第 2 层（原子条件更新 → check-then-act） ---
BOOKING_CORRECT = '''        cur = conn.execute(
            """
            UPDATE slot
               SET booked_count = booked_count + 1
             WHERE id = ?
               AND closed = 0
               AND booked_count < (SELECT capacity FROM room WHERE id = slot.room_id)
            """,
            (slot["id"],),
        )
        if cur.rowcount == 0:'''

BOOKING_MUTATED = '''        _cap = conn.execute(
            "SELECT capacity FROM room WHERE id = ?", (room_id,)
        ).fetchone()["capacity"]
        _is_full = slot["booked_count"] >= _cap
        cur = conn.execute(
            "UPDATE slot SET booked_count = booked_count + 1 WHERE id = ?",
            (slot["id"],),
        )
        if _is_full:'''

# --- 变异 2：拆掉第 1 层（IMMEDIATE → 默认延迟事务） ---
DB_CORRECT = '    conn.execute("BEGIN IMMEDIATE")'
DB_MUTATED = '    conn.execute("BEGIN")'


def run_tests() -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_concurrency.py", "-q", "--tb=no"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output


def check_no_tests(output: str) -> bool:
    return "no tests ran" in output or "collected 0 items" in output


def main() -> int:
    booking_src = BOOKING.read_text(encoding="utf-8")
    db_src = DB.read_text(encoding="utf-8")

    if BOOKING_CORRECT not in booking_src:
        print("找不到 booking 目标代码块，变异脚本需要更新")
        return 2
    if DB_CORRECT not in db_src:
        print("找不到事务开始语句，变异脚本需要更新")
        return 2

    try:
        # 两层防护同时拆掉，构造真实竞态
        BOOKING.write_text(
            booking_src.replace(BOOKING_CORRECT, BOOKING_MUTATED), encoding="utf-8"
        )
        DB.write_text(db_src.replace(DB_CORRECT, DB_MUTATED), encoding="utf-8")
        print("已注入缺陷：延迟事务 + check-then-act（双层防护均已拆除）")
        print("运行并发测试…")

        code, output = run_tests()
        summary = (output.strip().splitlines() or ["(无输出)"])[-1]
        print("测试结果:", summary)

        if check_no_tests(output):
            print("\n无法判定：测试没有真正运行，检查工作目录与路径。")
            return 2

        if code == 0:
            print("\n失败：注入真实竞态后测试仍然全绿 —— 并发测试无效，必须修测试。")
            return 1

        print("\n成功：测试正确捕获了竞态缺陷，说明并发测试有效。")
        return 0
    finally:
        BOOKING.write_text(booking_src, encoding="utf-8")
        DB.write_text(db_src, encoding="utf-8")
        print("已恢复原始实现（两个文件）")


if __name__ == "__main__":
    raise SystemExit(main())
