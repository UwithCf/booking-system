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


def init_db(db_path: str | Path) -> None:
    """建表（幂等）。已存在的表不会被改动。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
