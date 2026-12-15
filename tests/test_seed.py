"""seed 脚本：初始管理员密码不再写死，且必须首次改密。"""

from __future__ import annotations

import sys

from app.db import connect
from scripts import seed


def test_initial_password_from_environment(monkeypatch):
    monkeypatch.setenv("BOOKING_ADMIN_PASSWORD", "ExplicitStrongPassword")
    password, source = seed._initial_admin_password()
    assert password == "ExplicitStrongPassword"
    assert "环境变量" in source


def test_initial_password_is_random_when_env_missing(monkeypatch):
    monkeypatch.delenv("BOOKING_ADMIN_PASSWORD", raising=False)
    first, source = seed._initial_admin_password()
    second, _ = seed._initial_admin_password()
    assert first != second
    assert len(first) == 24
    assert first.isalnum()
    assert "随机生成" in source


def test_seed_creates_admin_with_must_change_flag(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BOOKING_ADMIN_PASSWORD", "ExplicitStrongPassword")
    monkeypatch.setattr(sys, "argv", ["seed.py", "--db", str(tmp_path / "seed.sqlite3")])

    assert seed.main() == 0
    out = capsys.readouterr().out
    assert "ExplicitStrongPassword" in out
    assert "admin12345" not in out

    conn = connect(tmp_path / "seed.sqlite3")
    row = conn.execute(
        'SELECT role, must_change_password FROM "user" WHERE student_no = ?',
        ("admin",),
    ).fetchone()
    assert row["role"] == "admin"
    assert row["must_change_password"] == 1
    conn.close()


def test_seed_does_not_reset_existing_admin(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BOOKING_ADMIN_PASSWORD", "ExplicitStrongPassword")
    db = str(tmp_path / "seed.sqlite3")
    monkeypatch.setattr(sys, "argv", ["seed.py", "--db", db])
    assert seed.main() == 0

    conn = connect(db)
    conn.execute('UPDATE "user" SET must_change_password = 0 WHERE student_no = ?', ("admin",))
    conn.commit()
    conn.close()

    capsys.readouterr()
    assert seed.main() == 0
    assert "管理员已存在，跳过创建" in capsys.readouterr().out
    conn = connect(db)
    row = conn.execute(
        'SELECT must_change_password FROM "user" WHERE student_no = ?', ("admin",)
    ).fetchone()
    assert row["must_change_password"] == 0
    conn.close()


def test_seed_with_no_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["seed.py", "--db", str(tmp_path / "seed.sqlite3"), "--no-admin"],
    )
    assert seed.main() == 0
    conn = connect(tmp_path / "seed.sqlite3")
    assert conn.execute('SELECT COUNT(*) FROM "user" WHERE role = ?', ("admin",)).fetchone()[0] == 0
    conn.close()


def test_seed_fails_loudly_when_admin_student_no_is_taken(tmp_path, monkeypatch, capsys):
    """学号 admin 被普通账号占用时，seed 必须返回非 0 并提示清楚。"""
    db = str(tmp_path / "seed.sqlite3")
    monkeypatch.setenv("BOOKING_ADMIN_PASSWORD", "ExplicitStrongPassword")
    monkeypatch.setattr(sys, "argv", ["seed.py", "--db", db])

    from app.db import init_db

    init_db(db)
    conn = connect(db)
    conn.execute(
        'INSERT INTO "user" (student_no, name, password_hash) VALUES (?, ?, ?)',
        ("admin", "抢注者", "not-a-real-hash"),
    )
    conn.commit()
    conn.close()

    assert seed.main() == 1
    out = capsys.readouterr().out
    assert "创建管理员失败" in out
    assert "admin" in out
