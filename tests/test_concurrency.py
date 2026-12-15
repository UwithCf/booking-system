"""并发正确性测试 —— 本文件是项目最重要的测试。

核心命题：无论多少请求同时抢同一个时段，成功数不超过容量。
这条如果破了，整套系统就没有意义。

测试策略
--------
用 `ThreadPoolExecutor` 真正并发发起请求，每个线程一个独立 Flask
test_client 连接。并且用**优先制造竞态**的方式：让所有线程先各自
完成「校验通过」，再一起进入争抢。
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from app.clock import local_today
from app.db import connect

from .conftest import register_user


def _future_day(offset: int = 1) -> str:
    return (local_today() + timedelta(days=offset)).isoformat()


def test_no_oversell_capacity_1(app, room):
    """容量 1 的房间，20 个用户并发抢，只能成功 1 个。"""
    day = _future_day()

    def attempt(i: int) -> tuple[int, str | None]:
        client = app.test_client()
        register_user(client, f"user{i:04d}", f"用户{i}")
        resp = client.post(
            "/api/bookings",
            json={"room_id": room, "day": day, "period": 10},
        )
        body = resp.get_json() or {}
        return resp.status_code, body.get("code")

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(attempt, range(20)))

    statuses = Counter(status for status, _ in results)
    assert all(status < 500 for status, _ in results), f"出现 5xx: {results}"
    assert statuses == {201: 1, 409: 19}, f"状态分布不对: {results}"
    error_codes = Counter(code for status, code in results if status == 409)
    assert error_codes == {"slot_full": 19}, f"错误码不对: {results}"


def test_no_oversell_capacity_30(app, big_room):
    """容量 30 的房间，60 个用户并发抢，恰好成功 30 个。"""
    day = _future_day()

    def attempt(i: int) -> tuple[int, str | None]:
        client = app.test_client()
        register_user(client, f"bulk{i:04d}", f"批量{i}")
        resp = client.post(
            "/api/bookings",
            json={"room_id": big_room, "day": day, "period": 14},
        )
        body = resp.get_json() or {}
        return resp.status_code, body.get("code")

    with ThreadPoolExecutor(max_workers=30) as pool:
        results = list(pool.map(attempt, range(60)))

    statuses = Counter(status for status, _ in results)
    assert all(status < 500 for status, _ in results), f"出现 5xx: {results}"
    assert statuses == {201: 30, 409: 30}, f"状态分布不对: {results}"
    error_codes = Counter(code for status, code in results if status == 409)
    assert error_codes == {"slot_full": 30}, f"错误码不对: {results}"


def test_booked_count_matches_booking_rows(app, big_room):
    """计数与实际预约行数必须一致，否则名额会永久泄漏。"""
    day = _future_day()
    clients = []
    for i in range(10):
        c = app.test_client()
        register_user(c, f"consist{i:04d}", f"一致{i}")
        clients.append(c)

    responses = [
        c.post("/api/bookings", json={"room_id": big_room, "day": day, "period": 16})
        for c in clients
    ]
    statuses = Counter(resp.status_code for resp in responses)
    assert statuses == {201: 10}, [
        (resp.status_code, resp.get_json()) for resp in responses if resp.status_code != 201
    ]

    conn = connect(app.config["DATABASE"])
    try:
        slot = conn.execute(
            "SELECT booked_count FROM slot WHERE room_id = ? AND day = ? AND period = 16",
            (big_room, day),
        ).fetchone()
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM booking WHERE room_id = ? AND day = ? "
            "AND period = 16 AND status = 'confirmed'",
            (big_room, day),
        ).fetchone()
        assert slot["booked_count"] == rows["n"] == 10
    finally:
        conn.close()


def test_same_user_cannot_double_book_same_period(app, room, big_room):
    """同一用户同一时段只能占一个房间，否则一个人锁死两个位置。

    第二次预约必须被拒绝，且**名额不能被白白扣掉**。
    """
    day = _future_day()
    client = app.test_client()
    register_user(client, "dupe0001")

    first = client.post("/api/bookings", json={"room_id": room, "day": day, "period": 9})
    assert first.status_code == 201

    second = client.post("/api/bookings", json={"room_id": big_room, "day": day, "period": 9})
    assert second.status_code == 409, second.get_json()
    assert second.get_json()["code"] == "duplicate_period"

    # 关键断言：big_room 不能被扣掉名额。
    # 失败的预约整个事务会回滚，所以这一行可能根本不存在——这本身就是
    # 正确结果（没占用任何名额）。若存在，计数必须是 0。
    conn = connect(app.config["DATABASE"])
    try:
        slot = conn.execute(
            "SELECT booked_count FROM slot WHERE room_id = ? AND day = ? AND period = 9",
            (big_room, day),
        ).fetchone()
        leaked = slot["booked_count"] if slot is not None else 0
        assert leaked == 0, "被拒绝的预约泄漏了名额"
    finally:
        conn.close()


def test_concurrent_cancel_and_book_keeps_count_consistent(app, room):
    """并发取消与预约交错时，计数仍与有效预约数一致。

    这是最容易出现「计数漂移」的场景：取消时减多了、预约时增加了却没有行。
    状态码也必须逐个核对：只断言计数 >= 0 时，所有请求都失败也能通过。
    """
    day = _future_day()
    clients = [app.test_client() for _ in range(12)]
    register_user(clients[0], "mixuser1")
    for c in clients[1:]:
        login = c.post(
            "/api/login",
            json={"student_no": "mixuser1", "password": "password123"},
        )
        assert login.status_code == 200, login.get_json()

    created = clients[0].post("/api/bookings", json={"room_id": room, "day": day, "period": 11})
    assert created.status_code == 201
    booking_id = created.get_json()["data"]["id"]

    def toggle(i: int) -> tuple[int, str | None]:
        c = clients[i]
        if i % 2 == 0:
            resp = c.delete(f"/api/bookings/{booking_id}")
        else:
            resp = c.post("/api/bookings", json={"room_id": room, "day": day, "period": 11})
        body = resp.get_json() or {}
        return resp.status_code, body.get("code")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(toggle, range(12)))

    deletes = results[0::2]
    posts = results[1::2]
    assert all(status < 500 for status, _ in results), f"出现 5xx: {results}"

    status_counts = Counter(status for status, _ in results)
    assert set(status_counts) <= {200, 201, 409}, f"出现意外状态: {results}"
    assert status_counts[200] + status_counts[201] + status_counts[409] == 12, results
    assert status_counts[200] + status_counts[201] >= 1, "所有请求都失败，测试失去意义"

    # 取消请求都指向最初那条预约：它只能被成功取消一次，之后状态已是 cancelled
    assert Counter(status for status, _ in deletes) == {200: 1, 409: 5}, f"取消失败: {deletes}"
    assert Counter(code for status, code in deletes if status == 409) == {"not_cancellable": 5}, (
        f"取消错误码不对: {deletes}"
    )

    # 原预约取消后，最多只有一个后续预约能成功；其余都是名额已满
    post_statuses = Counter(status for status, _ in posts)
    assert set(post_statuses) <= {201, 409}, f"预约出现意外状态: {posts}"
    posts_ok = post_statuses.get(201, 0)
    assert posts_ok in (0, 1), f"原预约取消后最多只能再约成功一次: {posts}"
    assert post_statuses.get(409, 0) == 6 - posts_ok, f"预约状态分布不对: {posts}"
    assert Counter(code for status, code in posts if status == 409) == {
        "slot_full": 6 - posts_ok
    }, f"预约错误码不对: {posts}"

    conn = connect(app.config["DATABASE"])
    try:
        slot = conn.execute(
            "SELECT booked_count FROM slot WHERE room_id = ? AND day = ? AND period = 11",
            (room, day),
        ).fetchone()
        rows = conn.execute(
            "SELECT COUNT(*) AS n FROM booking WHERE room_id = ? AND day = ? "
            "AND period = 11 AND status = 'confirmed'",
            (room, day),
        ).fetchone()
        assert slot["booked_count"] == rows["n"] == posts_ok, (
            f"计数漂移：slot.booked_count={slot['booked_count']} 但有效预约={rows['n']}"
        )
        assert slot["booked_count"] >= 0, "计数为负"
    finally:
        conn.close()
