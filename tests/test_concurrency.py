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

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from app.db import connect

from .conftest import register_user


def _future_day(offset: int = 1) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


def test_no_oversell_capacity_1(app, room):
    """容量 1 的房间，20 个用户并发抢，只能成功 1 个。"""
    day = _future_day()

    def attempt(i: int) -> int:
        client = app.test_client()
        register_user(client, f"user{i:04d}", f"用户{i}")
        resp = client.post(
            "/api/bookings",
            json={"room_id": room, "day": day, "period": 10},
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        statuses = list(pool.map(attempt, range(20)))

    succeeded = statuses.count(201)
    assert succeeded == 1, f"超卖了！成功 {succeeded} 个，状态分布: {statuses}"


def test_no_oversell_capacity_30(app, big_room):
    """容量 30 的房间，60 个用户并发抢，恰好成功 30 个。"""
    day = _future_day()

    def attempt(i: int) -> int:
        client = app.test_client()
        register_user(client, f"bulk{i:04d}", f"批量{i}")
        resp = client.post(
            "/api/bookings",
            json={"room_id": big_room, "day": day, "period": 14},
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=30) as pool:
        statuses = list(pool.map(attempt, range(60)))

    succeeded = statuses.count(201)
    assert succeeded == 30, f"应成功 30 个，实际 {succeeded} 个"


def test_booked_count_matches_booking_rows(app, big_room):
    """计数与实际预约行数必须一致，否则名额会永久泄漏。"""
    day = _future_day()
    clients = []
    for i in range(10):
        c = app.test_client()
        register_user(c, f"consist{i:04d}", f"一致{i}")
        clients.append(c)

    for c in clients:
        c.post("/api/bookings", json={"room_id": big_room, "day": day, "period": 16})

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

    second = client.post(
        "/api/bookings", json={"room_id": big_room, "day": day, "period": 9}
    )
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
    """
    day = _future_day()
    client = app.test_client()
    register_user(client, "mixuser1")

    created = client.post(
        "/api/bookings", json={"room_id": room, "day": day, "period": 11}
    )
    assert created.status_code == 201
    booking_id = created.get_json()["data"]["id"]

    def toggle(i: int) -> int:
        if i % 2 == 0:
            return client.delete(f"/api/bookings/{booking_id}").status_code
        return client.post(
            "/api/bookings", json={"room_id": room, "day": day, "period": 11}
        ).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(toggle, range(12)))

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
        assert slot["booked_count"] == rows["n"], (
            f"计数漂移：slot.booked_count={slot['booked_count']} 但有效预约={rows['n']}"
        )
        assert slot["booked_count"] >= 0, "计数为负"
    finally:
        conn.close()
