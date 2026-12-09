"""REST 接口。

统一响应约定：
  成功  {"ok": true,  "data": ...}
  失败  {"ok": false, "code": "machine_readable", "error": "人话"}

`code` 是给前端做分支判断用的，`error` 直接展示给用户。两者都必要：
只给 `error` 前端没法分支，只给 `code` 用户看不懂。
"""

from __future__ import annotations

import sqlite3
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
    # 这个接口是公开的（未登录也能看有哪些位置），所以不套 login_required，
    # 但登录了就要带上 user_id 让服务端标出「已约」格子。
    user = current_user()
    return _ok(
        {
            "day": day,
            "rooms": booking_svc.availability(
                get_db(), day, user_id=user.id if user else None
            ),
        }
    )


@bp.get("/days")
def days():
    """可预约日期列表，供前端渲染日期切换。

    天数由 `setting.max_advance_days` 决定，管理端改完刷新页面就生效。
    """
    today = date.today()
    limit = booking_svc.max_advance_days(get_db())
    out = []
    for offset in range(limit + 1):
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
    # 统一走 `_as_int`，和其余接口的错误码风格保持一致（bad_request + 人话）。
    # 以前这里是手写的 try/except，返回 bad_period / bad_room，前端得为
    # 同一个「参数不是整数」的错误维护三套分支。
    period = _as_int(body.get("period"), "时段", minimum=0, maximum=23)
    room_id = _as_int(body.get("room_id"), "房间编号", minimum=1, maximum=10**9)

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
    # 分页：page 从 1 开始，per_page 上限 100 防止有人要一万条
    page = _as_int(request.args.get("page", 1), "页码", minimum=1, maximum=10**6)
    per_page = _as_int(request.args.get("per_page", 20), "每页数量", minimum=1, maximum=100)
    items, total = booking_svc.list_user_bookings(
        get_db(),
        current_user().id,
        include_closed=include_closed,
        limit=per_page,
        offset=(page - 1) * per_page,
    )
    return _ok(
        {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": max(1, (total + per_page - 1) // per_page),
        }
    )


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

@bp.get("/admin/rooms")
@admin_required
def admin_list_rooms():
    """管理端房间列表，**包含已停用的**。

    对外的 `/api/rooms` 只返回 `active = 1`，管理员看不到自己停用过的房间，
    就没法把它恢复回来 —— 所以这个接口单独查全部。
    """
    rows = get_db().execute(
        "SELECT id, name, building, capacity, kind, open_period, close_period, "
        "note, active FROM room ORDER BY active DESC, kind, name"
    ).fetchall()
    return _ok([dict(r) for r in rows])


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
        try:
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
        except sqlite3.IntegrityError:
            # room.name 上有 UNIQUE 约束。不接住这个异常的话，管理员建一个
            # 重名房间会直接 500 —— 而重名是个再正常不过的输入失误，
            # 应该是 409 + 人话提示，不是「服务器内部错误」。
            raise booking_svc.BookingError(
                "room_name_taken", f"房间名称「{name}」已存在，请换一个"
            ) from None
    return _ok({"id": cur.lastrowid}), 201


@bp.post("/admin/slots/close")
@admin_required
def close_slots():
    """关闭某房间某天（维修 / 节假日），可只关指定时段。

    以前这里是直接 `UPDATE slot SET closed = 1`，对一个还从没人预约过的
    日期会更新 0 行却返回成功 —— 管理员以为关掉了，用户照样能约上。
    真正的逻辑在 `booking_svc.set_slots_closed()`：它先补齐时段行再改标志。
    """
    body = _json_body()
    room_id = _as_int(body.get("room_id"), "房间编号", minimum=1, maximum=10**9)
    day = str(body.get("day", ""))
    booking_svc.validate_day(day, max_advance=booking_svc.max_advance_days(get_db()))

    periods = body.get("periods")
    if periods is not None:
        if not isinstance(periods, list) or not periods:
            raise booking_svc.BookingError(
                "bad_request", "periods 必须是非空数组，不传则关闭全天"
            )
        periods = [
            _as_int(p, "时段", minimum=0, maximum=23) for p in periods
        ]

    result = booking_svc.set_slots_closed(
        get_db(), room_id, day, periods, closed=True
    )
    return _ok(result)


