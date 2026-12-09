"""预约核心逻辑：抢号、取消、超时释放。

并发模型
--------
这里**没有使用任何应用层锁**，因为 Flask 在 PythonAnywhere 上是多进程
（甚至多机），进程内的 `threading.Lock` 根本管不到另一个进程。
唯一可靠的同步点是数据库。

抢号用一条「条件更新」完成判断和写入：

    UPDATE slot SET booked_count = booked_count + 1
     WHERE id = ? AND closed = 0
       AND booked_count < (SELECT capacity FROM room WHERE id = slot.room_id)

SQLite 保证单条 UPDATE 的原子性，`rowcount == 0` 就是抢失败。
这样即使 100 个请求同时抢 1 个座位，也只有一个能拿到。

反面写法（不要改回这样）：

    if slot["booked_count"] < room["capacity"]:      # 读到未满
        conn.execute("UPDATE slot SET booked_count = ...")  # 两个请求都走到这里

两个请求都在判断后、写入前通过，结果超卖。这是典型的 check-then-act
竞态，在单线程测试里看不出来，一压测就现形。
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..db import transaction

# 预约有效期：创建后多久未签到自动释放。放在这里而不是配置里，
# 是因为测试要能直接改它；通过 `release_expired(grace_minutes=...)` 传参。
DEFAULT_HOLD_MINUTES = 30

# 能提前多少天预约。限制是为了避免有人把未来一整年的时段全占掉。
MAX_ADVANCE_DAYS = 7

_PERIOD_LABEL_FMT = "{:02d}:00-{:02d}:00"


class BookingError(Exception):
    """业务规则拒绝，`code` 供 API 层转成机器可读的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BookingResult:
    code: str
    booking_id: int
    room_name: str
    day: str
    period: int

    @property
    def period_label(self) -> str:
        return _PERIOD_LABEL_FMT.format(self.period, self.period + 1)


def _today() -> date:
    return date.today()


def _now_text() -> str:
    """当前时刻的本地时间字符串，格式与 SQLite 的 `datetime('now')` 一致。

    为什么不能直接用 SQL 里的 `datetime('now')`：那是 **UTC**，而
    `day` / `period` 表达的是**本地时间**。两者混用会在中国时区差 8 小时。
    目前 `created_at` 这类字段只用于展示所以没暴露问题，但只要哪天拿它
    和 `day`/`period` 算差值，就会得到离谱的结果。统一由 Python 写本地
    时间，语义只有一种。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_slots(conn: sqlite3.Connection, room_id: int, day: str) -> int:
    """为某房间某天补齐时段行，返回补齐的数量。

    时段行必须是「先存在后争抢」，否则 UPDATE 无从下手。用
    `INSERT OR IGNORE` 保证并发补齐时不会互相冲突，也不会重复插入。
    已存在的行（可能已经有人预约）保持原样。
    """
    room = conn.execute(
        "SELECT open_period, close_period FROM room WHERE id = ? AND active = 1",
        (room_id,),
    ).fetchone()
    if room is None:
        raise BookingError("room_not_found", "房间不存在或已停用")

    periods = range(room["open_period"], room["close_period"])
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO slot (room_id, day, period) VALUES (?, ?, ?)",
        [(room_id, day, p) for p in periods],
    )
    return conn.total_changes - before


def _parse_day(day: str) -> date:
    try:
        return datetime.strptime(day, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise BookingError("bad_day", "日期格式必须是 YYYY-MM-DD") from None


def validate_day(day: str) -> date:
    """校验日期是否落在允许预约的窗口内。"""
    parsed = _parse_day(day)
    today = _today()
    if parsed < today:
        raise BookingError("past_day", "不能预约过去的日期")
    if (parsed - today).days > MAX_ADVANCE_DAYS:
        raise BookingError(
            "too_far", f"最多只能提前 {MAX_ADVANCE_DAYS} 天预约"
        )
    return parsed


def book(
    conn: sqlite3.Connection,
    user_id: int,
    room_id: int,
    day: str,
    period: int,
    *,
    now: datetime | None = None,
) -> BookingResult:
    """抢一个时段。

    失败时抛 `BookingError`，由 API 层转成 4xx。成功返回 `BookingResult`。
    """
    now = now or datetime.now()
    validate_day(day)

    # 过去或正在进行中的时段不允许预约。用 now 而不是 date.today()，
    # 这样测试可以注入固定时间。
    if datetime.strptime(day, "%Y-%m-%d").date() == now.date() and period <= now.hour:
        raise BookingError("past_period", "该时段已经开始，无法预约")

    with transaction(conn):
        ensure_slots(conn, room_id, day)

        slot = conn.execute(
            "SELECT id, booked_count, closed FROM slot WHERE room_id = ? AND day = ? AND period = ?",
            (room_id, day, period),
        ).fetchone()
        if slot is None:
            # 时段不在营业范围内（ensure_slots 只补齐营业时段）
            raise BookingError("no_such_slot", "该时段不在开放时间内")
        if slot["closed"]:
            raise BookingError("slot_closed", "该时段已关闭")

        # --- 唯一的并发正确性保证点 ---
        cur = conn.execute(
            """
            UPDATE slot
               SET booked_count = booked_count + 1
             WHERE id = ?
               AND closed = 0
               AND booked_count < (SELECT capacity FROM room WHERE id = slot.room_id)
            """,
            (slot["id"],),
        )
        if cur.rowcount == 0:
            # 没有行被更新，说明条件不成立：已满
            raise BookingError("slot_full", "该时段已约满")

        code = _unique_code(conn)
        try:
            cur = conn.execute(
                """
                INSERT INTO booking (code, user_id, slot_id, room_id, day, period)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (code, user_id, slot["id"], room_id, day, period),
            )
        except sqlite3.IntegrityError:
            # 唯一索引 uq_booking_user_slot_active 拦住了「同一时段两个房间」。
            # 必须回滚刚才的计数自增，否则名额被白白扣掉。
            conn.execute(
                "UPDATE slot SET booked_count = booked_count - 1 WHERE id = ?",
                (slot["id"],),
            )
            raise BookingError(
                "duplicate_period", "你在该时段已有预约，请先取消"
            ) from None

        room = conn.execute(
            "SELECT name FROM room WHERE id = ?", (room_id,)
        ).fetchone()
        return BookingResult(
            code=code,
            booking_id=cur.lastrowid,
            room_name=room["name"],
            day=day,
            period=period,
        )


