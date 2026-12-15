"""用户与会话。

密码存储用 `werkzeug.security`（它随 Flask 一起安装，不引入新依赖），
默认算法是 scrypt，自带随机盐，比对用常量时间实现。

会话用 Flask 自带的签名 cookie，而不是服务端 session 表。理由：
- PythonAnywhere 免费版是多 worker 进程，服务端内存 session 不共享；
- 数据库 session 表要额外清理逻辑；
- 签名 cookie 无状态，重启不失效，规模小的时候最省心。

**改密后踢掉其它设备**（`token_version`）
----------------------------------------
无状态 cookie 本身做不到「让某个 cookie 失效」。这里的做法是在 cookie 里
带一个会话版本号，和 `user.token_version` 比对：

- 登录 / 注册时把当时的版本号写进会话；
- 改密码时把 `user.token_version` 加一；
- 之后任何带着旧版本号的请求都认不出用户，等于被踢下线。

改密的那个设备自己不会被踢 —— `change_password()` 返回新版本号，调用方
把它写回当前会话即可。

升级前签发的旧 cookie 里没有版本号字段，此时按 0 处理，而 `token_version`
的默认值也是 0，所以部署这次改动不会把所有人集体踢下线。

登录失败节流（`login_attempt`）
------------------------------
只限制**失败**次数，登录成功就把该学号的失败记录清掉，正常用户完全感觉
不到。记录放数据库而不是进程内存，因为 PythonAnywhere 是多 worker 部署，
每个进程各记各的话，轮流打不同进程就绕开了限制。

除了学号维度，还按来源 IP 记一份。两个维度**同时**生效、先超阈值者拦住：

- 学号维度（5 次）挡「拿一个学号猛试密码」；
- IP 维度（20 次，阈值更高）挡「同一个 IP 换很多学号爆破」。

IP 取 `request.remote_addr`，默认**不信** `X-Forwarded-For`（客户端可以
随便伪造这个头）；只有部署在可信反向代理后并显式打开开关时才读它。
NAT 下多人共用一个 IP，所以 IP 阈值刻意比学号阈值宽松得多。

强制改密（`must_change_password`）
---------------------------------
`scripts/seed.py` 新建的管理员拿的是一次性随机密码，建号时打上这个标记。
带标记的账号登录仍然成功，但业务接口统一返回 403/`password_change_required`，
只有 `/api/password`、`/api/me`、`/api/logout` 放行；改密成功后标记自动清掉。
老库里已经改过密码的管理员不会被打标记，升级不打断登录。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from werkzeug.security import check_password_hash, generate_password_hash

from ..db import transaction

# 同一学号在窗口期内允许的失败次数。阈值取 5：正常人手滑两三次不会撞上，
# 而在线撞库在 5 次/15 分钟的速率下毫无意义。
MAX_FAILED_ATTEMPTS = 5
# 同一 IP 的阈值比学号宽松：校园网/NAT 下很多人共用一个出口 IP，
# 太严会把无辜同学一起锁掉。20 次足以让「换学号爆破」失去意义。
MAX_FAILED_ATTEMPTS_PER_IP = 20
ATTEMPT_WINDOW_MINUTES = 15
# 旧版本 seed 写死在文档和脚本里的默认口令。只用于升级时识别需要强制
# 改密的老管理员，以及阻止用户把新密码又改回这个已知泄露的值。
LEGACY_DEFAULT_PASSWORD = "admin12345"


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
    token_version: int = 0
    must_change_password: bool = False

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


# ---------------------------------------------------------------------------
# 登录失败节流
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now()


def _stamp(moment: datetime) -> str:
    """失败记录的落盘格式，和 `booking._now_text()` 保持同一种语义（本地时间）。"""
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _recent_failures(conn: sqlite3.Connection, student_no: str, now: datetime) -> int:
    since = _stamp(now - timedelta(minutes=ATTEMPT_WINDOW_MINUTES))
    row = conn.execute(
        "SELECT COUNT(*) FROM login_attempt WHERE student_no = ? AND at >= ?",
        (student_no, since),
    ).fetchone()
    return int(row[0])


def _recent_failures_by_ip(conn: sqlite3.Connection, ip: str, now: datetime) -> int:
    since = _stamp(now - timedelta(minutes=ATTEMPT_WINDOW_MINUTES))
    row = conn.execute(
        "SELECT COUNT(*) FROM login_attempt WHERE ip = ? AND at >= ?",
        (ip, since),
    ).fetchone()
    return int(row[0])


def _record_failure(
    conn: sqlite3.Connection, student_no: str, now: datetime, ip: str | None = None
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO login_attempt (student_no, ip, at) VALUES (?, ?, ?)",
            (student_no, ip, _stamp(now)),
        )


def _clear_failures(conn: sqlite3.Connection, student_no: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM login_attempt WHERE student_no = ?", (student_no,))


def purge_old_attempts(conn: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """清掉窗口期之外的失败记录，返回删除行数。

    这张表只增不减的话会一直长。定时任务顺手调一下即可，不调用也不影响
    正确性（查询带了时间下界），只是表会慢慢变大。
    """
    now = now or _now()
    since = _stamp(now - timedelta(minutes=ATTEMPT_WINDOW_MINUTES))
    with transaction(conn):
        cur = conn.execute("DELETE FROM login_attempt WHERE at < ?", (since,))
        return cur.rowcount


# ---------------------------------------------------------------------------
# 注册 / 登录
# ---------------------------------------------------------------------------


def register(
    conn: sqlite3.Connection,
    student_no: str,
    name: str,
    password: str,
    *,
    role: str = "student",
    must_change_password: bool = False,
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
        exists = conn.execute('SELECT 1 FROM "user" WHERE student_no = ?', (student_no,)).fetchone()
        if exists:
            raise AuthError("student_no_taken", "该学号已注册")
        cur = conn.execute(
            'INSERT INTO "user" (student_no, name, password_hash, role, must_change_password) '
            "VALUES (?, ?, ?, ?, ?)",
            (student_no, name, password_hash, role, int(must_change_password)),
        )
        return User(
            id=cur.lastrowid,
            student_no=student_no,
            name=name,
            role=role,
            token_version=0,
            must_change_password=bool(must_change_password),
        )


def authenticate(
    conn: sqlite3.Connection,
    student_no: str,
    password: str,
    *,
    now: datetime | None = None,
    ip: str | None = None,
) -> User:
    """校验学号密码，成功返回 `User`（含当前 `token_version`）。

    连续失败超过阈值时抛 `too_many_attempts`，由 API 层转成 429。
    `ip` 是可选的来源 IP；提供时同时按 IP 维度计数。
    """
    now = now or _now()
    cleaned = (student_no or "").strip()

    # 先看失败次数。注意这里查的是「学号」而不是「用户」：即使学号不存在，
    # 也会被计数，否则攻击者可以用一个不存在的学号无限试探密码复杂度判断
    # 逻辑。别人拿你的学号把你锁 15 分钟的风险由 IP 维度兜住：他自己的 IP
    # 先撞到 20 次上限，就没法继续拿不同学号来刷你的学号。
    if _recent_failures(conn, cleaned, now) >= MAX_FAILED_ATTEMPTS:
        raise AuthError(
            "too_many_attempts",
            f"密码错误次数过多，请 {ATTEMPT_WINDOW_MINUTES} 分钟后再试",
        )
    if ip and _recent_failures_by_ip(conn, ip, now) >= MAX_FAILED_ATTEMPTS_PER_IP:
        raise AuthError(
            "too_many_attempts",
            f"此 IP 密码错误次数过多，请 {ATTEMPT_WINDOW_MINUTES} 分钟后再试",
        )

    row = conn.execute(
        "SELECT id, student_no, name, role, password_hash, token_version, must_change_password "
        'FROM "user" WHERE student_no = ?',
        (cleaned,),
    ).fetchone()

    def _reject() -> AuthError:
        # 只有「确实尝试了密码」才算失败并计数。注意不能在这里直接 return，
        # 调用方要拿到异常对象统一抛。
        _record_failure(conn, cleaned, now, ip)
        remaining = MAX_FAILED_ATTEMPTS - _recent_failures(conn, cleaned, now)
        if remaining <= 0:
            return AuthError(
                "too_many_attempts",
                f"密码错误次数过多，请 {ATTEMPT_WINDOW_MINUTES} 分钟后再试",
            )
        return AuthError("bad_credentials", "学号或密码错误")

    if row is None:
        # 仍然做一次哈希比对，让「用户不存在」和「密码错误」耗时接近，
        # 减少通过响应时间枚举学号的可能。
        check_password_hash(generate_password_hash("dummy"), password or "")
        raise _reject()
    if not check_password_hash(row["password_hash"], password or ""):
        raise _reject()

    # 登录成功清空该学号的失败记录：正常用户不该被自己以前的手滑连累。
    _clear_failures(conn, cleaned)
    return User(
        id=row["id"],
        student_no=row["student_no"],
        name=row["name"],
        role=row["role"],
        token_version=row["token_version"],
        must_change_password=bool(row["must_change_password"]),
    )


def get_user(conn: sqlite3.Connection, user_id: int) -> User | None:
    row = conn.execute(
        "SELECT id, student_no, name, role, token_version, must_change_password "
        'FROM "user" WHERE id = ?',
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    return User(
        id=row["id"],
        student_no=row["student_no"],
        name=row["name"],
        role=row["role"],
        token_version=row["token_version"],
        must_change_password=bool(row["must_change_password"]),
    )


def flag_legacy_default_admins(conn: sqlite3.Connection) -> int:
    """把仍在使用旧默认口令的管理员标记为「必须改密」，返回标记数量。

    只在 `init_db()` 里调用：按 hash 比对，不动密码本身、不动其它账号。
    已经改过密码的管理员登录完全不受影响；仍是旧口令的账号登录也照常成功，
    只是会被引导去改密。老库因此可以平滑升级。
    """
    rows = conn.execute(
        "SELECT id, password_hash FROM \"user\" WHERE role = 'admin' AND must_change_password = 0"
    ).fetchall()
    legacy_ids = [
        row["id"]
        for row in rows
        if check_password_hash(row["password_hash"], LEGACY_DEFAULT_PASSWORD)
    ]
    if legacy_ids:
        with transaction(conn):
            conn.executemany(
                'UPDATE "user" SET must_change_password = 1 WHERE id = ?',
                [(user_id,) for user_id in legacy_ids],
            )
    return len(legacy_ids)


# ---------------------------------------------------------------------------
# 改密
# ---------------------------------------------------------------------------


def change_password(
    conn: sqlite3.Connection, user_id: int, old_password: str, new_password: str
) -> int:
    """改密码，返回新的 `token_version`。

    版本号 +1 会让所有其它设备上的旧会话立刻失效 —— 这正是改密的意义：
    如果密码是被别人偷走的，光改掉却不失效旧会话，对方照样能一直用下去。
    改密的这台设备拿到返回值后应把新版本号写回自己的会话，从而保持登录。
    """
    row = conn.execute(
        'SELECT password_hash, token_version FROM "user" WHERE id = ?', (user_id,)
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
    if new_password == old_password:
        raise AuthError("weak_password", "新密码不能与原密码相同")
    if new_password == LEGACY_DEFAULT_PASSWORD:
        raise AuthError("weak_password", "该口令已公开泄露，请换一个")
    # 同 register：哈希在事务外算完再进写事务，避免持锁做 CPU 密集工作。
    new_hash = generate_password_hash(new_password)
    new_version = int(row["token_version"]) + 1
    with transaction(conn):
        conn.execute(
            'UPDATE "user" SET password_hash = ?, token_version = ?, must_change_password = 0 '
            "WHERE id = ?",
            (new_hash, new_version, user_id),
        )
    return new_version
