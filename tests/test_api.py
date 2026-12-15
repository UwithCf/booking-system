"""认证与业务规则测试。"""

from __future__ import annotations

from datetime import date, time, timedelta

import pytest

from .conftest import register_user


def _future(offset: int = 1) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


# ---------------------------------------------------------------- 响应格式


def test_json_response_is_not_ascii_escaped(app, room):
    """接口必须直接返回中文。

    Flask 2.3 之后 `JSON_AS_ASCII` 配置项失效，改配置不会报错但也不起
    作用，中文会变成 `\\u5b9e\\u9a8c`。这个测试盯住实际的字节内容，
    配置名以后再去变动时会被它拦下来。

    必须依赖 `room` 夹具：空数据库时 `/api/rooms` 返回 `[]`，断言
    `"实验楼" in raw` 会因为列表里根本没有中文而失败，看起来像编码坏了，
    其实只是没数据。
    """
    raw = app.test_client().get("/api/rooms").get_data(as_text=False)
    assert "一教".encode() in raw
    assert b"\\u4e00\\u6559" not in raw


def test_security_headers_present(app):
    """每个响应都要带防嗅探/防点击劫持的头。"""
    resp = app.test_client().get("/api/rooms")
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "same-origin"


def test_csp_header_blocks_inline_and_external(app):
    """CSP 必须是「只允许同源」的全量策略，不能只挂个空壳。

    这条头的价值和风险都在「会不会误伤」上：页面里一旦有内联脚本，
    加了 `script-src 'self'` 就会白屏。测试同时盯两件事——策略存在，
    且没有退化成 `unsafe-inline`（那等于写了条头但什么都没禁）。
    """
    resp = app.test_client().get("/api/rooms")
    policy = resp.headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy
    assert "unsafe-eval" not in policy


def test_index_page_works_under_csp(client):
    """首页引用的静态资源必须同源，否则加了 CSP 之后整站白屏。

    这条测试是 CSP 的配套保险：只要模板里出现一个 `https://cdn...` 的
    script 或 link，CSP 会把它拦掉，而这条测试会先失败。
    """
    html = client.get("/").get_data(as_text=True)
    assert 'src="http' not in html
    assert 'href="http' not in html


def test_cors_only_echoes_exact_origin():
    """CORS 只回显配置里精确列出的来源。

    用 `startswith` 之类的模糊判断时，`https://evil.example.com.attacker.net`
    会匹配上 `https://evil.example.com` 的前缀而被放行，等于白名单失效。
    """
    from app import create_app

    app = create_app(
        {
            "CORS_ORIGIN": "https://allowed.example.com",
            "AUTO_INIT_DB": False,
            "TESTING": True,
        }
    )
    c = app.test_client()

    ok = c.get("/api/rooms", headers={"Origin": "https://allowed.example.com"})
    assert ok.headers.get("Access-Control-Allow-Origin") == "https://allowed.example.com"

    bad = c.get("/api/rooms", headers={"Origin": "https://allowed.example.com.attacker.net"})
    assert "Access-Control-Allow-Origin" not in bad.headers

    # 没配 CORS 时任何来源都不该拿到这个头
    from app import create_app as mk

    plain = mk({"AUTO_INIT_DB": False, "TESTING": True}).test_client()
    none_resp = plain.get("/api/rooms", headers={"Origin": "https://anything.example.com"})
    assert "Access-Control-Allow-Origin" not in none_resp.headers


def test_health_reports_database_state(app, room):
    """/health 必须真查数据库。

    只返回 200 的探活会让「进程活着但数据库用不了」这种最常见的事故
    看起来一切正常，直到用户报错。
    """
    ok = app.test_client().get("/health")
    assert ok.status_code == 200
    assert ok.get_json()["database"] == "ok"


