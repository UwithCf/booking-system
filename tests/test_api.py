"""认证与业务规则测试。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from .conftest import register_user


def _future(offset: int = 1) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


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

    login = client.post(
        "/api/login", json={"student_no": "2021099", "password": "password123"}
    )
    assert login.status_code == 200
    assert login.get_json()["data"]["name"] == "王五"


def test_login_wrong_password(client):
    register_user(client, "2021100")
    client.post("/api/logout")
    resp = client.post(
        "/api/login", json={"student_no": "2021100", "password": "wrong-password"}
    )
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "bad_credentials"


def test_login_unknown_user_same_error(client):
    """不存在的用户和错误密码必须返回同样的错误，否则可枚举学号。"""
    resp = client.post(
        "/api/login", json={"student_no": "9999999", "password": "password123"}
    )
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "bad_credentials"


def test_duplicate_student_no_rejected(client):
    register_user(client, "2021101")
    resp = client.post(
        "/api/register",
        json={"student_no": "2021101", "name": "李四", "password": "password123"},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "student_no_taken"


@pytest.mark.parametrize(
    "student_no,password",
    [
        ("abc", "password123"),          # 太短
        ("2021", "1234567"),             # 密码 7 位
        ("20 2102", "password123"),      # 含空格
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
    assert client.post(
        "/api/login", json={"student_no": "2021104", "password": "password123"}
    ).status_code == 401
    assert client.post(
        "/api/login", json={"student_no": "2021104", "password": "newpassword456"}
    ).status_code == 200


# ---------------------------------------------------------------- 权限

def test_booking_requires_login(client, room):
    resp = client.post(
        "/api/bookings", json={"room_id": room, "day": _future(), "period": 10}
    )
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
    created = c.post(
        "/api/bookings", json={"room_id": room, "day": _future(), "period": 10}
    )
    assert created.status_code == 201
    data = created.get_json()["data"]
    assert len(data["code"]) == 6
    assert data["period_label"] == "10:00-11:00"

    listed = c.get("/api/bookings").get_json()["data"]
    assert len(listed) == 1

    cancelled = c.delete(f"/api/bookings/{data['id']}")
    assert cancelled.status_code == 200
    assert c.get("/api/bookings").get_json()["data"] == []


def test_cannot_book_past_day(user, room):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    resp = user["client"].post(
        "/api/bookings", json={"room_id": room, "day": yesterday, "period": 10}
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "past_day"


def test_cannot_book_too_far(user, room):
    far = (date.today() + timedelta(days=30)).isoformat()
    resp = user["client"].post(
        "/api/bookings", json={"room_id": room, "day": far, "period": 10}
    )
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
    from app.services.booking import release_expired

    c = app.test_client()
    register_user(c, "2021112")
    day = _future()
    created = c.post(
        "/api/bookings", json={"room_id": room, "day": day, "period": 16}
    ).get_json()["data"]

    # 把预约时间改到 1 小时前，模拟超时
    with conn:
        conn.execute(
            "UPDATE booking SET created_at = datetime('now', '-1 hour') WHERE id = ?",
            (created["id"],),
        )

    released = release_expired(conn, grace_minutes=30)
    assert released == 1

    slot = conn.execute(
        "SELECT booked_count FROM slot WHERE room_id = ? AND day = ? AND period = 16",
        (room, day),
    ).fetchone()
    assert slot["booked_count"] == 0


def test_checked_in_booking_not_released(app, conn, room):
    """已签到的预约不应被超时释放，否则人坐在那里位置却被收走。"""
    from app.services.booking import release_expired

    c = app.test_client()
    register_user(c, "2021113")
    day = _future()
    created = c.post(
        "/api/bookings", json={"room_id": room, "day": day, "period": 17}
    ).get_json()["data"]

    with conn:
        conn.execute(
            "UPDATE booking SET created_at = datetime('now','-1 hour'), "
            "checked_in_at = datetime('now') WHERE id = ?",
            (created["id"],),
        )

    assert release_expired(conn, grace_minutes=30) == 0


# ---------------------------------------------------------------- 管理端

def _make_admin(app, conn, student_no: str = "9000001"):
    """把已注册用户提权为管理员（测试里绕过 UI 直接改库）。"""
    c = app.test_client()
    register_user(c, student_no, "管理员")
    with conn:
        conn.execute('UPDATE "user" SET role = \'admin\' WHERE student_no = ?', (student_no,))
    return c


def test_duplicate_room_name_allowed_but_validated(app, conn):
    """重名房间允许（不同楼栋可能同名），但空名必须拒绝。"""
    c = _make_admin(app, conn)

    ok = c.post("/api/admin/rooms", json={"name": "A101", "capacity": 4})
    assert ok.status_code == 201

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

    assert set(data) == {"active_bookings", "total_bookings", "users", "rooms"}
    assert data["users"] == 1
    assert data["active_bookings"] == 0
