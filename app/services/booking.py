"""预约核心逻辑：抢号、取消、签到、超时释放、时段开关。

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

时间语义（踩过坑，别改）
------------------------
`day` / `period` / 所有时间戳都是**本地时间**，由 Python 写出。
绝不在 SQL 里用 `datetime('now')` / `date('now')`：那是 **UTC**，
和 `day`/`period` 表达的本地时间混用，在中国时区会差 8 小时。
`_now_text()` 是时间戳的唯一来源。

生命周期
--------
    confirmed ──取消──→ cancelled   （名额归还）
        │
        ├──未签到且超过截止时间──→ released   （名额归还）
        └──已签到且时段结束──────→ completed  （名额归还）

名额的唯一口径是 `slot.booked_count`，它等于该时段 `status = 'confirmed'`
的行数。任何让预约离开 `confirmed` 的路径都必须把 `booked_count` 减回去，
否则名额会被永久吞掉。
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..db import transaction

# ---------------------------------------------------------------------------
# 时间常量
# ---------------------------------------------------------------------------

# 一个时段固定 1 小时（period 是整点小时序号）。用于判断「时段是否已结束」。
SLOT_MINUTES = 60

# 未签到自动释放的宽限期。这个值同时定义了两件事：
#   1. 签到截止时间 = 时段开始 + 本值；
#   2. 定时任务的释放判据 = 时段开始 + 本值。
# 两者必须用同一个数，否则会出现「已经不能签到、但还没被释放」的死区，
# 用户看到预约还在却点不动签到。历史上这个坑真的存在（签到窗口 15 分钟、
# 释放宽限 30 分钟，中间 15 分钟用户完全无法操作）。
DEFAULT_HOLD_MINUTES = 30
MIN_HOLD_MINUTES = 5
MAX_HOLD_MINUTES = 240

# 允许提前多久签到。
CHECKIN_EARLY_MINUTES = 15

# 能提前多少天预约。限制是为了避免有人把未来一整年的时段全占掉。
DEFAULT_MAX_ADVANCE_DAYS = 7
MIN_ADVANCE_DAYS = 1
MAX_ADVANCE_DAYS = 30

_PERIOD_LABEL_FMT = "{:02d}:00-{:02d}:00"

# `setting` 表里的键名。这张表存在的意义就是让管理员能在不改代码、
# 不重启进程的前提下调整上面两个策略值。
SETTING_MAX_ADVANCE_DAYS = "max_advance_days"
SETTING_HOLD_MINUTES = "hold_minutes"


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
    所以 `created_at` / `closed_at` / `checked_in_at` 一律由 Python 写，
    语义只有一种。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 可配置策略（存在 setting 表，管理端可改）
# ---------------------------------------------------------------------------

def get_int_setting(
    conn: sqlite3.Connection,
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """读一个整数型配置，缺失或脏数据都退回默认值。

    脏数据（比如有人手工把 value 改成 "abc"）不应该让整个接口 500，
    所以这里只做「能解析且在范围内才采用」的判断。
    """
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        value = int(row["value"])
    except (TypeError, ValueError):
        return default
    if not minimum <= value <= maximum:
        return default
    return value


def set_int_setting(
    conn: sqlite3.Connection,
    key: str,
    value: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """写一个整数型配置，越界直接拒绝（不做静默截断，免得管理员以为改成了）。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise BookingError("bad_request", f"{key} 必须是整数") from None
    if not minimum <= parsed <= maximum:
        raise BookingError(
            "bad_request", f"{key} 必须在 {minimum} 到 {maximum} 之间"
        )
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(parsed)),
        )
    return parsed


def max_advance_days(conn: sqlite3.Connection) -> int:
    return get_int_setting(
        conn,
        SETTING_MAX_ADVANCE_DAYS,
        DEFAULT_MAX_ADVANCE_DAYS,
        minimum=MIN_ADVANCE_DAYS,
        maximum=MAX_ADVANCE_DAYS,
    )


def hold_minutes(conn: sqlite3.Connection) -> int:
    return get_int_setting(
        conn,
        SETTING_HOLD_MINUTES,
        DEFAULT_HOLD_MINUTES,
        minimum=MIN_HOLD_MINUTES,
        maximum=MAX_HOLD_MINUTES,
    )


def current_settings(conn: sqlite3.Connection) -> dict:
    """给管理端用的策略快照，带上取值范围，前端就不用把边界硬编码一遍。"""
    return {
        "max_advance_days": max_advance_days(conn),
        "hold_minutes": hold_minutes(conn),
        "limits": {
            "max_advance_days": {"min": MIN_ADVANCE_DAYS, "max": MAX_ADVANCE_DAYS},
            "hold_minutes": {"min": MIN_HOLD_MINUTES, "max": MAX_HOLD_MINUTES},
        },
    }