def test_health_fails_when_database_is_gone(app, room, conn):
    """数据库不可用时 /health 不能让平台误以为健康。"""
    import os

    db_path = app.config["DATABASE"]
    conn.close()
    os.remove(db_path)
    # WAL 模式会留下 -wal/-shm，一并清掉才能真正复现「库没了」
    for suffix in ("-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)

    resp = app.test_client().get("/health")
    assert resp.status_code == 503
    assert resp.get_json()["ok"] is False


# ---------------------------------------------------------------- 认证


def test_register_and_login(client):
    resp = client.post(
        "/api/register",
        json={"student_no": "2021099", "name": "王五", "password": "password123"},
    )
    assert resp.status_code == 201
    assert resp.get_json()["data"]["role"] == "student"

    client.post("/api/logout")
    assert client.get("/api/me").get_json()["data"] is None

    login = client.post("/api/login", json={"student_no": "2021099", "password": "password123"})
    assert login.status_code == 200
    assert login.get_json()["data"]["name"] == "王五"


def test_login_wrong_password(client):
    register_user(client, "2021100")
    client.post("/api/logout")
    resp = client.post("/api/login", json={"student_no": "2021100", "password": "wrong-password"})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "bad_credentials"


def test_login_unknown_user_same_error(client):
    """不存在的用户和错误密码必须返回同样的错误，否则可枚举学号。"""
    resp = client.post("/api/login", json={"student_no": "9999999", "password": "password123"})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "bad_credentials"


def test_duplicate_student_no_rejected(client):
    """学号重复是「和已有记录冲突」，必须 409 而不是 500。

    以前这里返回 400，和 `room_name_taken` 的 409 不一致 —— 同一个
    「唯一约束被撞」的语义被分成了两个状态码，前端要写两套分支。
    """
    register_user(client, "2021101")
    resp = client.post(
        "/api/register",
        json={"student_no": "2021101", "name": "李四", "password": "password123"},
    )
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "student_no_taken"


@pytest.mark.parametrize(
    "student_no,password",
    [
        ("abc", "password123"),  # 太短
        ("2021", "1234567"),  # 密码 7 位
        ("20 2102", "password123"),  # 含空格
    ],
)
def test_register_validation(client, student_no, password):
    resp = client.post(
        "/api/register",
        json={"student_no": student_no, "name": "测试", "password": password},
    )
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_password_is_hashed(client, conn):
    register_user(client, "2021103")
    row = conn.execute(
        'SELECT password_hash FROM "user" WHERE student_no = ?', ("2021103",)
    ).fetchone()
    assert "password123" not in row["password_hash"]
    assert len(row["password_hash"]) > 20


def test_change_password(client):
    register_user(client, "2021104")
    ok = client.post(
        "/api/password",
        json={"old_password": "password123", "new_password": "newpassword456"},
    )
    assert ok.status_code == 200

    client.post("/api/logout")
    assert (
        client.post(
            "/api/login", json={"student_no": "2021104", "password": "password123"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/login", json={"student_no": "2021104", "password": "newpassword456"}
        ).status_code
        == 200
    )


def test_change_password_wrong_old_does_not_kick_user_out(client):
    """原密码输错时不能返回 401。

    401 的语义是「你没有登录」。用户此时明明登录着，只是原密码打错一个字，
    若返回 401，任何「401 就跳登录页」的前端逻辑都会把人踢下线。
    """
    register_user(client, "2021105")
    resp = client.post(
        "/api/password",
        json={"old_password": "wrong-password", "new_password": "newpassword456"},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "old_password_wrong"

    # 会话必须还在
    assert client.get("/api/me").get_json()["data"] is not None


# ---------------------------------------------------------------- 权限


def test_booking_requires_login(client, room):
    resp = client.post("/api/bookings", json={"room_id": room, "day": _future(), "period": 10})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "login_required"


def test_admin_endpoint_requires_admin(client):
    register_user(client, "2021105")  # 普通学生
    resp = client.get("/api/admin/stats")

    assert resp.status_code == 403
    assert resp.get_json()["code"] == "forbidden"


# ---------------------------------------------------------------- 预约规则


def test_book_and_cancel(user, room):
    c = user["client"]
    created = c.post("/api/bookings", json={"room_id": room, "day": _future(), "period": 10})
    assert created.status_code == 201
    data = created.get_json()["data"]
    assert len(data["code"]) == 6
    assert data["period_label"] == "10:00-11:00"

    listed = c.get("/api/bookings").get_json()["data"]
    assert listed["total"] == 1
    assert len(listed["items"]) == 1
    assert listed["items"][0]["code"] == data["code"]

    cancelled = c.delete(f"/api/bookings/{data['id']}")
    assert cancelled.status_code == 200
    assert c.get("/api/bookings").get_json()["data"]["items"] == []


def test_cannot_book_past_day(user, room):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    resp = user["client"].post(
        "/api/bookings", json={"room_id": room, "day": yesterday, "period": 10}
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "past_day"


def test_cannot_book_too_far(user, room):
    far = (date.today() + timedelta(days=30)).isoformat()
    resp = user["client"].post("/api/bookings", json={"room_id": room, "day": far, "period": 10})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "too_far"


def test_cannot_book_outside_open_hours(user, room):
    """房间营业时间 8-22，时段 23 不在范围内。"""
    resp = user["client"].post(
        "/api/bookings", json={"room_id": room, "day": _future(), "period": 23}
    )
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "no_such_slot"


def test_cannot_cancel_other_users_booking(app, room):
    """用户 A 不能取消用户 B 的预约。"""
    ca = app.test_client()
    register_user(ca, "2021110", "A")
    cb = app.test_client()
    register_user(cb, "2021111", "B")

    created = ca.post(
        "/api/bookings", json={"room_id": room, "day": _future(), "period": 12}
    ).get_json()["data"]

    resp = cb.delete(f"/api/bookings/{created['id']}")
    assert resp.status_code == 404  # 不泄露「存在但不属于你」


def test_double_cancel_rejected(user, room):
    c = user["client"]
    created = c.post(
        "/api/bookings", json={"room_id": room, "day": _future(), "period": 13}
    ).get_json()["data"]
    assert c.delete(f"/api/bookings/{created['id']}").status_code == 200
    second = c.delete(f"/api/bookings/{created['id']}")
    assert second.status_code == 409
    assert second.get_json()["code"] == "not_cancellable"


def test_availability_reflects_bookings(user, room):
    day = _future()
    user["client"].post("/api/bookings", json={"room_id": room, "day": day, "period": 15})

    data = user["client"].get(f"/api/availability?day={day}").get_json()["data"]
    target = next(r for r in data["rooms"] if r["room_id"] == room)
    slot = next(s for s in target["slots"] if s["period"] == 15)
    assert slot["booked"] == 1
    assert slot["full"] is True


# ---------------------------------------------------------------- 超时释放


def test_release_expired_frees_slot(app, conn, room):
    """时段开始 30 分钟后仍未签到，才释放。"""
    from datetime import datetime

    from app.services.booking import release_expired

    c = app.test_client()
    register_user(c, "2021112")
    day = _future()
    c.post("/api/bookings", json={"room_id": room, "day": day, "period": 16})
    assert c.get("/api/bookings").get_json()["data"]["total"] == 1

    # 把「现在」推到该时段开始 31 分钟之后。不能靠改 created_at ——
    # release_expired 判的是时段开始时间，跟创建时间无关。
    after_start = datetime.strptime(day, "%Y-%m-%d").replace(hour=16, minute=31)
    released = release_expired(conn, grace_minutes=30, now=after_start)
    assert released == 1

    slot = conn.execute(
        "SELECT booked_count FROM slot WHERE room_id = ? AND day = ? AND period = 16",
        (room, day),
    ).fetchone()
    assert slot["booked_count"] == 0


def test_future_booking_is_never_released(app, conn, room):
    """明天的预约不能因为「创建超过 30 分钟」被释放。

    这是曾经的真实缺陷：release_expired 只看 created_at，用户今天约了
    明天的位置，30 分钟后定时任务就把它释放了，用户第二天到门口才发现
    位置没了，中间没有任何提示。
    """
    from app.services.booking import release_expired

    c = app.test_client()
    register_user(c, "2021114")
    day = _future()
    c.post("/api/bookings", json={"room_id": room, "day": day, "period": 15})

    # 把创建时间改到 10 小时前，模拟「早就约好了」
    with conn:
        conn.execute("UPDATE booking SET created_at = datetime('now','-10 hours')")

    assert release_expired(conn, grace_minutes=30) == 0
    status = conn.execute("SELECT status FROM booking").fetchone()["status"]
    assert status == "confirmed"


def test_booking_not_released_before_slot_starts(app, conn, room):
    """时段还没开始就不该释放，哪怕创建时间已经过去很久。"""
    from datetime import datetime

    from app.services.booking import release_expired

    c = app.test_client()
    register_user(c, "2021115")
    day = _future()
    c.post("/api/bookings", json={"room_id": room, "day": day, "period": 20})

    # 时段开始前 1 小时
    before_start = datetime.strptime(day, "%Y-%m-%d").replace(hour=19, minute=0)
    assert release_expired(conn, grace_minutes=30, now=before_start) == 0


def test_checked_in_booking_not_released(app, conn, room):
    """已签到的预约不应被超时释放，否则人坐在那里位置却被收走。"""
    from datetime import datetime

    from app.services.booking import release_expired

    c = app.test_client()
    register_user(c, "2021113")
    day = _future()
    created = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 17}).get_json()[
        "data"
    ]

    with conn:
        conn.execute(
            "UPDATE booking SET checked_in_at = datetime('now') WHERE id = ?",
            (created["id"],),
        )

    after_start = datetime.strptime(day, "%Y-%m-%d").replace(hour=17, minute=31)
    assert release_expired(conn, grace_minutes=30, now=after_start) == 0


# ---------------------------------------------------------------- 签到


def _book(client, room, day, period):
    return client.post(
        "/api/bookings", json={"room_id": room, "day": day, "period": period}
    ).get_json()["data"]


def _user_id_of(conn, booking_id: int) -> int:
    return conn.execute("SELECT user_id FROM booking WHERE id = ?", (booking_id,)).fetchone()[
        "user_id"
    ]


def test_check_in_succeeds_inside_window(app, conn, room):
    """时段开始前 15 分钟到「开始 + 宽限期」之间可以签到。"""
    from datetime import datetime

    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021300")
    day = _future()
    created = _book(c, room, day, 9)
    user_id = _user_id_of(conn, created["id"])
    start = datetime.combine(date.fromisoformat(day), time(9, 0))

    # 下界：开始前 15 分钟那一刻就允许
    code = booking_svc.check_in(conn, user_id, created["id"], now=start - timedelta(minutes=15))
    assert code == created["code"]

    row = conn.execute(
        "SELECT checked_in_at FROM booking WHERE id = ?", (created["id"],)
    ).fetchone()
    assert row["checked_in_at"]
    # 状态保持不变，签到只补时间戳
    assert (
        conn.execute("SELECT status FROM booking WHERE id = ?", (created["id"],)).fetchone()[
            "status"
        ]
        == "confirmed"
    )


def test_check_in_too_early_rejected(app, conn, room):
    """提前超过 15 分钟必须拒绝，否则「签到」就失去约束意义。"""
    from datetime import datetime

    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021301")
    day = _future()
    created = _book(c, room, day, 9)
    user_id = _user_id_of(conn, created["id"])
    start = datetime.combine(date.fromisoformat(day), time(9, 0))

    with pytest.raises(booking_svc.BookingError) as excinfo:
        booking_svc.check_in(
            conn, user_id, created["id"], now=start - timedelta(minutes=15, seconds=1)
        )
    assert excinfo.value.code == "too_early"
    assert (
        conn.execute("SELECT checked_in_at FROM booking WHERE id = ?", (created["id"],)).fetchone()[
            "checked_in_at"
        ]
        is None
    )


def test_check_in_too_late_rejected(app, conn, room):
    """上界必须与 `release_expired` 的释放判据同源：宽限期之后不能再签到。

    两边不同源就会出现「界面说还有效、点签到却被拒」的死区。
    """
    from datetime import datetime

    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021302")
    day = _future()
    created = _book(c, room, day, 9)
    user_id = _user_id_of(conn, created["id"])
    start = datetime.combine(date.fromisoformat(day), time(9, 0))

    # 默认宽限 30 分钟：恰好 30 分钟那一刻仍可签到
    assert (
        booking_svc.check_in(conn, user_id, created["id"], now=start + timedelta(minutes=30))
        == created["code"]
    )

    created2 = _book(c, room, day, 10)
    start2 = datetime.combine(date.fromisoformat(day), time(10, 0))
    with pytest.raises(booking_svc.BookingError) as excinfo:
        booking_svc.check_in(
            conn, user_id, created2["id"], now=start2 + timedelta(minutes=30, seconds=1)
        )
    assert excinfo.value.code == "too_late"


def test_check_in_respects_hold_minutes_setting(app, conn, room):
    """宽限期是可配置的，签到上界必须跟着设置一起动。"""
    from datetime import datetime

    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021303")
    day = _future()
    created = _book(c, room, day, 9)
    user_id = _user_id_of(conn, created["id"])
    start = datetime.combine(date.fromisoformat(day), time(9, 0))

    booking_svc.set_int_setting(conn, booking_svc.SETTING_HOLD_MINUTES, 60, minimum=5, maximum=240)
    # 45 分钟时默认宽限已过，放宽到 60 后应能签到
    assert (
        booking_svc.check_in(conn, user_id, created["id"], now=start + timedelta(minutes=45))
        == created["code"]
    )


def test_check_in_twice_rejected(app, conn, room):
    from datetime import datetime

    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021304")
    day = _future()
    created = _book(c, room, day, 9)
    user_id = _user_id_of(conn, created["id"])
    start = datetime.combine(date.fromisoformat(day), time(9, 0))

    booking_svc.check_in(conn, user_id, created["id"], now=start)
    with pytest.raises(booking_svc.BookingError) as excinfo:
        booking_svc.check_in(conn, user_id, created["id"], now=start)
    assert excinfo.value.code == "already_checked_in"


def test_check_in_cancelled_booking_rejected(app, conn, room):
    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021305")
    day = _future()
    created = _book(c, room, day, 9)
    user_id = _user_id_of(conn, created["id"])
    booking_svc.cancel(conn, user_id, created["id"])

    with pytest.raises(booking_svc.BookingError) as excinfo:
        booking_svc.check_in(conn, user_id, created["id"])
    assert excinfo.value.code == "not_checkinable"


def test_check_in_other_users_booking_is_not_found(app, conn, room):
    """别人的预约要报「不存在」，不能泄露「存在但不属于你」。"""
    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021306")
    other = app.test_client()
    register_user(other, "2021307")
    created = _book(c, room, _future(), 9)

    with pytest.raises(booking_svc.BookingError) as excinfo:
        booking_svc.check_in(conn, _user_id_of(conn, created["id"]) + 1, created["id"])
    assert excinfo.value.code == "not_found"


def test_checkin_endpoint_persists_and_is_idempotent(app, conn, room, monkeypatch):
    """走真 HTTP 路径：端点返回预约码，第二次调用 409。

    用固定的「当前时间」注入签到服务，消除对运行时刻的依赖：以前把预约
    挪到 now.hour，跨整点时 hold_minutes=60 的窗口会突然失效。
    """
    from datetime import datetime

    from app.services import booking as booking_svc

    fixed_now = datetime(2026, 3, 15, 9, 30)
    real_check_in = booking_svc.check_in

    def check_in_at_fixed_time(db, user_id, booking_id, **kwargs):
        return real_check_in(db, user_id, booking_id, now=fixed_now)

    monkeypatch.setattr(booking_svc, "check_in", check_in_at_fixed_time)

    c = app.test_client()
    register_user(c, "2021308")
    admin = _make_admin(app, conn)
    admin.post("/api/admin/settings", json={"hold_minutes": 60})

    created = _book(c, room, _future(), 9)
    # 时段起点固定在 09:00，签到时刻固定在 09:30：必在 60 分钟宽限期内
    with conn:
        conn.execute(
            "UPDATE booking SET day = ?, period = ? WHERE id = ?",
            (fixed_now.date().isoformat(), fixed_now.hour, created["id"]),
        )

    first = c.post(f"/api/bookings/{created['id']}/checkin")
    assert first.status_code == 200
    assert first.get_json()["data"]["code"] == created["code"]

    second = c.post(f"/api/bookings/{created['id']}/checkin")
    assert second.status_code == 409
    assert second.get_json()["code"] == "already_checked_in"


# ---------------------------------------------------------------- 已签到收尾


def _any_user(app, conn, student_no: str = "2021400") -> int:
    """注册（或复用）一个用户，返回其主键，供直接写库的用例满足外键约束。"""
    found = conn.execute('SELECT id FROM "user" WHERE student_no = ?', (student_no,)).fetchone()
    if found:
        return found["id"]
    register_user(app.test_client(), student_no, "签到者")
    return conn.execute('SELECT id FROM "user" WHERE student_no = ?', (student_no,)).fetchone()[
        "id"
    ]


def _finished_booking(
    conn, room_id: int, day: str, period: int, user_id: int, code: str = "ZZZ000"
) -> int:
    """造一条「已签到」的预约（时段可以已结束也可以未结束），返回 booking id。

    直接写库而不是走接口：接口不允许约过去的日子，而「已结束的时段」
    本来就只可能通过时间流逝产生，测试里只能自己造。
    """
    from datetime import datetime

    conn.execute(
        "INSERT OR IGNORE INTO slot (room_id, day, period, booked_count) VALUES (?, ?, ?, 0)",
        (room_id, day, period),
    )
    slot_id = conn.execute(
        "SELECT id FROM slot WHERE room_id = ? AND day = ? AND period = ?",
        (room_id, day, period),
    ).fetchone()["id"]
    conn.execute("UPDATE slot SET booked_count = booked_count + 1 WHERE id = ?", (slot_id,))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, "
        "status, checked_in_at) VALUES (?, ?, ?, ?, ?, ?, 'confirmed', ?)",
        (code, user_id, slot_id, room_id, day, period, stamp),
    )
    return conn.execute("SELECT id FROM booking WHERE code = ?", (code,)).fetchone()["id"]


def test_complete_finished_closes_checked_in_booking(app, conn, room):
    """已签到 + 时段已结束 → `completed`，并归还名额。

    没有这一步，签到过的预约会永远停在 `confirmed`：统计里「有效预约」
    永远偏高，用户列表也永远显示「已确认」。
    """
    from app.services import booking as booking_svc

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    uid = _any_user(app, conn)
    with conn:
        booking_id = _finished_booking(conn, room, yesterday, 23, uid)
    slot_id = conn.execute("SELECT slot_id FROM booking WHERE id = ?", (booking_id,)).fetchone()[
        "slot_id"
    ]
    assert (
        conn.execute("SELECT booked_count FROM slot WHERE id = ?", (slot_id,)).fetchone()[
            "booked_count"
        ]
        == 1
    )

    assert booking_svc.complete_finished(conn) == 1

    row = conn.execute(
        "SELECT status, close_reason, closed_at FROM booking WHERE id = ?",
        (booking_id,),
    ).fetchone()
    assert row["status"] == "completed"
    assert row["close_reason"] == "finished"
    assert row["closed_at"]
    # 名额必须还回去，否则这个时段永远被一条历史记录占着
    assert (
        conn.execute("SELECT booked_count FROM slot WHERE id = ?", (slot_id,)).fetchone()[
            "booked_count"
        ]
        == 0
    )
    # 记录本身保留：历史签到数据有价值
    assert conn.execute("SELECT COUNT(*) AS n FROM booking").fetchone()["n"] == 1


def test_complete_finished_is_idempotent(app, conn, room):
    from app.services import booking as booking_svc

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    with conn:
        _finished_booking(conn, room, yesterday, 23, _any_user(app, conn))

    assert booking_svc.complete_finished(conn) == 1
    assert booking_svc.complete_finished(conn) == 0


def test_complete_finished_leaves_unchecked_booking_alone(app, conn, room):
    """没签到的预约归 `release_expired` 管，不能被标成 `completed`。"""
    from app.services import booking as booking_svc

    c = app.test_client()
    register_user(c, "2021309")
    day = _future(1)
    created = _book(c, room, day, 9)
    with conn:
        conn.execute(
            "UPDATE booking SET day = ?, period = 22 WHERE id = ?",
            ((date.today() - timedelta(days=1)).isoformat(), created["id"]),
        )

    assert booking_svc.complete_finished(conn) == 0
    assert (
        conn.execute("SELECT status FROM booking WHERE id = ?", (created["id"],)).fetchone()[
            "status"
        ]
        == "confirmed"
    )


def test_complete_finished_before_slot_end_does_nothing(app, conn, room):
    """时段还没结束就不能收尾，否则人还在里面座位就没了。

    时段起点和观测时刻都固定，不再依赖运行时刻。
    """
    from datetime import datetime

    from app.services import booking as booking_svc

    start = datetime(2026, 3, 15, 9, 0)
    with conn:
        _finished_booking(conn, room, start.date().isoformat(), start.hour, _any_user(app, conn))

    # 时段结束于 10:00，09:30 还没到
    assert booking_svc.complete_finished(conn, now=start + timedelta(minutes=30)) == 0

    # 推到结束之后一秒，立刻该收尾
    after = start + timedelta(minutes=booking_svc.SLOT_MINUTES, seconds=1)
    assert booking_svc.complete_finished(conn, now=after) == 1


def test_release_and_complete_are_disjoint(app, conn, room):
    """两个定时任务的判据必须互补：同一条预约不能被两边同时处理。"""
    from datetime import datetime

    from app.services import booking as booking_svc

    now = datetime.now()

    # 已签到且未结束（当前整点时段）→ 谁都不该动
    with conn:
        done_id = _finished_booking(
            conn, room, now.date().isoformat(), now.hour, _any_user(app, conn)
        )
    assert booking_svc.release_expired(conn, now=now) == 0
    assert (
        conn.execute("SELECT status FROM booking WHERE id = ?", (done_id,)).fetchone()["status"]
        == "confirmed"
    )

    # 没签到且已超宽限 → 归释放；收尾必须放着不动
    c = app.test_client()
    register_user(c, "2021310")
    missed = _book(c, room, _future(1), 9)
    with conn:
        conn.execute(
            "UPDATE booking SET day = ?, period = 8 WHERE id = ?",
            ((date.today() - timedelta(days=1)).isoformat(), missed["id"]),
        )
    # 取「当前整点时段刚开始」作为观测时刻，而不是写死 12:00：上面那条已签到的
    # 预约落在 now.hour 那一档，如果写死中午，凌晨跑测试时它早就结束了，
    # 收尾会把它算进去，于是断言 0 变成 1 —— 这是测试自身的时间依赖，不是缺陷。
    stale = now.replace(minute=0, second=0, microsecond=0)
    assert booking_svc.complete_finished(conn, now=stale) == 0
    assert booking_svc.release_expired(conn, now=stale) == 1


# ---------------------------------------------------------------- 管理端


def _make_admin(app, conn, student_no: str = "9000001"):
    """把已注册用户提权为管理员（测试里绕过 UI 直接改库）。"""
    c = app.test_client()
    register_user(c, student_no, "管理员")
    with conn:
        conn.execute("UPDATE \"user\" SET role = 'admin' WHERE student_no = ?", (student_no,))
    return c


def test_duplicate_room_name_rejected_not_500(app, conn):
    """重名房间必须返回 409，而不是 500。

    `room.name` 上有 UNIQUE 约束，而重名是个再正常不过的输入失误。
    以前没接住 `sqlite3.IntegrityError`，管理员建重名房间时拿到的是
    「服务器内部错误」，既看不出原因，也会被当成系统故障去排查。

    这条测试以前叫 `test_duplicate_room_name_allowed_but_validated`，
    注释还写着「重名允许」—— 和 schema 里的 UNIQUE 完全矛盾，是
    一个说谎的测试：它只断言了空名 400，从没验证过重名的情况。
    """
    c = _make_admin(app, conn)

    ok = c.post("/api/admin/rooms", json={"name": "A101", "capacity": 4})
    assert ok.status_code == 201

    dup = c.post("/api/admin/rooms", json={"name": "A101", "capacity": 4})
    assert dup.status_code == 409
    assert dup.get_json()["code"] == "room_name_taken"
    assert "A101" in dup.get_json()["error"]

    # 前后空格不能绕过唯一性：存储前已经 strip 过了
    dup2 = c.post("/api/admin/rooms", json={"name": "  A101  ", "capacity": 4})
    assert dup2.status_code == 409

    empty = c.post("/api/admin/rooms", json={"name": "   ", "capacity": 4})
    assert empty.status_code == 400
    assert empty.get_json()["code"] == "bad_request"


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({"name": "X", "capacity": 0}, "容量 0 无意义"),
        ({"name": "X", "capacity": 9999}, "容量过大"),
        ({"name": "X", "capacity": "abc"}, "容量非数字会 500 而不是 400"),
        ({"name": "X", "open_period": 22, "close_period": 8}, "结束早于开始"),
        ({"name": "X", "open_period": 25}, "时段越界"),
        ({"name": "X", "kind": "gym"}, "未知房间类型"),
    ],
)
def test_create_room_rejects_bad_input(app, conn, payload, reason):
    """所有管理端入参都必须在服务端校验。

    前端 `<input type="number">` 挡不住直接调接口的人，未校验会在
    DB 层抛 IntegrityError 变成 500（容量 0 会直接被 CHECK 拒绝）。
    """
    c = _make_admin(app, conn)
    resp = c.post("/api/admin/rooms", json=payload)

    assert resp.status_code == 400, f"{reason}：期望 400，实际 {resp.status_code}"
    assert resp.get_json()["code"] == "bad_request"


