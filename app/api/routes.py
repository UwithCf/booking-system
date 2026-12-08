"""REST 接口。

统一响应约定：
  成功  {"ok": true,  "data": ...}
  失败  {"ok": false, "code": "machine_readable", "error": "人话"}

`code` 是给前端做分支判断用的，`error` 直接展示给用户。两者都必要：
只给 `error` 前端没法分支，只给 `code` 用户看不懂。
"""

from __future__ import annotations

from datetime import date, timedelta

from flask import Blueprint, jsonify, request, session

from ..db import get_db
from ..services import auth as auth_svc
from ..services import booking as booking_svc
from .deps import admin_required, current_user, login_required, user_payload

bp = Blueprint("api", __name__)


def _json_body() -> dict:
    return request.get_json(silent=True) or {}


def _as_int(value, label: str, *, minimum: int, maximum: int) -> int:
    """把前端来的值转成受限整数。

    前端 `<input type="number">` 并不能保证值合法（用户可以改 DOM、也可以直接
    调接口），所以所有数值参数都必须在服务端校验一遍。
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise booking_svc.BookingError("bad_request", f"{label}必须是整数") from None
    if not minimum <= parsed <= maximum:
        raise booking_svc.BookingError(
            "bad_request", f"{label}必须在 {minimum} 到 {maximum} 之间"
        )
    return parsed


_MISSING = object()


def _ok(data=_MISSING, **extra):
    """成功响应。

    `data` 默认**不出现**在响应里（用于纯动作型接口，如 logout）。
    显式传 `data=None` 则会输出 `"data": null` —— 这个区分很重要：
    `/api/me` 未登录时必须返回 `{"ok": true, "data": null}`，前端才能
    区分「请求成功但没有用户」和「响应格式不对」。
    """
    payload = {"ok": True}
    if data is not _MISSING:
        payload["data"] = data
    payload.update(extra)
    return jsonify(payload)


# --------------------------------------------------------------------------
# 认证
# --------------------------------------------------------------------------

@bp.post("/register")
def register():
    body = _json_body()
    user = auth_svc.register(
        get_db(),
        body.get("student_no", ""),
        body.get("name", ""),
        body.get("password", ""),
    )
    session.clear()
    session["uid"] = user.id
    return _ok(user_payload(user)), 201


@bp.post("/login")
def login():
    body = _json_body()
    user = auth_svc.authenticate(
        get_db(), body.get("student_no", ""), body.get("password", "")
    )
    # 登录成功后换发会话，防止会话固定攻击
    session.clear()
    session["uid"] = user.id
    return _ok(user_payload(user))


@bp.post("/logout")
def logout():
    session.clear()
    return _ok()


@bp.get("/me")
def me():
    user = current_user()
    return _ok(user_payload(user) if user else None)


@bp.post("/password")
@login_required
def change_password():
    body = _json_body()
    auth_svc.change_password(
        get_db(),
        current_user().id,
        body.get("old_password", ""),
        body.get("new_password", ""),
    )
    return _ok()


# --------------------------------------------------------------------------
# 房间与可用性
# --------------------------------------------------------------------------

@bp.get("/rooms")
def rooms():
    rows = get_db().execute(
        "SELECT id, name, building, capacity, kind, open_period, close_period, note "
        "FROM room WHERE active = 1 ORDER BY kind, name"
    ).fetchall()
    return _ok([dict(r) for r in rows])


@bp.get("/availability")
def availability():
    day = request.args.get("day") or date.today().isoformat()
    return _ok(
        {
            "day": day,
            "rooms": booking_svc.availability(get_db(), day),
        }
    )


@bp.get("/days")
def days():
    """可预约日期列表，供前端渲染日期切换。"""
    today = date.today()
    out = []
    for offset in range(booking_svc.MAX_ADVANCE_DAYS + 1):
        d = today + timedelta(days=offset)
        out.append({"day": d.isoformat(), "label": f"{d.month}月{d.day}日"})
    return _ok(out)


# --------------------------------------------------------------------------
# 预约
# --------------------------------------------------------------------------

@bp.post("/bookings")
@login_required
def create_booking():
    body = _json_body()
    try:
        period = int(body.get("period"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "code": "bad_period", "error": "时段参数非法"}), 400
    try:
        room_id = int(body.get("room_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "code": "bad_room", "error": "房间参数非法"}), 400

    result = booking_svc.book(
        get_db(),
        current_user().id,
        room_id,
        body.get("day", ""),
        period,
    )
    return _ok(
        {
            "id": result.booking_id,
            "code": result.code,
            "room_name": result.room_name,
            "day": result.day,
            "period": result.period,
            "period_label": result.period_label,
        }
    ), 201


@bp.get("/bookings")
@login_required
def list_bookings():
    include_closed = request.args.get("all") in {"1", "true", "yes"}
    return _ok(booking_svc.list_user_bookings(get_db(), current_user().id, include_closed=include_closed))


@bp.delete("/bookings/<int:booking_id>")
@login_required
def cancel_booking(booking_id: int):
    code = booking_svc.cancel(get_db(), current_user().id, booking_id)
    return _ok({"code": code})


@bp.post("/bookings/<int:booking_id>/checkin")
@login_required
def check_in(booking_id: int):
    code = booking_svc.check_in(get_db(), current_user().id, booking_id)
    return _ok({"code": code})


# --------------------------------------------------------------------------
# 管理
# --------------------------------------------------------------------------

@bp.post("/admin/rooms")
@admin_required
def create_room():
    body = _json_body()
    name = str(body.get("name", "")).strip()
    if not name:
        raise booking_svc.BookingError("bad_request", "房间名称不能为空")
    if len(name) > 60:
        raise booking_svc.BookingError("bad_request", "房间名称过长（最多 60 字）")

    capacity = _as_int(body.get("capacity", 1), "容纳人数", minimum=1, maximum=200)
    open_period = _as_int(body.get("open_period", 8), "开放起始时段", minimum=0, maximum=23)
    close_period = _as_int(body.get("close_period", 22), "开放结束时段", minimum=1, maximum=24)
    if close_period <= open_period:
        raise booking_svc.BookingError("bad_request", "结束时段必须晚于起始时段")

    kind = str(body.get("kind", "study"))
    if kind not in {"study", "lab"}:
        raise booking_svc.BookingError("bad_request", "房间类型只能是 study 或 lab")

    db = get_db()
    with db:  # 单条语句无需显式事务
        cur = db.execute(
            "INSERT INTO room (name, building, capacity, kind, open_period, close_period, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                name,
                str(body.get("building", "")).strip(),
                capacity,
                kind,
                open_period,
                close_period,
                str(body.get("note", "")),
            ),
        )
    return _ok({"id": cur.lastrowid}), 201


@bp.post("/admin/slots/close")
@admin_required
def close_slots():
    """关闭某房间某天（维修 / 节假日）。"""
    body = _json_body()
    room_id = _as_int(body.get("room_id"), "房间编号", minimum=1, maximum=10**9)
    day = str(body.get("day", ""))
    booking_svc.validate_day(day)  # 非法日期在写库前就拦掉

    db = get_db()
    with db:
        db.execute(
            "UPDATE slot SET closed = 1 WHERE room_id = ? AND day = ?",
            (room_id, day),
        )
    return _ok()


@bp.post("/admin/release-expired")
@admin_required
def release_expired():
    count = booking_svc.release_expired(get_db())
    return _ok({"released": count})


@bp.get("/admin/stats")
@admin_required
def stats():
    db = get_db()
    row = db.execute(
        """
        SELECT
          (SELECT COUNT(*) FROM booking WHERE status = 'confirmed') AS active_bookings,
          (SELECT COUNT(*) FROM booking) AS total_bookings,
          (SELECT COUNT(*) FROM "user") AS users,
          (SELECT COUNT(*) FROM room WHERE active = 1) AS rooms
        """
    ).fetchone()
    return _ok(dict(row))