def _unique_code(conn: sqlite3.Connection) -> str:
    """生成取书短码。

    随机 6 位而非顺序号：顺序号可以被猜到别人的预约。
    碰撞时重试，上限 10 次后放弃（概率上几乎不可能发生）。
    """
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉易混的 I O 0 1
    for _ in range(10):
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        exists = conn.execute(
            "SELECT 1 FROM booking WHERE code = ?", (code,)
        ).fetchone()
        if exists is None:
            return code
    raise BookingError("code_exhausted", "系统繁忙，请重试")


def cancel(
    conn: sqlite3.Connection, user_id: int, booking_id: int
) -> str:
    """取消预约并归还名额，返回被取消的预约码。"""
    with transaction(conn):
        row = conn.execute(
            "SELECT id, code, slot_id, status FROM booking WHERE id = ? AND user_id = ?",
            (booking_id, user_id),
        ).fetchone()
        if row is None:
            raise BookingError("not_found", "预约不存在")
        if row["status"] != "confirmed":
            raise BookingError("not_cancellable", "该预约已不可取消")

        conn.execute(
            "UPDATE booking SET status = 'cancelled', closed_at = ?, "
            "close_reason = 'user_cancelled' WHERE id = ?",
            (_now_text(), row["id"]),
        )
        conn.execute(
            "UPDATE slot SET booked_count = booked_count - 1 WHERE id = ? AND booked_count > 0",
            (row["slot_id"],),
        )
        return row["code"]


def release_expired(
    conn: sqlite3.Connection,
    grace_minutes: int = DEFAULT_HOLD_MINUTES,
    *,
    now: datetime | None = None,
) -> int:
    """释放「时段已开始但没签到」的预约，返回释放数量。

    这个函数需要被定时调用（cron），否则名额永远被占着。
    PythonAnywhere 免费版支持每天一次的定时任务，见 docs/DEPLOY.md。

    判断依据是**时段开始时间**，不是预约的创建时间。这一点极其重要：
    以前按 `created_at < now - 30min` 判断，导致用户今天约明天的位置后，
    30 分钟后定时任务就把它释放了 —— 预约等于无效。用户第二天到门口
    才发现位置没了，而这中间没有任何提示。判断依据改成时段开始时间后，
    明天的预约要等到明天那个时段开始 30 分钟后才可能被释放。

    比较放在 Python 里做而不是写进 SQL，是因为 SQLite 的 `datetime('now')`
    是 **UTC**，而 `day`/`period` 表达的是**本地时间**。两者混在一个
    SQL 条件里，在中国时区会差 8 小时，释放时机完全错位。
    """

    now = now or datetime.now()
    # 先粗筛：只取「日期不晚于今天」的待签到预约。明天的预约永远不该
    # 在这个阶段被考虑，一条 SQL 就排除了，不用逐条算时间。
    rows = conn.execute(
        """
        SELECT id, slot_id, day, period FROM booking
         WHERE status = 'confirmed'
           AND checked_in_at IS NULL
           AND day <= ?
        """,
        (now.date().isoformat(),),
    ).fetchall()

    expired = []
    for row in rows:
        try:
            start = datetime.strptime(row["day"], "%Y-%m-%d").replace(
                hour=row["period"]
            )
        except ValueError:
            # day 存的是坏数据，不该让整个清理任务崩掉。跳过并继续。
            continue
        if now > start + timedelta(minutes=grace_minutes):
            expired.append(row)

    if not expired:
        return 0

    with transaction(conn):
        for row in expired:
            conn.execute(
                "UPDATE booking SET status = 'released', closed_at = ?, "
                "close_reason = 'no_checkin' WHERE id = ? AND status = 'confirmed'",
                (_now_text(), row["id"]),
            )
            conn.execute(
                "UPDATE slot SET booked_count = booked_count - 1 "
                "WHERE id = ? AND booked_count > 0",
                (row["slot_id"],),
            )
    return len(expired)