def test_close_slots_validates_day(app, conn, room):
    """关闭时段接口不能因为非法日期而 500。"""
    c = _make_admin(app, conn)

    bad = c.post("/api/admin/slots/close", json={"room_id": room, "day": "2025-1-1"})
    assert bad.status_code == 400

    ok = c.post("/api/admin/slots/close", json={"room_id": room, "day": _future()})
    assert ok.status_code == 200


def test_admin_stats_shape(app, conn):
    c = _make_admin(app, conn)
    data = c.get("/api/admin/stats").get_json()["data"]

    assert set(data) == {
        "active_bookings",
        "total_bookings",
        "completed_bookings",
        "released_bookings",
        "users",
        "rooms",
        "settings",
    }
    assert data["users"] == 1
    assert data["active_bookings"] == 0
    # 统计卡直接展示策略快照，省得管理员再点一次设置
    assert data["settings"]["max_advance_days"] >= 1
    assert data["settings"]["hold_minutes"] >= 5


def test_stats_counts_completed_and_released(app, conn, room):
    """`completed` 与 `released` 是两个真实存在的终态，统计必须能区分。

    这两个计数以前根本不存在，而 `completed` 状态全仓从未被写入过——
    也就是说「已完成」只在 UI 的枚举里出现过，数据库里永远是 0。
    """
    c = _make_admin(app, conn)
    day = _future()

    done = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 9}).get_json()[
        "data"
    ]
    lost = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10}).get_json()[
        "data"
    ]
    live = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 11}).get_json()[
        "data"
    ]

    with conn:
        # 已签到并超过时段结束时间 → 应被 complete_finished 收尾
        conn.execute(
            "UPDATE booking SET status = 'completed', close_reason = 'finished' WHERE id = ?",
            (done["id"],),
        )
        conn.execute(
            "UPDATE booking SET status = 'released', close_reason = 'timeout' WHERE id = ?",
            (lost["id"],),
        )

    data = c.get("/api/admin/stats").get_json()["data"]
    assert data["active_bookings"] == 1
    assert data["completed_bookings"] == 1
    assert data["released_bookings"] == 1
    # 三个终态加起来必须等于总数，否则统计口径就不自洽了
    assert data["active_bookings"] + data["completed_bookings"] + data["released_bookings"] == 3
    assert live["id"] != done["id"]


