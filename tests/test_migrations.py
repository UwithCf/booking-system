"""schema 迁移机制测试。

为什么单独一个文件
------------------
迁移的失败模式是「只在升级路径上炸」：全新库一切正常，老库一升级
就 `no such column`。所以这里的测试全都**先造一个老版本的库**，再用
当前代码打开它，而不是像其它测试那样直接建新库。
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app import create_app
from app import migrations as migrations_module
from app.db import connect, init_db


def _old_schema_sql() -> str:
    """一份「没有 token_version、没有 login_attempt」的老版结构。

    刻意不引用 `app/schema.sql`：迁移测试要证明的是「老库能升级」，
    如果老结构跟着 schema.sql 一起变，这个测试就永远测不到真东西。
    """
    return """
        CREATE TABLE "user" (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            student_no    TEXT    NOT NULL UNIQUE,
            name          TEXT    NOT NULL,
            password_hash TEXT    NOT NULL,
            role          TEXT    NOT NULL DEFAULT 'student'
                                 CHECK (role IN ('student', 'admin')),
            created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE room (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            name         TEXT    NOT NULL UNIQUE,
            building     TEXT    NOT NULL DEFAULT '',
            capacity     INTEGER NOT NULL DEFAULT 1 CHECK (capacity >= 1),
            kind         TEXT    NOT NULL DEFAULT 'study'
                                CHECK (kind IN ('study', 'lab')),
            open_period  INTEGER NOT NULL DEFAULT 8,
            close_period INTEGER NOT NULL DEFAULT 22,
            active       INTEGER NOT NULL DEFAULT 1,
            note         TEXT    NOT NULL DEFAULT ''
        );
        CREATE TABLE slot (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            room_id      INTEGER NOT NULL REFERENCES room (id) ON DELETE CASCADE,
            day          TEXT    NOT NULL,
            period       INTEGER NOT NULL,
            booked_count INTEGER NOT NULL DEFAULT 0 CHECK (booked_count >= 0),
            closed       INTEGER NOT NULL DEFAULT 0,
            UNIQUE (room_id, day, period)
        );
        CREATE TABLE booking (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            code          TEXT    NOT NULL UNIQUE,
            user_id       INTEGER NOT NULL REFERENCES "user" (id) ON DELETE CASCADE,
            slot_id       INTEGER NOT NULL REFERENCES slot (id) ON DELETE CASCADE,
            room_id       INTEGER NOT NULL REFERENCES room (id) ON DELETE CASCADE,
            day           TEXT    NOT NULL,
            period        INTEGER NOT NULL,
            status        TEXT    NOT NULL DEFAULT 'confirmed'
                                 CHECK (status IN ('confirmed', 'cancelled',
                                                  'released', 'completed')),
            checked_in_at TEXT,
            created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
            closed_at     TEXT,
            close_reason  TEXT    NOT NULL DEFAULT ''
        );
        CREATE TABLE setting (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """


def _make_old_db(path: str) -> None:
    raw = sqlite3.connect(path)
    try:
        raw.executescript(_old_schema_sql())
        raw.commit()
    finally:
        raw.close()


def test_fresh_database_reports_no_migration_but_is_current(tmp_path):
    """全新库跑完 `schema.sql` 就已经是最新结构，不该再跑任何迁移。

    但仍然要从 0 开始走一遍 `apply()`（因为 user_version 还是 0），
    只是每一条迁移都该因为「结构已存在」而什么都不做。
    """
    path = str(tmp_path / "fresh.sqlite3")
    applied = init_db(path)
    conn = connect(path)
    try:
        # 全新库一步到位：迁移函数全是幂等的，所以这里只会报出「真的改了」
        # 的条目。全新库不该有任何结构改动。
        assert applied == [], f"全新库不该跑迁移，却跑了：{applied}"
        assert migrations_module.current_version(conn) == migrations_module.LATEST_VERSION
    finally:
        conn.close()


def test_old_database_is_upgraded(tmp_path):
    """老库升级后必须长出新列，且原有数据一条不丢。"""
    path = str(tmp_path / "old.sqlite3")
    _make_old_db(path)

    # 先塞一条数据，验证迁移只改结构、不动内容
    raw = sqlite3.connect(path)
    try:
        raw.execute(
            'INSERT INTO "user" (student_no, name, password_hash) VALUES (?, ?, ?)',
            ("2019001", "老用户", "hash"),
        )
        raw.commit()
    finally:
        raw.close()

    applied = init_db(path)

    # 只有「给已有表加列」必须靠迁移 —— `init_db()` 先跑 schema.sql，而
    # 建表脚本里的 CREATE TABLE / CREATE INDEX IF NOT EXISTS 对老库同样
    # 生效，所以 login_attempt 表（含 ip 列与索引）和 v3 的索引在那一步就
    # 已经建好了。真正需要补的只有 user 表上的两列，所以是 v1 和 v4。
    assert len(applied) == 2, applied
    assert applied[0].startswith("v1 "), applied
    assert "token_version" in applied[0]
    assert applied[1].startswith("v4 "), applied
    assert "must_change_password" in applied[1]

    conn = connect(path)
    try:
        columns = {row[1] for row in conn.execute('PRAGMA table_info("user")').fetchall()}
        assert "token_version" in columns
        assert "must_change_password" in columns

        attempt_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(login_attempt)").fetchall()
        }
        assert "ip" in attempt_columns

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "login_attempt" in tables

        # 老用户还在，且新列的默认值填对了
        row = conn.execute(
            'SELECT student_no, name, token_version, must_change_password FROM "user" '
            "WHERE student_no = ?",
            ("2019001",),
        ).fetchone()
        assert row["name"] == "老用户"
        assert row["token_version"] == 0
        # 老账号默认不需要强制改密，升级不能把人拦在改密页
        assert row["must_change_password"] == 0
    finally:
        conn.close()


def test_old_login_attempt_without_ip_column_is_upgraded(tmp_path):
    """线上 1.0.x 的 login_attempt 没有 ip 列，schema 里的新索引不能先跑。

    复现生产故障：旧表只有 student_no/at，`schema.sql` 在用户版本 3 的
    库上直接执行 `CREATE INDEX ... idx_login_attempt_ip` 会报
    `sqlite3.OperationalError: no such column: ip`，导致应用启动 500。
    必须等到 v5 迁移补出 ip 列后再建索引。
    """
    path = str(tmp_path / "old_v3.sqlite3")
    raw = sqlite3.connect(path)
    try:
        raw.executescript(_old_schema_sql())
        raw.execute('ALTER TABLE "user" ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0')
        raw.execute(
            "CREATE TABLE login_attempt ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "student_no TEXT NOT NULL,"
            "at TEXT NOT NULL)"
        )
        raw.execute("CREATE INDEX idx_login_attempt ON login_attempt (student_no, at)")
        raw.execute("PRAGMA user_version = 3")
        raw.execute(
            "INSERT INTO login_attempt (student_no, at) VALUES (?, ?)",
            ("2023001", "2026-12-15T10:00:00"),
        )
        raw.commit()
    finally:
        raw.close()

    applied = init_db(path)
    assert applied[0].startswith("v4 "), applied
    assert "must_change_password" in applied[0]
    assert len(applied) == 2, applied
    assert applied[1].startswith("v5 "), applied
    assert "ip" in applied[1]

    conn = connect(path)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(login_attempt)").fetchall()}
        assert "ip" in columns
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "idx_login_attempt_ip" in indexes
        assert "idx_login_attempt" in indexes
        row = conn.execute("SELECT student_no, ip FROM login_attempt").fetchone()
        assert row["student_no"] == "2023001"
        assert row["ip"] is None
        assert migrations_module.current_version(conn) == migrations_module.LATEST_VERSION
    finally:
        conn.close()


def test_migrations_are_idempotent(tmp_path):
    """重复跑不报错、不重复改结构。

    生产上 PythonAnywhere 每次进程启动都会跑一遍 `init_db()`。如果迁移
    不幂等，第二台 worker 起来就会 `duplicate column name` 崩溃 ——
    而崩溃发生在启动阶段，整站直接不可用。
    """
    path = str(tmp_path / "again.sqlite3")
    _make_old_db(path)

    first = init_db(path)
    assert first
    second = init_db(path)
    assert second == [], f"第二次启动不该再迁移，却跑了：{second}"

    conn = connect(path)
    try:
        assert migrations_module.current_version(conn) == migrations_module.LATEST_VERSION
    finally:
        conn.close()


def test_old_cookie_still_works_after_upgrade(tmp_path):
    """升级前签发的会话（没有版本号字段）不该被集体踢下线。

    这是 `token_version` 默认取 0 的真正原因。如果默认取 1，升级瞬间
    所有人都会失效 —— 一个「安全增强」反而变成了全校范围的故障。
    """
    path = str(tmp_path / "cookie.sqlite3")
    _make_old_db(path)
    init_db(path)

    app = create_app(
        {
            "TESTING": True,
            "DATABASE": path,
            "SECRET_KEY": "test-secret",
            "AUTO_INIT_DB": False,
        }
    )
    client = app.test_client()

    assert (
        client.post(
            "/api/register",
            json={"student_no": "2023001", "name": "张三", "password": "password123"},
        ).status_code
        == 201
    )

    # 模拟一个升级前的老会话：只有 uid，没有 tv
    with client.session_transaction() as sess:
        sess.pop("tv", None)
        assert "uid" in sess

    assert client.get("/api/me").get_json()["data"] is not None


def test_current_version_reads_zero_for_new_file(tmp_path):
    path = str(tmp_path / "empty.sqlite3")
    conn = connect(path)
    try:
        assert migrations_module.current_version(conn) == 0
    finally:
        conn.close()


def test_apply_returns_human_readable_descriptions(tmp_path):
    """返回的说明要能直接打日志 —— 部署时靠它确认到底升级了什么。"""
    path = str(tmp_path / "desc.sqlite3")
    _make_old_db(path)

    conn = connect(path)
    try:
        applied = migrations_module.apply(conn)
    finally:
        conn.close()

    assert len(applied) == migrations_module.LATEST_VERSION
    for index, line in enumerate(applied, start=1):
        assert line.startswith(f"v{index} "), line
        # 版本号后面要有实际内容，不能只有号没有说明。
        # 用 split(" ", 1) 而不是 split(" ", 2)：说明文字里不一定有空格
        # （v1 的说明是 `user.token_version：改密后…`，整段没有空格），
        # 按两个空格切会直接 IndexError。
        description = line.split(" ", 1)[1]
        assert len(description) > 5, line


def test_failed_migration_does_not_bump_version(tmp_path, monkeypatch):
    """迁移抛异常时版本号不能前进。

    否则下次启动会认为「这一步做完了」直接跳过，库就永久停在半成品
    状态 —— 而且没有任何报错，只在访问某个字段时 500。整批迁移在同一个
    事务里，前面成功的 v1 也要一起回滚。
    """
    path = str(tmp_path / "boom.sqlite3")
    _make_old_db(path)

    def _boom(conn):
        raise RuntimeError("模拟迁移中途失败")

    broken = (
        *migrations_module.MIGRATIONS[:1],
        migrations_module.Migration(2, "会失败的迁移", _boom),
    )
    monkeypatch.setattr(migrations_module, "MIGRATIONS", broken)

    conn = connect(path)
    try:
        with pytest.raises(RuntimeError, match="模拟迁移中途失败"):
            migrations_module.apply(conn)
        # 整批回滚：版本号留在原处，半成品列也不该留下
        assert migrations_module.current_version(conn) == 0
        columns = {row[1] for row in conn.execute('PRAGMA table_info("user")').fetchall()}
        assert "token_version" not in columns
    finally:
        conn.close()


def test_indexes_exist_after_upgrade(tmp_path):
    """管理端按日期查询的索引必须真的建起来。"""
    path = str(tmp_path / "idx.sqlite3")
    _make_old_db(path)
    init_db(path)

    conn = connect(path)
    try:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "idx_booking_day_status" in names
        assert "idx_login_attempt" in names
        assert "idx_login_attempt_ip" in names
    finally:
        conn.close()


def test_concurrent_init_db_is_serialized(tmp_path):
    """多个 worker 同时启动时，schema + 迁移必须串行，不能撞出重复列。"""
    path = str(tmp_path / "race.sqlite3")
    _make_old_db(path)
    # 先切一次 WAL，避免 connect() 内设置 journal_mode 时互相抢锁干扰断言
    warm = connect(path)
    warm.close()

    barrier = threading.Barrier(2)
    results: list[list[str]] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait()
            results.append(init_db(path))
        except BaseException as exc:  # 线程里要收集所有失败，交回主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == [], errors
    assert len(results) == 2
    conn = connect(path)
    try:
        assert migrations_module.current_version(conn) == migrations_module.LATEST_VERSION
        columns = {row[1] for row in conn.execute('PRAGMA table_info("user")').fetchall()}
        assert {"token_version", "must_change_password"} <= columns
    finally:
        conn.close()