def check_in(
    conn: sqlite3.Connection, user_id: int, booking_id: int, *,
    now: datetime | None = None,
) -> str:
    """签到。只允许在时段开始前后一定窗口内签到。"""
    now = now or datetime.now()
    with transaction(conn):
        row = conn.execute(
            "SELECT id, code, day, period, status, checked_in_at FROM booking "
            "WHERE id = ? AND user_id = ?",
            (booking_id, user_id),
        ).fetchone()
        if row is None:
            raise BookingError("not_found", "预约不存在")
        if row["status"] != "confirmed":
            raise BookingError("not_checkinable", "该预约状态不可签到")
        if row["checked_in_at"]:
            raise BookingError("already_checked_in", "已签到")

        start = datetime.strptime(row["day"], "%Y-%m-%d").replace(hour=row["period"])
        # 允许提前 15 分钟到迟到 15 分钟
        if now < start - timedelta(minutes=15):
            raise BookingError("too_early", "还没到签到时间")
        if now > start + timedelta(minutes=15):
            raise BookingError("too_late", "已超过签到时间，预约将自动释放")

        conn.execute(
            "UPDATE booking SET checked_in_at = ? WHERE id = ?",
            (_now_text(), row["id"]),
        )
        return row["code"]


def list_user_bookings(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    include_closed: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """分页列出用户的预约，返回 `(当页记录, 总数)`。

    必须分页：一个用户约满一年会有几百条记录，不分页的话接口随使用时间
    变慢，前端一次渲染几百个 DOM 节点也会卡。`total` 单独查一次，前端
    才能算出总页数。
    """
    where = "WHERE b.user_id = ?"
    params: list[object] = [user_id]
    if not include_closed:
        where += " AND b.status = 'confirmed'"

    total = conn.execute(
        f"SELECT COUNT(*) FROM booking b {where}", params
    ).fetchone()[0]

    sql = f"""
        SELECT b.id, b.code, b.day, b.period, b.status, b.created_at,
               b.checked_in_at, r.name AS room_name, r.building
          FROM booking b JOIN room r ON r.id = b.room_id
          {where}
         ORDER BY b.day DESC, b.period DESC
         LIMIT ? OFFSET ?
    """
    rows = conn.execute(sql, [*params, limit, offset]).fetchall()
    return [dict(r) for r in rows], total


def availability(
    conn: sqlite3.Connection, day: str, user_id: int | None = None
) -> list[dict]:
    """某天所有房间的时段占用情况，供前端排布网格。

    `user_id` 非空时每个格子会带上 `mine`：当前用户是否已约了该时段。
    这个标记必须由服务端算，不能让前端从预约列表推 —— 预约列表是分页的，
    第 2 页的预约在前端看不到，会把「已约」错标成「可约」。
    """
    validate_day(day)

    mine: set[tuple[int, int]] = set()
    if user_id is not None:
        mine = {
            (row["room_id"], row["period"])
            for row in conn.execute(
                "SELECT room_id, period FROM booking "
                "WHERE user_id = ? AND day = ? AND status = 'confirmed'",
                (user_id, day),
            )
        }

    rooms = conn.execute(
        "SELECT id, name, building, capacity, kind, open_period, close_period "
        "FROM room WHERE active = 1 ORDER BY kind, name"
    ).fetchall()
    result = []
    for room in rooms:
        slots = conn.execute(
            "SELECT period, booked_count, closed FROM slot WHERE room_id = ? AND day = ?",
            (room["id"], day),
        ).fetchall()
        used = {s["period"]: (s["booked_count"], s["closed"]) for s in slots}
        cells = []
        for period in range(room["open_period"], room["close_period"]):
            booked, closed = used.get(period, (0, 0))
            cells.append(
                {
                    "period": period,
                    "label": _PERIOD_LABEL_FMT.format(period, period + 1),
                    "booked": booked,
                    "capacity": room["capacity"],
                    "closed": bool(closed),
                    "full": booked >= room["capacity"],
                    "mine": (room["id"], period) in mine,
                }
            )
        result.append(
            {
                "room_id": room["id"],
                "name": room["name"],
                "building": room["building"],
                "kind": room["kind"],
                "capacity": room["capacity"],
                "slots": cells,
            }
        )
    return result