def test_room_deactivate_blocks_new_booking(app, conn, room):
    """停用房间后不能再预约，但已有预约不被偷偷取消。"""
    c = _make_admin(app, conn)
    day = _future()

    first = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10})
    assert first.status_code == 201, first.get_json()

    off = c.post(f"/api/admin/rooms/{room}/active", json={"active": False})
    assert off.status_code == 200
    body = off.get_json()["data"]
    assert body["active"] is False
    # 已有预约必须计入 affected，管理员据此去通知用户
    assert body["affected"] == 1

    blocked = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 11})
    assert blocked.status_code == 404
    assert blocked.get_json()["code"] == "room_not_found"

    # 老预约还在，用户仍能取消它
    old = c.get("/api/bookings").get_json()["data"]["items"]
    assert len(old) == 1

    on = c.post(f"/api/admin/rooms/{room}/active", json={"active": True})
    assert on.status_code == 200
    assert on.get_json()["data"]["active"] is True

    again = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 11})
    assert again.status_code == 201, "恢复房间后应该可以继续预约"


def test_room_active_requires_bool_and_existing_room(app, conn, room):
    """`active` 必须是真正的布尔值；不存在的房间要 404 而不是静默成功。"""
    c = _make_admin(app, conn)

    bad = c.post(f"/api/admin/rooms/{room}/active", json={"active": "false"})
    assert bad.status_code == 400
    assert bad.get_json()["code"] == "bad_request"

    missing = c.post("/api/admin/rooms/99999/active", json={"active": False})
    assert missing.status_code == 404
    assert missing.get_json()["code"] == "room_not_found"


def test_room_active_requires_admin(client, room):
    register_user(client, "2021888")
    resp = client.post(f"/api/admin/rooms/{room}/active", json={"active": False})
    assert resp.status_code == 403


def test_bookings_pagination(app, conn, room):
    """分页必须返回稳定的一页，且 total 是过滤后的总数。"""
    c = _make_admin(app, conn)
    day = _future()

    # 同一用户同一个 (day, period) 只能有一个生效预约，所以只能用不同时段；
    # 房间默认 08:00-22:00，共 14 个时段，足够造 6 条。
    for period in range(8, 14):
        resp = c.post("/api/bookings", json={"room_id": room, "day": day, "period": period})
        assert resp.status_code == 201, resp.get_json()

    page1 = c.get("/api/bookings?page=1&per_page=4").get_json()["data"]
    assert page1["total"] == 6
    assert page1["pages"] == 2
    assert page1["per_page"] == 4
    assert len(page1["items"]) == 4

    page2 = c.get("/api/bookings?page=2&per_page=4").get_json()["data"]
    assert len(page2["items"]) == 2

    # 两页不能有重复项，否则前端翻页会看到同一张卡两次
    ids1 = {b["id"] for b in page1["items"]}
    ids2 = {b["id"] for b in page2["items"]}
    assert ids1.isdisjoint(ids2)

    beyond = c.get("/api/bookings?page=99&per_page=4").get_json()["data"]
    assert beyond["items"] == []
    assert beyond["total"] == 6


def test_bookings_pagination_validates_params(app, conn, room):
    """page/per_page 必须校验，`per_page=0` 或负数会导致 SQL LIMIT 报错。"""
    c = _make_admin(app, conn)

    assert c.get("/api/bookings?per_page=0").status_code == 400
    assert c.get("/api/bookings?per_page=101").status_code == 400
    assert c.get("/api/bookings?page=0").status_code == 400
    assert c.get("/api/bookings?page=abc").status_code == 400
    # 越界的 per_page 会被挡住，但合法的 100 要放过
    assert c.get("/api/bookings?per_page=100").status_code == 200


def test_availability_marks_mine(app, conn, room):
    """`mine` 标记必须来自服务端。

    前端预约列表是分页的，如果「已约」靠前端从列表反推，
    第 2 页上的预约在网格里会被错标成「可约」。
    """
    c = _make_admin(app, conn)
    day = _future()
    assert (
        c.post("/api/bookings", json={"room_id": room, "day": day, "period": 9}).status_code == 201
    )

    rooms = c.get(f"/api/availability?day={day}").get_json()["data"]["rooms"]
    target = next(r for r in rooms if r["room_id"] == room)
    by_period = {s["period"]: s for s in target["slots"]}

    assert by_period[9]["mine"] is True
    assert by_period[10]["mine"] is False

    # 未登录用户也能看网格，只是没有 mine 标记
    anon = app.test_client()
    anon_rooms = anon.get(f"/api/availability?day={day}").get_json()["data"]["rooms"]
    anon_target = next(r for r in anon_rooms if r["room_id"] == room)
    assert all(s["mine"] is False for s in anon_target["slots"])


