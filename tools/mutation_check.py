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

安全说明
--------
脚本**不会修改工作区里的受控源码**。每次运行会把项目复制到一个临时
目录（忽略 .git/缓存/数据库等），只在临时副本里注入缺陷并跑并发测试，
结束后删除临时副本。因此中途被强杀/断电/与编辑器并发修改，都不会把
工作区的 `app/services/booking.py` 或 `app/db.py` 留在变异状态。

运行：python tools/mutation_check.py
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
BOOKING_REL = pathlib.Path("app") / "services" / "booking.py"
DB_REL = pathlib.Path("app") / "db.py"
BOOKING = PROJECT_ROOT / BOOKING_REL
DB = PROJECT_ROOT / DB_REL

# 复制项目时不要带上的东西：版本库元数据、缓存、本地数据库/虚拟环境。
_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    ".pytest_cache",
    ".ruff_cache",
    ".coverage",
    ".coverage.*",
    "instance",
    "__pycache__",
    ".venv",
    "venv",
    "*.pyc",
    "*.pyo",
)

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

BOOKING_MUTATED = """        _cap = conn.execute(
            "SELECT capacity FROM room WHERE id = ?", (room_id,)
        ).fetchone()["capacity"]
        _is_full = slot["booked_count"] >= _cap
        cur = conn.execute(
            "UPDATE slot SET booked_count = booked_count + 1 WHERE id = ?",
            (slot["id"],),
        )
        if _is_full:"""

# --- 变异 2：拆掉第 1 层（IMMEDIATE → 默认延迟事务） ---
DB_CORRECT = '    conn.execute("BEGIN IMMEDIATE")'
DB_MUTATED = '    conn.execute("BEGIN")'


def _test_env() -> dict[str, str]:
    """子进程环境：不继承外部 BOOKING_DB，避免测试意外碰到真实库。"""
    env = os.environ.copy()
    env.pop("BOOKING_DB", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_tests(project_root: pathlib.Path = PROJECT_ROOT) -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_concurrency.py", "-q", "--tb=no"],
        cwd=project_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_test_env(),
    )
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output


def check_no_tests(output: str) -> bool:
    return "no tests ran" in output or "collected 0 items" in output


def _fresh_copy(root: pathlib.Path, dest: pathlib.Path) -> None:
    """把项目复制到临时目录；不复制版本库和运行产物。"""
    shutil.copytree(root, dest, ignore=_COPY_IGNORE)


def main(project_root: pathlib.Path | None = None) -> int:
    root = pathlib.Path(project_root) if project_root is not None else PROJECT_ROOT
    booking_rel = pathlib.Path("app") / "services" / "booking.py"
    db_rel = pathlib.Path("app") / "db.py"
    booking_path = root / booking_rel
    db_path = root / db_rel

    try:
        booking_src = booking_path.read_text(encoding="utf-8")
        db_src = db_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"读取源码失败: {exc}")
        return 2

    if BOOKING_CORRECT not in booking_src:
        print("找不到 booking 目标代码块，变异脚本需要更新")
        return 2
    if DB_CORRECT not in db_src:
        print("找不到事务开始语句，变异脚本需要更新")
        return 2

    temp_root = pathlib.Path(tempfile.mkdtemp(prefix="booking-mutation-"))
    try:
        work = temp_root / "project"
        _fresh_copy(root, work)

        # 写入前先确认临时副本与源文件一致，避免复制到一半/复制错文件。
        work_booking = work / booking_rel
        work_db = work / db_rel
        if work_booking.read_text(encoding="utf-8") != booking_src:
            print("临时副本与工作区 booking.py 不一致，放弃变异")
            return 2
        if work_db.read_text(encoding="utf-8") != db_src:
            print("临时副本与工作区 db.py 不一致，放弃变异")
            return 2

        # 两层防护同时拆掉，构造真实竞态；只写临时副本。
        work_booking.write_text(
            booking_src.replace(BOOKING_CORRECT, BOOKING_MUTATED), encoding="utf-8"
        )
        work_db.write_text(db_src.replace(DB_CORRECT, DB_MUTATED), encoding="utf-8")
        print("已注入缺陷：延迟事务 + check-then-act（双层防护均已拆除，仅临时副本）")
        print(f"临时副本: {work}")
        print("运行并发测试…")

        code, output = run_tests(work)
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
        shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
