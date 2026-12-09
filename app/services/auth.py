"""用户与会话。

密码存储用 `werkzeug.security`（它随 Flask 一起安装，不引入新依赖），
默认算法是 scrypt，自带随机盐，比对用常量时间实现。

会话用 Flask 自带的签名 cookie，而不是服务端 session 表。理由：
- PythonAnywhere 免费版是多 worker 进程，服务端内存 session 不共享；
- 数据库 session 表要额外清理逻辑；
- 签名 cookie 无状态，重启不失效，规模小的时候最省心。
代价是无法「强制踢下线」——本项目不需要这个能力，如果要，得换成
带服务端存储的 session。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from werkzeug.security import check_password_hash, generate_password_hash

from ..db import transaction


class AuthError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class User:
    id: int
    student_no: str
    name: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


# 学号格式：4-12 位字母数字。放宽是有意的——不同学校格式差别很大。
_MIN_NO, _MAX_NO = 4, 12


def _clean_student_no(student_no: str) -> str:
    value = (student_no or "").strip()
    if not (_MIN_NO <= len(value) <= _MAX_NO):
        raise AuthError("bad_student_no", f"学号长度应为 {_MIN_NO}-{_MAX_NO} 位")
    if not value.isalnum():
        raise AuthError("bad_student_no", "学号只能包含字母和数字")
    return value


def register(
    conn: sqlite3.Connection,
    student_no: str,
    name: str,
    password: str,
    *,
    role: str = "student",
) -> User:
    student_no = _clean_student_no(student_no)
    name = (name or "").strip()
    if not (1 <= len(name) <= 20):
        raise AuthError("bad_name", "姓名长度应为 1-20 字")
    if len(password or "") < 8:
        # 8 位是底线。更严格的做法是查弱密码表，但这里不引入字典文件。
        raise AuthError("weak_password", "密码至少 8 位")
    if role not in ("student", "admin"):
        raise AuthError("bad_role", "角色非法")

    # 关键：哈希计算必须在事务**外**完成。
    # scrypt 被设计成故意慢（约 100-300ms），如果在 BEGIN IMMEDIATE 之后
    # 才算，就会在持有写锁的情况下做 CPU 密集工作，把 SQLite 唯一的写锁
    # 串行占满。30 个并发注册会因此累积成十几秒的等待，最终全部
    # `database is locked`。先算完，再开事务做插入。
    password_hash = generate_password_hash(password)

    with transaction(conn):
        exists = conn.execute(
            'SELECT 1 FROM "user" WHERE student_no = ?', (student_no,)
        ).fetchone()
        if exists:
            raise AuthError("student_no_taken", "该学号已注册")
        cur = conn.execute(
            'INSERT INTO "user" (student_no, name, password_hash, role) VALUES (?, ?, ?, ?)',
            (student_no, name, password_hash, role),
        )
        return User(id=cur.lastrowid, student_no=student_no, name=name, role=role)


def authenticate(conn: sqlite3.Connection, student_no: str, password: str) -> User:
    row = conn.execute(
        'SELECT id, student_no, name, role, password_hash FROM "user" WHERE student_no = ?',
        ((student_no or "").strip(),),
    ).fetchone()
    if row is None:
        # 仍然做一次哈希比对，让「用户不存在」和「密码错误」耗时接近，
        # 减少通过响应时间枚举学号的可能。
        check_password_hash(generate_password_hash("dummy"), password or "")
        raise AuthError("bad_credentials", "学号或密码错误")
    if not check_password_hash(row["password_hash"], password or ""):
        raise AuthError("bad_credentials", "学号或密码错误")
    return User(id=row["id"], student_no=row["student_no"], name=row["name"], role=row["role"])


def get_user(conn: sqlite3.Connection, user_id: int) -> User | None:
    row = conn.execute(
        'SELECT id, student_no, name, role FROM "user" WHERE id = ?', (user_id,)
    ).fetchone()
    if row is None:
        return None
    return User(id=row["id"], student_no=row["student_no"], name=row["name"], role=row["role"])


def change_password(
    conn: sqlite3.Connection, user_id: int, old_password: str, new_password: str
) -> None:
    row = conn.execute(
        'SELECT password_hash FROM "user" WHERE id = ?', (user_id,)
    ).fetchone()
    if row is None:
        raise AuthError("not_found", "用户不存在")
    if not check_password_hash(row["password_hash"], old_password or ""):
        # 用 `old_password_wrong` 而不是 `bad_credentials`：带上这个错误码
        # 前端不会把它当成「登录失效」去跳登录页。用户明明已经登录着，
        # 只是原密码打错一个字就被踢下线，体验很差，也很容易被误报成 bug。
        # 401 只留给「未登录/会话过期」这种情况。
        raise AuthError("old_password_wrong", "原密码错误")
    if len(new_password or "") < 8:
        raise AuthError("weak_password", "新密码至少 8 位")
    # 同 register：哈希在事务外算完再进写事务，避免持锁做 CPU 密集工作。
    new_hash = generate_password_hash(new_password)
    with transaction(conn):
        conn.execute(
            'UPDATE "user" SET password_hash = ? WHERE id = ?',
            (new_hash, user_id),
        )
