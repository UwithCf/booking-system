"""数据库 schema 迁移。

为什么需要这一层
----------------
`schema.sql` 里全是 `CREATE TABLE IF NOT EXISTS`，而这对**已经存在**的表
完全不起作用：给 `user` 表加一列之后再执行一遍建表脚本，那一列根本不会
出现。接口随后在 `no such column` 上直接 500，而用全新库自测的人什么
都发现不了 —— 这类缺陷只在升级线上库的那一刻爆出来。

这正是本次加 `token_version` 时要面对的局面：新部署没问题，已经在用的库
会崩。所以补上版本号 + 增量迁移。

机制
----
- 版本号存在 SQLite 自己的 `PRAGMA user_version` 里（库文件头部 4 字节，
  不额外占表、不需要额外连接、随事务一起回滚）；
- `schema.sql` 永远描述**最新**结构，全新数据库一步到位；
- 老库按版本号增量补差异，迁移在一个事务里跑完，要么全成要么全不成。

迁移函数必须**幂等**
--------------------
全新库执行完 `schema.sql` 时版本号还是 0，迁移同样会从头走一遍，此时
`ALTER TABLE ADD COLUMN` 会撞上已经存在的列。所以每个迁移都先检查再改。
这样「全新库」和「老库」两条路才能收敛到同一份结构，而不是各写一套、
慢慢跑偏。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from .db import transaction


@dataclass(frozen=True)
class Migration:
    """一条迁移：版本号、给管理员看的一句话说明、执行函数。

    执行函数返回 `True` 表示**真的改了结构**，`False` 表示这条迁移需要的
    结构已经存在、什么都没做。区分这两者是为了让启动日志可信：

    全新库执行完 `schema.sql` 时结构已经是最新的，但如果迁移函数不返回
    是否改动过，启动日志就会照样打出「已升级 v1 v2 v3」—— 管理员看到
    一堆升级记录，实际上什么也没发生，真出问题时反而无从判断。
    """

    version: int
    description: str
    apply: Callable[[sqlite3.Connection], bool]


# ---------------------------------------------------------------------------
# 小工具：检查列 / 表是否存在
# ---------------------------------------------------------------------------


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """读一张表的所有列名。表名要加引号，`user` 是 SQL 关键字。"""
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {row[1] for row in rows}


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    return {row[0] for row in rows}


def _add_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> bool:
    """给表补一列，已经有了就跳过。返回是否真的改了结构。"""
    if column in _columns(conn, table):
        return False
    conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {column} {ddl}')
    return True


# ---------------------------------------------------------------------------
# 迁移 1：user.token_version（改密后让其它设备的旧会话失效）
# ---------------------------------------------------------------------------


def _m001_user_token_version(conn: sqlite3.Connection) -> bool:
    """加 `token_version`，用于「改密后踢掉其它设备」。

    会话是无状态签名 cookie，服务端本来无从知道某个 cookie 是否该失效。
    在 cookie 里带一个版本号，再和数据库里的版本号比对，就能做到：改一次
    密码 → 版本号 +1 → 所有揣着旧版本号的 cookie 立刻失效。

    默认 0 让**本次升级前**发出的老 cookie（里面没有这个字段）继续可用，
    部署时不会把所有人集体踢下线。
    """
    return _add_column(conn, "user", "token_version", "INTEGER NOT NULL DEFAULT 0")


# ---------------------------------------------------------------------------
# 迁移 2：login_attempt（登录失败节流）
# ---------------------------------------------------------------------------


def _m002_login_attempt(conn: sqlite3.Connection) -> bool:
    """登录失败记录表。

    放数据库而不是进程内存：PythonAnywhere 是多 worker 部署，每个进程
    各记各的，攻击者轮流打不同进程就能绕开限制。失败记录必须共享。
    """
    if "login_attempt" in _tables(conn):
        return False
    # 不能用 executescript：它会先隐式 COMMIT，破坏 apply() 的整体事务。
    conn.execute(
        "CREATE TABLE IF NOT EXISTS login_attempt ("
        "id         INTEGER PRIMARY KEY AUTOINCREMENT,"
        "student_no TEXT    NOT NULL,"
        "at         TEXT    NOT NULL"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_login_attempt ON login_attempt (student_no, at)")
    return True


# ---------------------------------------------------------------------------
# 迁移 3：管理端查询用的索引
# ---------------------------------------------------------------------------


def _m003_booking_admin_indexes(conn: sqlite3.Connection) -> bool:
    """给管理端的「按日期查全部预约」补索引。

    没有它，翻管理端预约表会全表扫描；预约流水只增不减，几个月后就能
    明显感觉到慢。
    """
    if "idx_booking_day_status" in _indexes(conn):
        return False
    conn.execute("CREATE INDEX IF NOT EXISTS idx_booking_day_status ON booking (day, status)")
    return True


# ---------------------------------------------------------------------------
# 迁移 4：user.must_change_password（首次登录强制改密）
# ---------------------------------------------------------------------------


def _m004_user_must_change_password(conn: sqlite3.Connection) -> bool:
    """加「必须改密」标记。

    默认 0 是关键：线上已经改过密码的管理员、以及所有学生账号，
    升级后完全不受影响，不会被拦到改密页。只有新 seed 出来的管理员
    才会在建号时显式置 1。
    """
    return _add_column(
        conn,
        "user",
        "must_change_password",
        "INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0, 1))",
    )


# ---------------------------------------------------------------------------
# 迁移 5：login_attempt.ip（登录节流增加 IP 维度）
# ---------------------------------------------------------------------------


def _m005_login_attempt_ip(conn: sqlite3.Connection) -> bool:
    """给登录失败记录补上来源 IP 和它的索引。

    `ip` 允许为 NULL，老记录自动是 NULL，计数时自然被排除 —— 老库的
    历史失败不会在升级瞬间把某个 IP 误判成爆破。
    """
    added = _add_column(conn, "login_attempt", "ip", "TEXT")
    created = False
    if "idx_login_attempt_ip" not in _indexes(conn):
        conn.execute("CREATE INDEX IF NOT EXISTS idx_login_attempt_ip ON login_attempt (ip, at)")
        created = True
    return added or created


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "user.token_version：改密后让其它设备的旧会话失效", _m001_user_token_version),
    Migration(2, "login_attempt 表：登录失败节流（跨进程共享）", _m002_login_attempt),
    Migration(3, "booking(day, status) 索引：管理端按日期查询", _m003_booking_admin_indexes),
    Migration(
        4, "user.must_change_password：新管理员首次登录强制改密", _m004_user_must_change_password
    ),
    Migration(5, "login_attempt.ip：登录节流增加 IP 维度", _m005_login_attempt_ip),
)

# 迁移列表的顺序即版本顺序，取最后一条即最新版本。
LATEST_VERSION = MIGRATIONS[-1].version


def current_version(conn: sqlite3.Connection) -> int:
    """读库里的 schema 版本号。全新库是 0。"""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def apply(conn: sqlite3.Connection) -> list[str]:
    """把库补到最新版本，返回本次**真正改动过结构**的迁移说明。

    整批迁移在同一个事务里跑完：要么全部成功并推进版本号，要么全部回滚。
    中途失败后下次启动会从原版本号重试；迁移函数本身仍然保持幂等。

    返回值只包含「确实改了东西」的迁移：全新库执行完 `schema.sql` 之后
    结构已经是最新的，此时版本号仍要从 0 推到最新（否则下次启动又会
    重跑一遍），但没有任何结构改动需要报告。区分这两件事，启动日志才
    可信 —— 否则管理员会看到一串吓人的「已升级」，实际什么也没发生。
    """
    if conn.in_transaction:
        return _apply_in_transaction(conn)
    with transaction(conn):
        return _apply_in_transaction(conn)


def _apply_in_transaction(conn: sqlite3.Connection) -> list[str]:
    version = current_version(conn)
    applied: list[str] = []
    for migration in MIGRATIONS:
        if migration.version <= version:
            continue
        changed = migration.apply(conn)
        conn.execute(f"PRAGMA user_version = {int(migration.version)}")
        if changed:
            applied.append(f"v{migration.version} {migration.description}")
    return applied