def test_admin_room_list_includes_inactive(app, conn, room):
    """管理端列表必须包含已停用房间，否则停用后再也找不到它、无法恢复。"""
    c = _make_admin(app, conn)
    c.post(f"/api/admin/rooms/{room}/active", json={"active": False})

    rooms = c.get("/api/admin/rooms").get_json()["data"]
    target = next(r for r in rooms if r["id"] == room)
    assert target["active"] == 0

    # 对外的房间列表则必须把它排除掉
    public = c.get("/api/rooms").get_json()["data"]
    assert all(r["id"] != room for r in public)


# ---------------------------------------------------------------- 关闭时段


def test_close_slots_on_fresh_day_actually_blocks_booking(app, conn, room):
    """关闭一个**从没人约过**的日期，必须真的关上。

    这是缺陷 A 的原始复现：`slot` 表是懒创建的（第一次有人预约才写入
    那一行）。旧实现直接 `UPDATE slot SET closed = 1 WHERE ...`，对一个
    还没有任何 slot 行的日期，影响 0 行却返回 200 —— 管理员以为关掉了，
    用户照样能约上，一直到有人踩到才暴露，而且完全无迹可寻。

    所以这里特意**先不预约**，直接关，再验证预约被拒。如果实现退回去
    直接 UPDATE，这条测试会立刻变红。
    """
    c = _make_admin(app, conn)
    day = _future(2)

    # 确认前提：这个日期确实一行 slot 都没有
    before = conn.execute(
        "SELECT COUNT(*) FROM slot WHERE room_id = ? AND day = ?", (room, day)
    ).fetchone()[0]
    assert before == 0, "测试前提不成立：该日期已有 slot 行"

    resp = c.post("/api/admin/slots/close", json={"room_id": room, "day": day})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    # 08:00-22:00 共 14 个时段，全关就该是 14
    assert body["closed"] == 14, body
    assert body["affected"] == 0

    # 关键断言：现在预约必须被拒
    blocked = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10})
    assert blocked.status_code == 409
    assert blocked.get_json()["code"] == "slot_closed"

    # 网格上也要显示为已关闭，否则用户看到一个能点但点不动的格子
    rooms = c.get(f"/api/availability?day={day}").get_json()["data"]["rooms"]
    target = next(r for r in rooms if r["room_id"] == room)
    assert all(s["closed"] for s in target["slots"])


def test_close_only_given_periods(app, conn, room):
    """只关指定时段时，其余时段必须照常可约。"""
    c = _make_admin(app, conn)
    day = _future(2)

    resp = c.post(
        "/api/admin/slots/close",
        json={"room_id": room, "day": day, "periods": [10, 11, 12]},
    )
    assert resp.status_code == 200
    assert resp.get_json()["data"]["closed"] == 3

    assert (
        c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10}).get_json()["code"]
        == "slot_closed"
    )
    assert (
        c.post("/api/bookings", json={"room_id": room, "day": day, "period": 13}).status_code == 201
    )


def test_open_slots_restores_booking(app, conn, room):
    """撤销关闭后必须能重新预约（维修结束要能放开）。"""
    c = _make_admin(app, conn)
    day = _future(2)

    c.post("/api/admin/slots/close", json={"room_id": room, "day": day})
    assert (
        c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10}).status_code == 409
    )

    opened = c.post("/api/admin/slots/open", json={"room_id": room, "day": day})
    assert opened.status_code == 200
    assert opened.get_json()["data"]["closed"] == 14

    again = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10})
    assert again.status_code == 201, again.get_json()


def test_close_slots_reports_affected_bookings(app, conn, room):
    """关闭时要把会被影响的预约数报出来，管理员据此去通知人。"""
    c = _make_admin(app, conn)
    day = _future(2)
    assert (
        c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10}).status_code == 201
    )
    assert (
        c.post("/api/bookings", json={"room_id": room, "day": day, "period": 11}).status_code == 201
    )

    resp = c.post(
        "/api/admin/slots/close",
        json={"room_id": room, "day": day, "periods": [10]},
    )
    # 只关了 10 点，受影响的是那 1 条，不是 2 条
    assert resp.get_json()["data"]["affected"] == 1

    # 已有预约不会被偷偷取消
    items = c.get("/api/bookings").get_json()["data"]["items"]
    assert len(items) == 2


def test_close_slots_rejects_bad_payload(app, conn, room):
    """关闭接口的入参校验：空数组、非数组、越界时段、不存在的房间。"""
    c = _make_admin(app, conn)
    day = _future(2)

    empty = c.post("/api/admin/slots/close", json={"room_id": room, "day": day, "periods": []})
    assert empty.status_code == 400
    assert empty.get_json()["code"] == "bad_request"

    not_list = c.post("/api/admin/slots/close", json={"room_id": room, "day": day, "periods": 10})
    assert not_list.status_code == 400

    out_of_range = c.post(
        "/api/admin/slots/close", json={"room_id": room, "day": day, "periods": [99]}
    )
    assert out_of_range.status_code == 400

    missing_room = c.post("/api/admin/slots/close", json={"room_id": 99999, "day": day})
    assert missing_room.status_code == 404
    assert missing_room.get_json()["code"] == "room_not_found"


def test_close_slots_can_target_inactive_room(app, conn, room):
    """停用的房间也要能被关闭。

    停用只是拦住新预约，房间本身还在；寒假要统一关掉整栋楼时，
    管理员会先停用再关时段。如果关闭接口要求房间 active，这一步就
    永远做不成，只能等重新启用后再关，顺序被绑死了。
    """
    c = _make_admin(app, conn)
    day = _future(2)
    c.post(f"/api/admin/rooms/{room}/active", json={"active": False})

    resp = c.post("/api/admin/slots/close", json={"room_id": room, "day": day})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["closed"] == 14


# ---------------------------------------------------------------- 预约策略


def test_settings_roundtrip(app, conn):
    """策略改完要立刻读得到，并且不需要重启进程。"""
    c = _make_admin(app, conn)

    initial = c.get("/api/admin/settings").get_json()["data"]
    assert initial["max_advance_days"] >= 1
    assert initial["hold_minutes"] >= 5
    assert initial["limits"]["max_advance_days"]["max"] >= 30

    saved = c.post("/api/admin/settings", json={"max_advance_days": 3, "hold_minutes": 45})
    assert saved.status_code == 200, saved.get_json()
    data = saved.get_json()["data"]
    assert data["max_advance_days"] == 3
    assert data["hold_minutes"] == 45

    # 重新读一次，确认真落库了而不是只回显请求体
    again = c.get("/api/admin/settings").get_json()["data"]
    assert again["max_advance_days"] == 3
    assert again["hold_minutes"] == 45


def test_settings_change_takes_effect_immediately(app, conn, room):
    """把「可提前天数」调小之后，原本合法的远期日期要立刻变成非法。"""
    c = _make_admin(app, conn)
    assert (
        c.post("/api/bookings", json={"room_id": room, "day": _future(5), "period": 10}).status_code
        == 201
    )

    c.post("/api/admin/settings", json={"max_advance_days": 2})
    resp = c.post("/api/bookings", json={"room_id": room, "day": _future(5), "period": 11})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "too_far"

    # /api/days 也要跟着变，否则下拉框里全是约不了的日期。
    # limit=2 表示「今天 + 之后 2 天」共 3 个可选日期。
    days = c.get("/api/days").get_json()["data"]
    assert len(days) == 3
    assert days[0]["day"] == date.today().isoformat()
    assert days[-1]["day"] == _future(2)


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({"max_advance_days": 0}, "0 天等于不能约"),
        ({"max_advance_days": 999}, "上限防止管理端误填"),
        ({"max_advance_days": "abc"}, "非数字必须 400 而不是 500"),
        ({"hold_minutes": 0}, "宽限期 0 分钟等于签不上到"),
        ({"hold_minutes": 10000}, "宽限期过大会让时段永不被释放"),
    ],
)
def test_settings_reject_out_of_range(app, conn, payload, reason):
    c = _make_admin(app, conn)
    resp = c.post("/api/admin/settings", json=payload)
    assert resp.status_code == 400, f"{reason}：期望 400，实际 {resp.status_code}"
    assert resp.get_json()["code"] == "bad_request"

    # 被拒之后库里必须还是原值，不能写进去一半
    current = c.get("/api/admin/settings").get_json()["data"]
    for key in payload:
        assert current[key] != payload[key]


def test_settings_requires_admin(client):
    register_user(client, "2021900")
    assert client.get("/api/admin/settings").status_code == 403
    assert client.post("/api/admin/settings", json={"hold_minutes": 30}).status_code == 403