# ---------------------------------------------------------------------------
# 时段行
# ---------------------------------------------------------------------------

def ensure_slots(
    conn: sqlite3.Connection, room_id: int, day: str, *, require_active: bool = True
) -> int:
    """为某房间某天补齐时段行，返回补齐的数量。

    时段行必须是「先存在后争抢」，否则 UPDATE 无从下手。用
    `INSERT OR IGNORE` 保证并发补齐时不会互相冲突，也不会重复插入。
    已存在的行（可能已经有人预约）保持原样。

    `require_active=False` 供管理端使用：管理员必须能给一个已经停用的
    房间预先把时段行建出来（比如停用期间要提前标记节假日关闭）。
    """
    sql = "SELECT open_period, close_period FROM room WHERE id = ?"
    params: tuple = (room_id,)
    if require_active:
        sql += " AND active = 1"
    room = conn.execute(sql, params).fetchone()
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


def validate_day(day: str, *, max_advance: int | None = None) -> date:
    """校验日期是否落在允许预约的窗口内。

    `max_advance` 由调用方从 `setting` 读出后传入；不传就用默认值，
    这样纯函数式的调用（比如单元测试）不需要连库。
    """
    parsed = _parse_day(day)
    today = _today()
    limit = DEFAULT_MAX_ADVANCE_DAYS if max_advance is None else max_advance
    if parsed < today:
        raise BookingError("past_day", "不能预约过去的日期")
    if (parsed - today).days > limit:
        raise BookingError("too_far", f"最多只能提前 {limit} 天预约")
    return parsed


# ---------------------------------------------------------------------------
# 抢号
# ---------------------------------------------------------------------------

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
    validate_day(day, max_advance=max_advance_days(conn))

    # 过去或正在进行中的时段不允许预约。用 now 而不是 date.today()，
    # 这样测试可以注入固定时间。
    if _parse_day(day) == now.date() and period <= now.hour:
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
                INSERT INTO booking
                    (code, user_id, slot_id, room_id, day, period, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (code, user_id, slot["id"], room_id, day, period, _now_text()),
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


# ---------------------------------------------------------------------------
# 取消
# ---------------------------------------------------------------------------

def cancel(conn: sqlite3.Connection, user_id: int, booking_id: int) -> str:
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


# ---------------------------------------------------------------------------
# 定时任务：释放未签到 + 结束已签到
# ---------------------------------------------------------------------------

def _slot_start(day: str, period: int) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=period)


