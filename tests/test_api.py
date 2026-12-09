"""认证与业务规则测试。"""

from __future__ import annotations

from datetime import date, timedelta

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


def test_cors_only_echoes_exact_origin():
    """CORS 只回显配置里精确列出的来源。

    用 `startswith` 之类的模糊判断时，`https://evil.example.com.attacker.net`
    会匹配上 `https://evil.example.com` 的前缀而被放行，等于白名单失效。
    """
    from app import create_app

    app = create_app({"CORS_ORIGIN": "https://allowed.example.com", "AUTO_INIT_DB": False})
    c = app.test_client()

    ok = c.get("/api/rooms", headers={"Origin": "https://allowed.example.com"})
    assert ok.headers.get("Access-Control-Allow-Origin") == "https://allowed.example.com"

    bad = c.get("/api/rooms", headers={"Origin": "https://allowed.example.com.attacker.net"})
    assert "Access-Control-Allow-Origin" not in bad.headers

    # 没配 CORS 时任何来源都不该拿到这个头
    from app import create_app as mk

    plain = mk({"AUTO_INIT_DB": False}).test_client()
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
    created = c.post(
        "/api/bookings", json={"room_id": room, "day": day, "period": 17}
    ).get_json()["data"]

    with conn:
        conn.execute(
            "UPDATE booking SET checked_in_at = datetime('now') WHERE id = ?",
            (created["id"],),
        )

    after_start = datetime.strptime(day, "%Y-%m-%d").replace(hour=17, minute=31)
    assert release_expired(conn, grace_minutes=30, now=after_start) == 0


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
    assert c.post("/api/bookings", json={"room_id": room, "day": day, "period": 9}).status_code == 201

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