def test_hold_minutes_controls_release_grace(app, conn, room):
    """宽限期是「签到截止」和「自动释放」的共同判据，不能各说各话。

    历史上签到窗口是硬编码 15 分钟、释放宽限是 30 分钟，中间有 15 分钟
    的死区：用户点签到被告知「已经超时」，但那个时段其实已经释放了、
    界面上却还显示「已约」。这里锁死两者同源。
    """
    from datetime import datetime

    from app.services import booking as booking_svc

    c = _make_admin(app, conn)
    day = _future(1)
    created = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 9}).get_json()[
        "data"
    ]

    c.post("/api/admin/settings", json={"hold_minutes": 60})

    # 时段开始后 45 分钟：宽限 60 分钟内，不该被释放
    start = date.fromisoformat(day)
    at_45 = datetime.combine(start, time(9, 45))
    assert booking_svc.release_expired(conn, now=at_45) == 0

    # 时段开始后 90 分钟：超出宽限，必须被释放
    at_90 = datetime.combine(start, time(10, 30))
    assert booking_svc.release_expired(conn, now=at_90) == 1

    status = conn.execute(
        "SELECT status, close_reason FROM booking WHERE id = ?", (created["id"],)
    ).fetchone()
    assert status["status"] == "released"
    assert status["close_reason"] == "no_checkin"


# ---------------------------------------------------------------- 取消时间限制


def test_cancel_rejected_once_slot_has_started(app, conn, room):
    """时段开始后不能再取消。

    以前任何时刻都能取消，结果是：早上 8 点的时段，10 点的同学还能点
    「取消」把名额还回来 —— 可那个时段早已过去，还回来的额度谁也用不上，
    却让统计里多出一条「主动取消」，掩盖了真正该负责的「没签到」。
    释放逻辑本来就按「没签到」处理，取消必须让位给它。
    """
    from datetime import datetime

    from app.services import booking as booking_svc

    c = _make_admin(app, conn)
    day = _future(1)
    created = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 9}).get_json()[
        "data"
    ]
    user_id = conn.execute("SELECT user_id FROM booking WHERE id = ?", (created["id"],)).fetchone()[
        "user_id"
    ]

    start = datetime.combine(date.fromisoformat(day), time(9, 0))

    # 开始前 1 分钟还能取消
    booking_svc.cancel(conn, user_id, created["id"], now=start - timedelta(minutes=1))

    # 重新建一条，验证开始之后确实拦得住
    created2 = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 10}).get_json()[
        "data"
    ]
    start2 = datetime.combine(date.fromisoformat(day), time(10, 0))

    # 恰好开始那一刻也算已开始（>= 而非 >），边界不能留缝
    for moment in (start2, start2 + timedelta(seconds=1)):
        with pytest.raises(booking_svc.BookingError) as excinfo:
            booking_svc.cancel(conn, user_id, created2["id"], now=moment)
        assert excinfo.value.code == "cancel_too_late"


def test_cancel_too_late_is_409_not_500(app, conn, room):
    """错误码要映射成 409，且给出能照着做的提示。"""
    c = _make_admin(app, conn)
    day = _future(1)
    created = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 9}).get_json()[
        "data"
    ]

    # 把这条预约挪到今天 0 点开始 —— 无论如何都已经过去了
    with conn:
        conn.execute(
            "UPDATE booking SET day = ?, period = 0 WHERE id = ?",
            (date.today().isoformat(), created["id"]),
        )

    resp = c.delete(f"/api/bookings/{created['id']}")
    assert resp.status_code == 409, resp.get_json()
    body = resp.get_json()
    assert body["code"] == "cancel_too_late"
    assert "签到" in body["error"]


# ---------------------------------------------------------------- 预约状态筛选


def test_list_bookings_status_filter(app, conn, room):
    """`status` 参数要精确筛选，且和 `all=1` 能叠加。"""
    c = _make_admin(app, conn)
    c.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})
    booked = c.post(
        "/api/bookings", json={"room_id": room, "day": _future(1), "period": 10}
    ).get_json()["data"]
    assert c.delete(f"/api/bookings/{booked['id']}").status_code == 200

    only_cancelled = c.get("/api/bookings?all=1&status=cancelled").get_json()["data"]
    assert [b["status"] for b in only_cancelled["items"]] == ["cancelled"]
    assert only_cancelled["total"] == 1

    only_confirmed = c.get("/api/bookings?status=confirmed").get_json()["data"]
    assert only_confirmed["total"] == 1
    assert all(b["status"] == "confirmed" for b in only_confirmed["items"])

    # 不带 status、不带 all：默认只看有效预约
    default = c.get("/api/bookings").get_json()["data"]
    assert [b["status"] for b in default["items"]] == ["confirmed"]


def test_list_bookings_rejects_bad_status(app, conn):
    """非法状态值要 400，而不是静默返回空列表。"""
    c = _make_admin(app, conn)
    resp = c.get("/api/bookings?status=whatever")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "bad_request"


# ---------------------------------------------------------------- 管理端查询


def test_admin_bookings_lists_everyone(app, conn, room):
    """管理端查询要看到所有人的预约，带学号和姓名。"""
    admin = _make_admin(app, conn)
    other = app.test_client()
    info = register_user(other, "2021200", "李四")
    other.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 11})

    data = admin.get("/api/admin/bookings").get_json()["data"]
    assert data["total"] == 1
    item = data["items"][0]
    assert item["student_no"] == "2021200"
    assert item["user_name"] == "李四"
    assert item["room_name"] == "A101"
    assert item["period"] == 11
    # 学生本人的列表接口拿不到别人的记录，管理端必须能
    assert other.get("/api/bookings?all=1").get_json()["data"]["total"] == 1
    assert info["student_no"] == "2021200"


def test_admin_bookings_filters(app, conn, room, big_room):
    """日期/房间/状态/关键字四个筛选要能组合。"""
    admin = _make_admin(app, conn)
    other = app.test_client()
    register_user(other, "2021300", "王五")
    other.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})
    other.post("/api/bookings", json={"room_id": big_room, "day": _future(2), "period": 9})

    by_room = admin.get(f"/api/admin/bookings?room_id={big_room}").get_json()["data"]
    assert by_room["total"] == 1
    assert by_room["items"][0]["room_name"] == "B201"

    by_day = admin.get(f"/api/admin/bookings?day={_future(1)}").get_json()["data"]
    assert by_day["total"] == 1

    by_status = admin.get("/api/admin/bookings?status=confirmed").get_json()["data"]
    assert by_status["total"] == 2

    by_keyword = admin.get("/api/admin/bookings?q=王五").get_json()["data"]
    assert by_keyword["total"] == 2

    nothing = admin.get("/api/admin/bookings?q=不存在的人").get_json()["data"]
    assert nothing["total"] == 0
    assert nothing["items"] == []


def test_admin_bookings_keyword_escapes_like_wildcards(app, conn, room):
    """`%` 和 `_` 必须当字面量，不能当成 LIKE 通配符。

    不转义的话，搜「_」会把所有记录都匹配出来，看着像「搜索没生效」。
    """
    admin = _make_admin(app, conn)
    other = app.test_client()
    register_user(other, "2021400", "赵六")
    other.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})

    assert admin.get("/api/admin/bookings?q=%25").get_json()["data"]["total"] == 0
    assert admin.get("/api/admin/bookings?q=_").get_json()["data"]["total"] == 0
    # 正常关键字仍然能搜到
    assert admin.get("/api/admin/bookings?q=赵六").get_json()["data"]["total"] == 1


def test_admin_bookings_pagination(app, conn, big_room):
    """分页要真的切片，且总数是全量而不是当前页。"""
    admin = _make_admin(app, conn)
    other = app.test_client()
    register_user(other, "2021500", "孙七")
    for period in range(8, 13):
        resp = other.post(
            "/api/bookings",
            json={"room_id": big_room, "day": _future(1), "period": period},
        )
        assert resp.status_code == 201, resp.get_json()

    first = admin.get("/api/admin/bookings?per_page=2&page=1").get_json()["data"]
    assert len(first["items"]) == 2
    assert first["total"] == 5
    assert first["pages"] == 3

    last = admin.get("/api/admin/bookings?per_page=2&page=3").get_json()["data"]
    assert len(last["items"]) == 1

    # 越界页返回空列表而不是 500
    over = admin.get("/api/admin/bookings?per_page=2&page=99").get_json()["data"]
    assert over["items"] == []
    assert over["total"] == 5


def test_admin_bookings_requires_admin(client):
    register_user(client, "2021600")
    assert client.get("/api/admin/bookings").status_code == 403
    assert client.get("/api/admin/bookings.csv").status_code == 403


# ---------------------------------------------------------------- CSV 导出


def _parse_csv(text: str) -> list[list[str]]:
    import csv
    import io

    return list(csv.reader(io.StringIO(text)))


def test_export_csv_has_bom_and_headers(app, conn, room):
    """导出必须带 BOM，否则 Excel 打开是乱码。"""
    admin = _make_admin(app, conn)
    admin.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})

    resp = admin.get("/api/admin/bookings.csv")
    assert resp.status_code == 200
    assert resp.mimetype == "text/csv"

    raw = resp.get_data()
    assert raw.startswith(b"\xef\xbb\xbf"), "缺少 UTF-8 BOM，Excel 会按 GBK 解码"

    from app.services import booking as booking_svc

    rows = _parse_csv(raw.decode("utf-8-sig"))
    assert tuple(rows[0]) == booking_svc.EXPORT_HEADERS
    assert len(rows) == 2
    assert rows[1][3] == "A101"