@bp.post("/admin/slots/open")
@admin_required
def open_slots():
    """重新开放某房间某天（撤销 `/admin/slots/close`）。"""
    body = _json_body()
    room_id = _as_int(body.get("room_id"), "房间编号", minimum=1, maximum=10**9)
    day = str(body.get("day", ""))
    booking_svc.validate_day(day, max_advance=booking_svc.max_advance_days(get_db()))

    periods = body.get("periods")
    if periods is not None:
        if not isinstance(periods, list) or not periods:
            raise booking_svc.BookingError(
                "bad_request", "periods 必须是非空数组，不传则开放全天"
            )
        periods = [
            _as_int(p, "时段", minimum=0, maximum=23) for p in periods
        ]

    result = booking_svc.set_slots_closed(
        get_db(), room_id, day, periods, closed=False
    )
    return _ok(result)


@bp.get("/admin/settings")
@admin_required
def get_settings():
    """预约策略：可提前天数、未签到宽限期。"""
    return _ok(booking_svc.current_settings(get_db()))


@bp.post("/admin/settings")
@admin_required
def update_settings():
    """改预约策略。

    这两个值以前是模块级常量，改一次要动代码 + 重启进程。放进 `setting`
    表之后，管理员在页面上就能调，而且不需要重启。
    """
    body = _json_body()
    db = get_db()
    if "max_advance_days" in body:
        booking_svc.set_int_setting(
            db,
            booking_svc.SETTING_MAX_ADVANCE_DAYS,
            body["max_advance_days"],
            minimum=booking_svc.MIN_ADVANCE_DAYS,
            maximum=booking_svc.MAX_ADVANCE_DAYS,
        )
    if "hold_minutes" in body:
        booking_svc.set_int_setting(
            db,
            booking_svc.SETTING_HOLD_MINUTES,
            body["hold_minutes"],
            minimum=booking_svc.MIN_HOLD_MINUTES,
            maximum=booking_svc.MAX_HOLD_MINUTES,
        )
    return _ok(booking_svc.current_settings(db))


@bp.post("/admin/rooms/<int:room_id>/active")
@admin_required
def set_room_active(room_id: int):
    """停用 / 恢复房间。

    **停用不删除已有预约** —— 那些是已经做出的承诺，偷偷取消会让用户
    到了门口发现位置没了。停用只阻止**新**预约：`ensure_slots()` 里有
    `WHERE active = 1`，房间一停用，`book()` 立刻以 `room_not_found` 拒绝。

    真要让已有预约失效，是另一件事，用 `/admin/slots/close` 按天关闭，
    或者调用方先自行通知用户。这里返回 `affected` 让管理员知道还有多少
    人的预约受影响，好去通知。
    """
    body = _json_body()
    active = body.get("active")
    if not isinstance(active, bool):
        raise booking_svc.BookingError("bad_request", "active 必须是 true 或 false")

    db = get_db()
    with db:
        cur = db.execute(
            "UPDATE room SET active = ? WHERE id = ?", (1 if active else 0, room_id)
        )
        if cur.rowcount == 0:
            raise booking_svc.BookingError("room_not_found", "房间不存在")

        affected = 0
        if not active:
            # 统计还会受到影响的有效预约（今天及以后）。
            # 这里传 Python 算出来的本地日期，不用 SQL 的 date('now') ——
            # 那是 UTC，在中国时区凌晨 0 点到 8 点之间会算成「昨天」，
            # 于是把昨天的预约也算进受影响数量里，报给管理员一个虚高的数字。
            affected = db.execute(
                """
                SELECT COUNT(*) FROM booking b
                 WHERE b.room_id = ? AND b.status = 'confirmed'
                   AND b.day >= ?
                """,
                (room_id, date.today().isoformat()),
            ).fetchone()[0]
    return _ok({"active": active, "affected": affected})


@bp.post("/admin/release-expired")
@admin_required
def release_expired():
    """手动跑一次定时任务（释放超时未签到 + 结束已签到的）。"""
    db = get_db()
    released = booking_svc.release_expired(db)
    completed = booking_svc.complete_finished(db)
    return _ok({"released": released, "completed": completed})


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
          (SELECT COUNT(*) FROM room WHERE active = 1) AS rooms,
          (SELECT COUNT(*) FROM booking WHERE status = 'completed') AS completed_bookings,
          (SELECT COUNT(*) FROM booking WHERE status = 'released') AS released_bookings
        """
    ).fetchone()
    data = dict(row)
    # 统计口径要能自己解释：`active_bookings` 只算 confirmed，把已完成和
    # 已释放的也列出来，管理员才不会觉得「总数怎么和有效数对不上」。
    data["settings"] = booking_svc.current_settings(db)
    return _ok(data)