def release_expired(
    conn: sqlite3.Connection,
    grace_minutes: int | None = None,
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

    `grace_minutes` 不传时读 `setting`，与签到截止时间共用同一个数，
    所以「不能签到了」和「被释放了」是同一时刻，不会出现操作死区。

    比较放在 Python 里做而不是写进 SQL，是因为 SQLite 的 `datetime('now')`
    是 **UTC**，而 `day`/`period` 表达的是**本地时间**。两者混在一个
    SQL 条件里，在中国时区会差 8 小时，释放时机完全错位。
    """

    now = now or datetime.now()
    grace = hold_minutes(conn) if grace_minutes is None else grace_minutes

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
            start = _slot_start(row["day"], row["period"])
        except ValueError:
            # day 存的是坏数据，不该让整个清理任务崩掉。跳过并继续。
            continue
        if now > start + timedelta(minutes=grace):
            expired.append(row)

    if not expired:
        return 0

    stamp = _now_text()
    with transaction(conn):
        for row in expired:
            # 带 `status = 'confirmed'` 条件，防止与并发的取消 / 签到互相覆盖。
            cur = conn.execute(
                "UPDATE booking SET status = 'released', closed_at = ?, "
                "close_reason = 'no_checkin' WHERE id = ? AND status = 'confirmed'",
                (stamp, row["id"]),
            )
            if cur.rowcount == 0:
                # 这一行刚被别的进程改掉了（取消 / 签到），名额已经由那条路径归还。
                continue
            conn.execute(
                "UPDATE slot SET booked_count = booked_count - 1 "
                "WHERE id = ? AND booked_count > 0",
                (row["slot_id"],),
            )
    return len(expired)


def complete_finished(
    conn: sqlite3.Connection, *, now: datetime | None = None
) -> int:
    """把「已签到且时段已结束」的预约标记为 `completed`，返回数量。

    没有这一步的话，签到过的预约会永远停在 `confirmed`：名次一直被算作
    「有效预约」，管理端统计偏高，用户列表里也永远显示「已确认」。
    schema 里定义了 `completed` 状态却从来没人写入，是个真实存在的缺陷。

    这里只改状态并归还名额，不删除记录 —— 历史签到记录是有价值的。
    """
    now = now or datetime.now()
    rows = conn.execute(
        """
        SELECT id, slot_id, day, period FROM booking
         WHERE status = 'confirmed'
           AND checked_in_at IS NOT NULL
           AND day <= ?
        """,
        (now.date().isoformat(),),
    ).fetchall()

    finished = []
    for row in rows:
        try:
            end = _slot_start(row["day"], row["period"]) + timedelta(minutes=SLOT_MINUTES)
        except ValueError:
            continue
        if now >= end:
            finished.append(row)

    if not finished:
        return 0

    stamp = _now_text()
    with transaction(conn):
        for row in finished:
            cur = conn.execute(
                "UPDATE booking SET status = 'completed', closed_at = ?, "
                "close_reason = 'finished' WHERE id = ? AND status = 'confirmed'",
                (stamp, row["id"]),
            )
            if cur.rowcount == 0:
                continue
            conn.execute(
                "UPDATE slot SET booked_count = booked_count - 1 "
                "WHERE id = ? AND booked_count > 0",
                (row["slot_id"],),
            )
    return len(finished)


# ---------------------------------------------------------------------------
# 签到
# ---------------------------------------------------------------------------

def check_in(
    conn: sqlite3.Connection,
    user_id: int,
    booking_id: int,
    *,
    now: datetime | None = None,
) -> str:
    """签到。允许在时段开始前 15 分钟到「开始 + 宽限期」之间签到。

    上界刻意等于 `release_expired` 的释放判据，两边读同一个 `setting`。
    这样不会出现「已经不能签到但预约还显示有效」的 15 分钟死区。
    """
    now = now or datetime.now()
    grace = hold_minutes(conn)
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

        try:
            start = _slot_start(row["day"], row["period"])
        except ValueError:
            raise BookingError("bad_request", "预约日期数据异常") from None

        if now < start - timedelta(minutes=CHECKIN_EARLY_MINUTES):
            raise BookingError(
                "too_early",
                f"还没到签到时间，可在时段开始前 {CHECKIN_EARLY_MINUTES} 分钟签到",
            )
        if now > start + timedelta(minutes=grace):
            raise BookingError("too_late", "已超过签到时间，预约将被自动释放")

        conn.execute(
            "UPDATE booking SET checked_in_at = ? WHERE id = ?",
            (_now_text(), row["id"]),
        )
        return row["code"]


# ---------------------------------------------------------------------------
# 管理端：关闭 / 开放时段
# ---------------------------------------------------------------------------

def set_slots_closed(
    conn: sqlite3.Connection,
    room_id: int,
    day: str,
    periods: list[int] | None = None,
    *,
    closed: bool = True,
) -> dict:
    """关闭（或重新开放）某房间某天的时段，返回 {closed, affected}。

    这里必须先 `ensure_slots()`，原因是一个真实踩到的缺陷：
    时段行是「等到有人点预约时」才被懒创建的，而一个还从没人约过的
    日期在 `slot` 表里**一行都没有**。此时直接
    `UPDATE slot SET closed = 1` 影响 0 行却返回成功，管理员以为关掉了，
    用户照样能约上 —— 静默失败比报错更糟。

    已经存在的预约**不会**被取消（和停用房间同一原则：那是已经做出的
    承诺）。返回 `affected` 让管理员知道要通知多少人。
    """
    validate_day(day, max_advance=max_advance_days(conn))

    with transaction(conn):
        room = conn.execute(
            "SELECT open_period, close_period FROM room WHERE id = ?", (room_id,)
        ).fetchone()
        if room is None:
            raise BookingError("room_not_found", "房间不存在")

        ensure_slots(conn, room_id, day, require_active=False)

        flag = 1 if closed else 0
        if periods:
            wanted = sorted({int(p) for p in periods})
            placeholders = ",".join("?" * len(wanted))
            cur = conn.execute(
                f"UPDATE slot SET closed = ? WHERE room_id = ? AND day = ? "
                f"AND period IN ({placeholders})",
                (flag, room_id, day, *wanted),
            )
            affected_sql = (
                f"SELECT COUNT(*) FROM booking WHERE room_id = ? AND day = ? "
                f"AND status = 'confirmed' AND period IN ({placeholders})"
            )
            affected = conn.execute(
                affected_sql, (room_id, day, *wanted)
            ).fetchone()[0]
        else:
            cur = conn.execute(
                "UPDATE slot SET closed = ? WHERE room_id = ? AND day = ?",
                (flag, room_id, day),
            )
            affected = conn.execute(
                "SELECT COUNT(*) FROM booking WHERE room_id = ? AND day = ? "
                "AND status = 'confirmed'",
                (room_id, day),
            ).fetchone()[0]

    return {"closed": cur.rowcount, "affected": affected}


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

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
               b.checked_in_at, b.closed_at, b.close_reason,
               r.name AS room_name, r.building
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
    validate_day(day, max_advance=max_advance_days(conn))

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