def test_export_csv_repeats_header_and_filename(app, conn, room):
    """`Content-Disposition` 要同时给 ASCII 兜底名和 UTF-8 名。"""
    admin = _make_admin(app, conn)
    admin.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})

    resp = admin.get("/api/admin/bookings.csv")
    disposition = resp.headers["Content-Disposition"]
    assert "attachment" in disposition
    assert "filename*=UTF-8''" in disposition
    # 中文文件名不能直接裸写进 header，必须是百分号编码
    assert "\\u9884\\u7ea6" not in disposition
    assert resp.headers["Cache-Control"] == "no-store"


def test_export_csv_neutralises_formula_injection(app, conn, room):
    """以 `=`/`+`/`-`/`@` 开头的单元格要转义。

    Excel 会把 `=cmd|...` 当公式执行，这是 CSV 注入。学号、姓名都是
    用户可控输入，必须挡住。
    """
    admin = _make_admin(app, conn)
    evil = app.test_client()
    register_user(evil, "2021700", "=1+1")
    evil.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})

    resp = admin.get("/api/admin/bookings.csv")
    rows = _parse_csv(resp.get_data().decode("utf-8-sig"))
    name_cell = rows[1][6]
    assert name_cell == "'=1+1", f"公式没被转义：{name_cell!r}"


def test_export_csv_applies_filters(app, conn, room, big_room):
    """导出用的是筛选条件，不是全量。"""
    admin = _make_admin(app, conn)
    other = app.test_client()
    register_user(other, "2021800", "周八")
    other.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})
    other.post("/api/bookings", json={"room_id": big_room, "day": _future(2), "period": 9})

    full = admin.get("/api/admin/bookings.csv")
    assert len(_parse_csv(full.get_data().decode("utf-8-sig"))) == 3  # 表头 + 2 行

    filtered = admin.get(f"/api/admin/bookings.csv?room_id={big_room}")
    rows = _parse_csv(filtered.get_data().decode("utf-8-sig"))
    assert len(rows) == 2
    assert rows[1][3] == "B201"


def test_export_csv_empty_is_valid(app, conn):
    """没有数据时也要是一份能打开的 CSV，只有表头。"""
    admin = _make_admin(app, conn)
    resp = admin.get("/api/admin/bookings.csv")
    assert resp.status_code == 200
    rows = _parse_csv(resp.get_data().decode("utf-8-sig"))
    assert len(rows) == 1


# ---------------------------------------------------------------- 改密踢下线


def test_change_password_invalidates_other_sessions(app, conn):
    """改密后其它设备上的会话必须失效。"""
    c = app.test_client()
    register_user(c, "2021901", "钱九")

    # 另一台「设备」：同一个应用、独立的 cookie jar
    other = app.test_client()
    assert (
        other.post(
            "/api/login", json={"student_no": "2021901", "password": "password123"}
        ).status_code
        == 200
    )
    assert other.get("/api/me").get_json()["data"] is not None

    assert (
        c.post(
            "/api/password",
            json={"old_password": "password123", "new_password": "newpassword456"},
        ).status_code
        == 200
    )

    # 改密的那台自己还在线
    assert c.get("/api/me").get_json()["data"] is not None
    # 另一台被踢：`/api/me` 本身不套登录校验，未登录时返回 200 + data=null，
    # 所以这里断言的是「认不出用户了」，不是状态码。
    assert other.get("/api/me").get_json()["data"] is None
    # 被踢的会话连业务接口也调不动
    assert other.get("/api/bookings").status_code == 401
    # 用新密码能重新登录，旧密码不行
    assert (
        other.post(
            "/api/login", json={"student_no": "2021901", "password": "password123"}
        ).status_code
        == 401
    )
    assert (
        other.post(
            "/api/login", json={"student_no": "2021901", "password": "newpassword456"}
        ).status_code
        == 200
    )


