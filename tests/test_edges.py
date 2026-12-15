"""兜底分支与防御性代码的测试。

为什么单独一个文件
------------------
这里测的不是「正常业务路径」，而是那些平时跑不到、一旦跑到就意味着
出事的分支：脏数据、并发抢跑、进程级配置解析、错误处理器兜底。

它们最容易被覆盖率报告标红，也最容易被误当作「无用代码」删掉。删掉的
后果不是少一个分支，而是把一整类故障从「有明确提示」退化成「500 或
静默错误」。所以每条都写明「什么情况下会走到这里」。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

import pytest
from flask import abort

from app import create_app
from app import factory as factory_module
from app.clock import local_now, local_today
from app.db import connect
from app.services import auth as auth_svc
from app.services import booking as booking_svc
from app.services.auth import AuthError
from app.services.booking import BookingError

# schema 对 `day` 有「长度 10 + 第 5/8 位是 -」的 CHECK 约束，
# 所以造不出 'not-a-date'。`2020-13-45` 形状合规但 `strptime` 会失败，
# 正好用来模拟「人工改库 / 迁移失败写进来的脏日期」。
BAD_DAY = "2020-13-45"


def _user(conn, student_no: str = "2021500") -> int:
    cur = conn.execute(
        'INSERT INTO "user" (student_no, name, password_hash) VALUES (?, ?, ?)',
        (student_no, "边缘用例", "x"),
    )
    return cur.lastrowid


# ---------------------------------------------------------------- 页面与依赖


def test_index_page_renders(client):
    """`GET /` 必须渲染出页面，而不是 404。

    这是唯一一个返回 HTML 的路由，只被浏览器访问，所以接口测试很容易
    漏掉它 —— 而它一旦挂了，整站就等于打不开。
    """
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert "预约系统" in resp.get_data(as_text=True)


def test_admin_endpoint_requires_login(client):
    """未登录访问管理接口必须是 401，而不是 403。

    两者对前端含义完全不同：401 表示「去登录」，403 表示「你没权限，
    别试了」。把未登录当成无权限，用户会以为自己账号坏了。
    """
    resp = client.get("/api/admin/stats")
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "login_required"


def test_deleted_user_session_is_cleared(app, conn, client):
    """账号被删掉之后，浏览器里残留的 cookie 必须被主动清掉。

    不清的话，每个请求都会拿一个不存在的 uid 去查库、然后被当成未登录；
    用户在「已登录」和「请先登录」之间反复横跳，却看不到任何解释。
    """
    client.post(
        "/api/register",
        json={"student_no": "2021600", "name": "被删的人", "password": "password123"},
    )
    assert client.get("/api/me").get_json()["data"] is not None

    with conn:
        conn.execute('DELETE FROM "user" WHERE student_no = ?', ("2021600",))

    resp = client.get("/api/me")
    assert resp.get_json()["data"] is None
    with client.session_transaction() as sess:
        assert "uid" not in sess


# ---------------------------------------------------------------- 服务层脏数据


def test_cancel_allows_booking_with_corrupt_day(conn, room):
    """日期是坏数据时，取消必须放行 —— 不能把用户彻底卡死。

    `_slot_start` 解析失败就无从判断「时段是否已开始」，这时的正确选择
    是宁可让取消成功，也不要用一条坏记录把名额永久占住。
    """
    uid = _user(conn)
    with conn:
        cur = conn.execute(
            "INSERT INTO slot (room_id, day, period, booked_count) VALUES (?, ?, 9, 1)",
            (room, BAD_DAY),
        )
        slot_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, status) "
            "VALUES ('CORRUPT1', ?, ?, ?, ?, 9, 'confirmed')",
            (uid, slot_id, room, BAD_DAY),
        )
        booking_id = cur.lastrowid

    code = booking_svc.cancel(conn, uid, booking_id, now=datetime(2026, 1, 1, 12, 0))
    assert code == "CORRUPT1"
    assert (
        conn.execute("SELECT status FROM booking WHERE id = ?", (booking_id,)).fetchone()["status"]
        == "cancelled"
    )
    # 名额归还，否则这个格子会永远显示已满
    assert (
        conn.execute("SELECT booked_count FROM slot WHERE id = ?", (slot_id,)).fetchone()[
            "booked_count"
        ]
        == 0
    )


def test_check_in_rejects_booking_with_corrupt_day(conn, room):
    """签到遇到坏日期要明确报错，不能算签到成功。

    取消可以放行（放行只会归还名额），签到不行：签到会写
    `checked_in_at`，等于承认「用户真的到场了」，而这是无法核实的。
    """
    uid = _user(conn)
    with conn:
        cur = conn.execute(
            "INSERT INTO slot (room_id, day, period, booked_count) VALUES (?, ?, 10, 1)",
            (room, BAD_DAY),
        )
        slot_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, status) "
            "VALUES ('CORRUPT2', ?, ?, ?, ?, 10, 'confirmed')",
            (uid, slot_id, room, BAD_DAY),
        )
        booking_id = cur.lastrowid

    with pytest.raises(BookingError) as exc:
        booking_svc.check_in(conn, uid, booking_id, now=datetime(2026, 1, 1, 12, 0))
    assert exc.value.code == "bad_request"
    assert (
        conn.execute("SELECT checked_in_at FROM booking WHERE id = ?", (booking_id,)).fetchone()[
            "checked_in_at"
        ]
        is None
    )


def test_release_expired_skips_row_already_changed(app, conn, room):
    """SELECT 之后、UPDATE 之前，这一行被别的进程改掉了 —— 必须跳过。

    PythonAnywhere 是多 worker，定时任务可能同时跑在多台实例上：A 正在
    释放、B 同时取消了同一个预约。A 的 UPDATE 会因为 `status = 'confirmed'`
    这个条件命中 0 行。此时若还继续扣减 `booked_count`，名额就被**扣了
    两次**，房间明明空着却显示已满。

    这里用 BEFORE UPDATE 触发器模拟「UPDATE 时条件已不成立」
    （`RAISE(IGNORE)` 会让这一行不参与更新，rowcount 即为 0）。
    """
    uid = _user(conn)
    yesterday = (local_today() - timedelta(days=1)).isoformat()
    with conn:
        cur = conn.execute(
            "INSERT INTO slot (room_id, day, period, booked_count) VALUES (?, ?, 8, 1)",
            (room, yesterday),
        )
        slot_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, status) "
            "VALUES ('RACE01', ?, ?, ?, ?, 8, 'confirmed')",
            (uid, slot_id, room, yesterday),
        )
        booking_id = cur.lastrowid
        conn.execute(
            f"CREATE TRIGGER t_skip_release BEFORE UPDATE ON booking "
            f"WHEN OLD.id = {booking_id} AND NEW.status = 'released' "
            f"BEGIN SELECT RAISE(IGNORE); END"
        )

    assert booking_svc.release_expired(conn, now=local_now()) == 0
    # 关键：名额没被多扣一次
    assert (
        conn.execute("SELECT booked_count FROM slot WHERE id = ?", (slot_id,)).fetchone()[
            "booked_count"
        ]
        == 1
    )
    assert (
        conn.execute("SELECT status FROM booking WHERE id = ?", (booking_id,)).fetchone()["status"]
        == "confirmed"
    )


def test_complete_finished_skips_row_already_changed(app, conn, room):
    """同 `release_expired`：并发下收尾命中 0 行时不能重复归还名额。"""
    uid = _user(conn)
    yesterday = (local_today() - timedelta(days=1)).isoformat()
    with conn:
        cur = conn.execute(
            "INSERT INTO slot (room_id, day, period, booked_count) VALUES (?, ?, 8, 1)",
            (room, yesterday),
        )
        slot_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, status, "
            "checked_in_at) VALUES ('RACE02', ?, ?, ?, ?, 8, 'confirmed', ?)",
            (uid, slot_id, room, yesterday, local_now().isoformat(sep=" ")),
        )
        booking_id = cur.lastrowid
        conn.execute(
            f"CREATE TRIGGER t_skip_complete BEFORE UPDATE ON booking "
            f"WHEN OLD.id = {booking_id} AND NEW.status = 'completed' "
            f"BEGIN SELECT RAISE(IGNORE); END"
        )

    assert booking_svc.complete_finished(conn, now=local_now()) == 0
    assert (
        conn.execute("SELECT booked_count FROM slot WHERE id = ?", (slot_id,)).fetchone()[
            "booked_count"
        ]
        == 1
    )


def test_unique_code_gives_up_after_ten_collisions(conn, room):
    """取书短码连续碰撞 10 次后必须报错，而不是死循环。

    理想情况下永远走不到这里（36^6 的空间），但如果随机源退化（比如
    被替换成固定值、或熵池枯竭），没有上限的 `while True` 会把请求线程
    永久卡住 —— 那种故障极难定位，因为进程不报错、只是不再响应。
    """
    uid = _user(conn)
    with conn:
        cur = conn.execute(
            "INSERT INTO slot (room_id, day, period) VALUES (?, ?, 8)",
            (room, local_today().isoformat()),
        )
        slot_id = cur.lastrowid
        conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, status) "
            "VALUES ('AAAAAA', ?, ?, ?, ?, 8, 'cancelled')",
            (uid, slot_id, room, local_today().isoformat()),
        )

    original = booking_svc.secrets.choice
    booking_svc.secrets.choice = lambda alphabet: "A"
    try:
        with pytest.raises(BookingError) as exc:
            booking_svc._unique_code(conn)
        assert exc.value.code == "code_exhausted"
    finally:
        booking_svc.secrets.choice = original


def test_book_rejects_period_already_started(conn, room):
    """当天、还没到 24 点、但那个时段已经开始了 —— 不能再约。

    用注入的时间而不是 `datetime.now()`：否则这条测试只在「当前小时
    ≥ 目标时段」时才通过，白天和晚上的结果不一样。
    """
    uid = _user(conn)
    today = local_today()
    with pytest.raises(BookingError) as exc:
        booking_svc.book(
            conn,
            uid,
            room,
            today.isoformat(),
            10,
            now=datetime.combine(today, datetime.min.time()).replace(hour=23),
        )
    assert exc.value.code == "past_period"


# ---------------------------------------------------------------- 认证分支


def test_register_rejects_unknown_role(conn):
    """`role` 只有 student/admin 两个合法值。

    非法角色如果被写进库，会在权限判断里落进「不是 admin」的默认分支，
    看起来像普通学生；但真正危险的是 `role` 被当成可配置项后有人塞进
    别的值，那时权限模型已经说不清了。所以入口就拒绝。
    """
    with pytest.raises(AuthError) as exc:
        auth_svc.register(conn, "2021700", "角色怪", "password123", role="root")
    assert exc.value.code == "bad_role"


def test_get_user_returns_none_for_missing_id(conn):
    assert auth_svc.get_user(conn, 999999) is None


def test_change_password_rejects_missing_user(conn):
    """用户在这一刻被删掉了 —— 报 not_found，而不是 500。"""
    with pytest.raises(AuthError) as exc:
        auth_svc.change_password(conn, 999999, "whatever", "newpassword")
    assert exc.value.code == "not_found"


# ---------------------------------------------------------------- 错误映射


def test_booking_error_falls_back_to_409(app, conn, room, monkeypatch):
    """没登记过的新错误码退化成 409，而不是 200。

    这是「新增错误码时忘了配状态」的安全网：409 是「状态冲突」，语义上
    最接近，而且是 4xx —— 前端会走错误分支。最怕的是退化成 200，那样
    前端会把一次失败当成成功。
    """
    client = app.test_client()
    client.post(
        "/api/register",
        json={"student_no": "2021800", "name": "甲", "password": "password123"},
    )

    def _raise(*args, **kwargs):
        raise BookingError("brand_new_code", "未来才会有的错误")

    monkeypatch.setattr(booking_svc, "cancel", _raise)
    # 取消走 DELETE（见 `app/api/routes.py` 的 `@bp.delete("/bookings/<int:booking_id>")`）
    resp = client.delete("/api/bookings/1")
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "brand_new_code"


def test_booking_error_429_maps_too_many(app, monkeypatch):
    """预约侧也认得 429：`too_many_attempts` 说明是频率问题，不是冲突。

    这类错误必须给 429，前端才能提示「稍后再试」而不是「操作失败」。
    """
    client = app.test_client()
    client.post(
        "/api/register",
        json={"student_no": "2021900", "name": "乙", "password": "password123"},
    )

    def _raise(*args, **kwargs):
        raise BookingError("too_many_attempts", "操作太频繁")

    monkeypatch.setattr(booking_svc, "cancel", _raise)
    resp = client.delete("/api/bookings/1")
    assert resp.status_code == 429


def test_method_not_allowed_is_json(client):
    """方法用错要返回 JSON 405，不能是 HTML 错误页。

    前端统一 `res.json()`，拿到 HTML 会抛解析异常，把「方法不对」
    显示成「网络异常」—— 排查方向直接跑偏。
    """
    resp = client.get("/api/login")  # 登录只接受 POST
    assert resp.status_code == 405
    assert resp.get_json()["code"] == "http_405"


def test_payload_too_large_is_json(client):
    """超过 `MAX_CONTENT_LENGTH` 时给 JSON 413。

    默认是 HTML 页面，同样会破坏前端的统一解析。
    """
    resp = client.post(
        "/api/login",
        data=b"x" * (70 * 1024),
        content_type="application/json",
    )
    assert resp.status_code == 413
    assert resp.get_json()["code"] == "http_413"


def test_http_exception_passes_through_untouched(app):
    """兜底处理器必须原样放行 HTTPException。

    否则 `abort(403)` 之类的正常状态码会被吞成 500 —— 一个「权限不足」
    变成「服务器内部错误」，运维半夜被叫起来查一个根本不存在的故障。
    """

    @app.get("/api/_forbidden")
    def _forbidden():
        abort(403)

    app.config["PROPAGATE_EXCEPTIONS"] = False
    resp = app.test_client().get("/api/_forbidden")
    assert resp.status_code == 403


def test_internal_server_error_handler_returns_json(app):
    """显式 `abort(500)` 走专用处理器：JSON 500 + 不泄露堆栈。"""

    @app.get("/api/_five_hundred")
    def _five_hundred():
        abort(500)

    app.config["PROPAGATE_EXCEPTIONS"] = False
    resp = app.test_client().get("/api/_five_hundred")
    assert resp.status_code == 500
    assert resp.get_json()["code"] == "server_error"
    assert "Traceback" not in resp.get_data(as_text=True)


# ---------------------------------------------------------------- 工厂配置


def test_env_flag_parses_common_truthy_values(monkeypatch):
    """`BOOKING_COOKIE_SECURE` 这类开关要接受常见写法。

    只认 `"1"` 的话，部署时写 `true`、`yes`、`on` 的人会以为开关打开了，
    实际 Cookie 仍走明文 —— 这是一个不会报错的安全降级。
    """
    for raw in ("1", "true", "TRUE", "yes", "on", "  On  "):
        monkeypatch.setenv("BOOKING_COOKIE_SECURE", raw)
        assert factory_module._env_flag("BOOKING_COOKIE_SECURE", default=False) is True, raw
    for raw in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("BOOKING_COOKIE_SECURE", raw)
        assert factory_module._env_flag("BOOKING_COOKIE_SECURE", default=False) is False, raw
    # 没设时用调用方给的默认值
    monkeypatch.delenv("BOOKING_COOKIE_SECURE", raising=False)
    assert factory_module._env_flag("BOOKING_COOKIE_SECURE", default=True) is True


def test_migration_is_logged_on_startup(tmp_path, caplog):
    """升级启动时要把「补了什么」打进日志。

    静默迁移最典型的翻车方式是「以为跑过了、其实连的是另一个库」，
    之后所有报错都指向 `no such column`，而没人知道版本号停在哪。
    """
    path = str(tmp_path / "old.sqlite3")
    raw = sqlite3.connect(path)
    try:
        raw.executescript(
            'CREATE TABLE "user" (id INTEGER PRIMARY KEY AUTOINCREMENT, '
            "student_no TEXT NOT NULL UNIQUE, name TEXT NOT NULL, "
            "password_hash TEXT NOT NULL, "
            "role TEXT NOT NULL DEFAULT 'student', "
            "created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')));"
        )
        raw.commit()
    finally:
        raw.close()

    with caplog.at_level(logging.INFO):
        app = create_app(
            {
                "TESTING": True,
                "DATABASE": path,
                "SECRET_KEY": "test-secret",
                "AUTO_INIT_DB": True,
            }
        )
    assert app is not None
    assert "数据库结构已升级" in caplog.text

    conn = connect(path)
    try:
        columns = {row[1] for row in conn.execute('PRAGMA table_info("user")').fetchall()}
        assert "token_version" in columns
    finally:
        conn.close()
