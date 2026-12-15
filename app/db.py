"""数据库连接与 schema 管理。

设计要点
--------
1. 每个请求一个连接，请求结束即关闭（Flask `g` + `teardown_appcontext`）。
2. 开启 WAL 模式：读写不互相阻塞，是 SQLite 在 Web 场景下可用的前提。
3. `busy_timeout` 设 5000ms：并发写入时自动等待而不是立刻抛
   `database is locked`。这两个 PRAGMA 是 SQLite 能承受并发的前提，
   缺一个都会在压测中崩塌。
4. 预约槽位被**预先物化成行**（见 `schema.sql` 的 `slot` 表），
   并发控制靠 `slot.booked_count` 上一次带条件的 `UPDATE`（判断与自增
   在同一条语句里完成），不依赖应用层锁。详见
   `app/services/booking.py` 模块 docstring。
   注意这里说的是 `booked_count` 计数器，**不是**某个 `status='available'`
   字段 —— 早期版本文档曾写成后者，但 schema 里从来没有过那一列。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import current_app, g

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# 连接级 PRAGMA。注意 `journal_mode` 是持久化属性，只需设一次，
# 但重复设置无害，放在这里可以让新库自动获得正确模式。
_PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA foreign_keys = ON",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA synchronous = NORMAL",
)


def connect(db_path: str | Path) -> sqlite3.Connection:
    """建立一个配置好的连接。

    独立成函数是为了让测试和 CLI 脚本能在没有 Flask 上下文时使用。
    """
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    for pragma in _PRAGMAS:
        conn.execute(pragma)
    return conn


def get_db() -> sqlite3.Connection:
    """取得当前请求的连接，首次调用时建立。"""
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _schema_statements() -> list[str]:
    """把 `schema.sql` 拆成单条语句，供显式事务逐条执行。

    不能再用 `executescript`：它在执行前会隐式 COMMIT，无法和迁移放进
    同一个事务，也没法在多个 worker 同时启动时被 `BEGIN IMMEDIATE`
    串行化。
    """
    statements: list[str] = []
    buffer = ""
    for line in SCHEMA_PATH.read_text(encoding="utf-8").splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    return statements


@contextmanager
def transaction(conn: sqlite3.Connection):
    """显式事务。

    用 `BEGIN IMMEDIATE` 而不是默认的延迟事务：延迟事务在「先读后写」
    时可能升级锁失败并抛 `database is locked`，而 `IMMEDIATE` 在开始
    就取得写锁，配合 `busy_timeout` 会排队等待。抢号路径全部走这个
    上下文，确保行为一致。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def init_db(db_path: str | Path) -> list[str]:
    """建表 + 补齐版本差异，返回本次执行的迁移说明。

    顺序很重要：先跑 `schema.sql`（全新库一步到位），再跑增量迁移
    （老库补上后来新增的列和表）。全新库执行完建表语句时版本号还是 0，
    迁移会从头走一遍，靠每个迁移自身的幂等检查跳过已经存在的结构。

    这个函数以前只执行 `schema.sql`，而 `CREATE TABLE IF NOT EXISTS`
    对已存在的表完全不起作用 —— 给表加一列之后，老库永远不会有那一列，
    只有全新部署的人测不出来。见 `app/migrations.py` 的模块 docstring。

     结构迁移之后还会做一次**数据**迁移：把仍然使用旧默认口令
     `admin12345` 的管理员标记为「必须改密」。只按 hash 匹配，已经改过
     密码的账号完全不受影响，所以老库升级不会打断现有管理员登录。
    """
    from . import migrations
    from .services import auth as auth_svc

    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        # 建表 + 迁移整批在一个写事务里：PythonAnywhere 多 worker 同时启动
        # 时，后到的 worker 会排队等待，拿到锁后重新读取最新 user_version，
        # 不会在两条 worker 之间因为「先查列不存在、再 ALTER」撞出
        # duplicate column。
        with transaction(conn):
            deferred: list[str] = []
            for statement in _schema_statements():
                try:
                    conn.execute(statement)
                except sqlite3.OperationalError:
                    # schema.sql 描述的是最新结构，可能包含建立在增量迁移
                    # 新增列上的索引。旧库此时还没补列，建索引会报
                    # `no such column`（例如 1.0.x 的 login_attempt 没有
                    # ip 列）。先记下，等迁移补齐列后再重放；若仍失败会在
                    # 这里原样抛出并回滚整个事务。
                    deferred.append(statement)
            applied = migrations.apply(conn)
            for statement in deferred:
                conn.execute(statement)
        # 数据迁移要算管理员密码 hash，放到写事务外，避免持锁做 CPU 密集
        # 工作；UPDATE 本身幂等，并发执行也只改同一批行。
        auth_svc.flag_legacy_default_admins(conn)
    finally:
        conn.close()
    return applied


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