def test_change_password_rejects_wrong_old(app, conn):
    """原密码打错不能把会话踢掉 —— 否则输错一次就得重新登录。"""
    c = app.test_client()
    register_user(c, "2021902", "吴十")

    resp = c.post(
        "/api/password",
        json={"old_password": "wrongone", "new_password": "newpassword456"},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "old_password_wrong"
    # 会话还活着
    assert c.get("/api/me").get_json()["data"] is not None


def test_change_password_is_not_weak(app, conn):
    """新密码不能太短，也不能和原密码一样。"""
    c = app.test_client()
    register_user(c, "2021903", "郑一")

    short = c.post(
        "/api/password",
        json={"old_password": "password123", "new_password": "short"},
    )
    assert short.status_code == 400
    assert short.get_json()["code"] == "weak_password"

    same = c.post(
        "/api/password",
        json={"old_password": "password123", "new_password": "password123"},
    )
    assert same.status_code == 400
    assert same.get_json()["code"] == "weak_password"


# ---------------------------------------------------------------- 登录节流


def test_login_throttled_after_repeated_failures(app, conn):
    """连续输错要锁定，且锁定期间**正确密码也进不去**。

    只拦密码错误是没用的 —— 攻击者不需要知道密码对不对，他只需要
    不停地猜。锁定的意义在于让「继续猜」这件事本身不可能。
    """
    c = app.test_client()
    register_user(c, "2022001", "冯二")

    # 前 4 次是普通的「密码错」，第 5 次撞到阈值，当场告知已被锁定
    for i in range(4):
        resp = c.post("/api/login", json={"student_no": "2022001", "password": "wrongpass"})
        assert resp.status_code == 401, f"第 {i + 1} 次不该被锁"
        assert resp.get_json()["code"] == "bad_credentials"

    fifth = c.post("/api/login", json={"student_no": "2022001", "password": "wrongpass"})
    assert fifth.status_code == 429
    assert fifth.get_json()["code"] == "too_many_attempts"

    locked = c.post("/api/login", json={"student_no": "2022001", "password": "password123"})
    assert locked.status_code == 429
    assert locked.get_json()["code"] == "too_many_attempts"


def test_login_success_resets_failure_counter(app, conn):
    """成功登录要清零计数，否则「偶尔错两次」攒到 5 次就被锁。"""
    c = app.test_client()
    register_user(c, "2022002", "陈三")

    for _ in range(2):
        c.post("/api/login", json={"student_no": "2022002", "password": "wrongpass"})
    assert (
        c.post("/api/login", json={"student_no": "2022002", "password": "password123"}).status_code
        == 200
    )

    # 计数已清零，再错 4 次也不该被锁
    for _ in range(4):
        resp = c.post("/api/login", json={"student_no": "2022002", "password": "wrongpass"})
        assert resp.status_code == 401, "旧计数没清零"
    assert (
        c.post("/api/login", json={"student_no": "2022002", "password": "password123"}).status_code
        == 200
    )


def test_login_throttle_window_expires(app, conn):
    """窗口过期后计数作废，不能永久锁号。"""
    from datetime import datetime
    from datetime import timedelta as td

    from app.services import auth as auth_svc

    c = app.test_client()
    register_user(c, "2022003", "褚四")

    base = datetime(2026, 1, 1, 9, 0)
    for i in range(5):
        with pytest.raises(auth_svc.AuthError):
            auth_svc.authenticate(conn, "2022003", "wrongpass", now=base + td(seconds=i))

    with pytest.raises(auth_svc.AuthError) as excinfo:
        auth_svc.authenticate(conn, "2022003", "password123", now=base + td(minutes=10))
    assert excinfo.value.code == "too_many_attempts"

    # 过了 15 分钟窗口，老失败记录不再计数
    user = auth_svc.authenticate(conn, "2022003", "password123", now=base + td(minutes=16))
    assert user.student_no == "2022003"


def test_purge_old_attempts_cleans_up(app, conn):
    """过期记录要能清掉，否则表会一直长。"""
    from datetime import datetime
    from datetime import timedelta as td

    from app.services import auth as auth_svc

    c = app.test_client()
    register_user(c, "2022004", "卫五")
    base = datetime(2026, 1, 1, 9, 0)
    for i in range(3):
        with pytest.raises(auth_svc.AuthError):
            auth_svc.authenticate(conn, "2022004", "wrongpass", now=base + td(seconds=i))

    removed = auth_svc.purge_old_attempts(conn, now=base + td(hours=2))
    assert removed == 3
    assert auth_svc.purge_old_attempts(conn, now=base + td(hours=2)) == 0


def test_admin_release_endpoint_also_purges_attempts(app, conn, room):
    """后台「立刻跑一次」必须干定时任务干的全部三件事。

    这条路以前漏了清理 `login_attempt`：脚本里有、接口里没有。管理员点
    按钮验证「清理是否生效」时看到表还在长，会以为功能坏了 —— 而真正的
    原因只是两条路径做的事不一样。这条测试盯住两边的一致性。
    """
    from datetime import datetime
    from datetime import timedelta as td

    admin = _make_admin(app, conn)
    admin.post("/api/bookings", json={"room_id": room, "day": _future(1), "period": 9})

    # 造 2 条陈旧的失败记录（时间推到窗口之外）
    stale = datetime.now() - td(hours=5)
    with conn:
        conn.executemany(
            "INSERT INTO login_attempt (student_no, at) VALUES (?, ?)",
            [("2021999", stale.strftime("%Y-%m-%d %H:%M:%S"))] * 2,
        )

    data = admin.post("/api/admin/release-expired").get_json()["data"]
    # 三个计数都要在响应里，前端据此显示「清理 N 条」
    assert set(data) == {"released", "completed", "purged"}
    assert data["purged"] == 2

    left = conn.execute("SELECT COUNT(*) FROM login_attempt").fetchone()[0]
    assert left == 0, "陈旧失败记录没被清掉"

    # 再跑一次必须是 0，不能重复计数
    again = admin.post("/api/admin/release-expired").get_json()["data"]
    assert again["purged"] == 0


# ---------------------------------------------------------------- 注册校验


@pytest.mark.parametrize(
    "student_no,reason",
    [
        ("123", "太短"),
        ("1234567890123", "太长"),
        ("2021 001", "含空格"),
        ("2021-001", "含标点"),
    ],
)
def test_register_rejects_bad_student_no(client, student_no, reason):
    resp = client.post(
        "/api/register",
        json={"student_no": student_no, "name": "测试", "password": "password123"},
    )
    assert resp.status_code == 400, f"{reason}：期望 400，实际 {resp.status_code}"
    assert resp.get_json()["code"] == "bad_student_no"


@pytest.mark.parametrize(
    "payload,code,reason",
    [
        ({"name": ""}, "bad_name", "空姓名"),
        ({"name": "   "}, "bad_name", "全空格姓名"),
        ({"name": "x" * 21}, "bad_name", "姓名过长"),
        ({"password": "short"}, "weak_password", "密码太短"),
    ],
)
def test_register_rejects_bad_fields(client, payload, code, reason):
    body = {"student_no": "2022100", "name": "正常", "password": "password123"}
    body.update(payload)
    resp = client.post("/api/register", json=body)
    assert resp.status_code == 400, f"{reason}：期望 400，实际 {resp.status_code}"
    assert resp.get_json()["code"] == code


def test_register_duplicate_student_no_is_409(client):
    """学号重复要 409 而不是 500。"""
    register_user(client, "2022200")
    resp = client.post(
        "/api/register",
        json={"student_no": "2022200", "name": "另一个", "password": "password123"},
    )
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "student_no_taken"


# ---------------------------------------------------------------- 兜底分支


def test_bad_day_format_is_400_not_500(client):
    """日期根本无法解析时必须是 `bad_day`(400)，不能是 500。

    `datetime.strptime` 会抛 `ValueError`，没人接住就是 500 —— 而这只
    是把日期输错，属于用户输入问题，不是系统故障。

    注意这里**不能**用 `2025-1-1`：`strptime` 对非补零是宽容的，它会
    解析成功然后走到「不能预约过去的日期」分支，返回的是 `past_day`。
    要触发解析失败得用「格式对但值非法」的串。
    """
    register_user(client, "2022300")
    for bad_day in ("2025-13-01", "2025-02-30", "abcd-ef-gh", "2025/01/01"):
        resp = client.post("/api/bookings", json={"room_id": 1, "day": bad_day, "period": 10})
        assert resp.status_code == 400, f"{bad_day} 期望 400，实际 {resp.status_code}"
        assert resp.get_json()["code"] == "bad_day", bad_day


def test_malformed_day_in_db_does_not_break_cleanup(app, conn, room):
    """库里存在坏日期时，两个定时任务必须跳过它并继续处理其他行。

    坏数据可能来自人工改库或一次失败的迁移。清理任务如果整天崩在
    同一条脏记录上，所有正常的超时预约就永远释放不掉。

    注意 schema 对 `day` 有长度+分隔符的 CHECK 约束（见 `app/schema.sql`
    的 `slot`/`booking`），所以造不出 `not-a-date` 这种串 —— 只能造
    「形状合规但月份非法」的 `2020-13-45`，它的 `strptime` 会失败。
    """
    from datetime import datetime

    from app.services import booking as booking_svc

    uid = _any_user(app, conn)
    bad_day = "2020-13-45"
    with conn:
        conn.execute(
            "INSERT INTO slot (room_id, day, period, booked_count) VALUES (?, ?, 5, 1)",
            (room, bad_day),
        )
        checked_in_slot = conn.execute(
            "SELECT id FROM slot WHERE day = ? AND period = 5", (bad_day,)
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO slot (room_id, day, period, booked_count) VALUES (?, ?, 6, 1)",
            (room, bad_day),
        )
        unchecked_slot = conn.execute(
            "SELECT id FROM slot WHERE day = ? AND period = 6", (bad_day,)
        ).fetchone()["id"]
        # 一条「已签到」的坏日期预约（本该送给 complete_finished）
        conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, "
            "status, checked_in_at) VALUES ('BAD001', ?, ?, ?, ?, 5, 'confirmed', "
            "'2020-01-01 00:00:00')",
            (uid, checked_in_slot, room, bad_day),
        )
        # 一条「未签到」的坏日期预约（本该送给 release_expired）
        conn.execute(
            "INSERT INTO booking (code, user_id, slot_id, room_id, day, period, "
            "status) VALUES ('BAD002', ?, ?, ?, ?, 6, 'confirmed')",
            (uid, unchecked_slot, room, bad_day),
        )

    # 两个任务都不该抛异常
    assert booking_svc.complete_finished(conn, now=datetime(2026, 1, 2, 12, 0)) == 0
    assert booking_svc.release_expired(conn, now=datetime(2026, 1, 2, 12, 0)) == 0
    # 坏行原样保留，等人工处理 —— 不能顺手「修」成别的状态
    rows = conn.execute(
        "SELECT code, status FROM booking WHERE code LIKE 'BAD%' ORDER BY code"
    ).fetchall()
    assert [r["status"] for r in rows] == ["confirmed", "confirmed"]


def test_get_int_setting_falls_back_on_garbage(app, conn):
    """有人手工把 setting.value 改成字符串时，读配置必须退回默认值。

    真实场景：运维用 sqlite3 命令行改库、或者一次失败的迁移把 `"30"`
    写成了 `"30 分钟"`。这时整个 `/api/availability` 直接 500，全站不可用。
    """
    from app.services import booking as booking_svc

    with conn:
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES ('hold_minutes', 'abc')")
    assert booking_svc.hold_minutes(conn) == booking_svc.DEFAULT_HOLD_MINUTES

    with conn:
        conn.execute("INSERT OR REPLACE INTO setting (key, value) VALUES ('hold_minutes', '9999')")
    # 越界也算脏数据：不能用它去算释放时间
    assert booking_svc.hold_minutes(conn) == booking_svc.DEFAULT_HOLD_MINUTES

    # 删掉整行也要回到默认值
    with conn:
        conn.execute("DELETE FROM setting WHERE key = 'hold_minutes'")
    assert booking_svc.hold_minutes(conn) == booking_svc.DEFAULT_HOLD_MINUTES


def test_admin_bookings_rejects_unknown_status(app, conn):
    """非法状态值必须 400，而不是悄悄返回空列表。

    悄悄返回空列表会让管理员以为「真的没有这类预约」，把一个输入笔误
    当成数据结论。
    """
    c = _make_admin(app, conn)
    resp = c.get("/api/admin/bookings?status=not_a_status")
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "bad_request"


def test_room_name_too_long_is_400(app, conn):
    c = _make_admin(app, conn)
    resp = c.post("/api/admin/rooms", json={"name": "房" * 61, "capacity": 4})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "bad_request"


def test_open_slots_rejects_bad_periods_payload(app, conn, room):
    """`periods` 给个空数组或非数组时要明确报错，不能当成「开放全天」."""
    c = _make_admin(app, conn)
    day = _future()
    for payload in ([], "8,9", {"a": 1}, ["abc"]):
        resp = c.post(
            "/api/admin/slots/open",
            json={"room_id": room, "day": day, "periods": payload},
        )
        assert resp.status_code == 400, f"{payload!r} 期望 400，实际 {resp.status_code}"
        assert resp.get_json()["code"] == "bad_request"


def test_unknown_route_is_json_404(client):
    """不存在的接口也要返回 JSON，否则前端 `res.json()` 抛解析异常。"""
    resp = client.get("/api/no-such-endpoint")
    assert resp.status_code == 404
    assert resp.get_json()["code"] == "http_404"


def test_unexpected_exception_becomes_json_500(app, monkeypatch):
    """兜底处理器：任何未捕获异常都转成 JSON 500，不泄露堆栈。

    没有这层的话，前端拿到 HTML 错误页只能显示「网络异常」，
    真实原因（哪个接口、什么异常）在浏览器里完全看不见。
    """

    @app.get("/api/_boom")
    def _boom():
        raise RuntimeError("故意炸一个")

    # TESTING 模式下 Flask 默认把异常继续抛出，关掉才能测到 errorhandler
    app.config["PROPAGATE_EXCEPTIONS"] = False
    resp = app.test_client().get("/api/_boom")
    assert resp.status_code == 500
    body = resp.get_json()
    assert body["code"] == "server_error"
    # 不能把异常文本或堆栈回给客户端
    assert "故意炸一个" not in resp.get_data(as_text=True)
