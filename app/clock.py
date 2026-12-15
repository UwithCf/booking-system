"""统一本地时钟。

预约系统的 day / period / 时间戳都按"业务所在时区"的墙上时间解释。
以前散落各处的 ``datetime.now()`` / ``date.today()`` 依赖服务器系统时区，
而 PythonAnywhere 的默认时区是 UTC：北京时间 00:00-08:00 期间，"今天"、
"可预约日期"、统计和节流窗口都会整体错 8 小时。

这里统一使用固定 UTC 偏移（默认 +08:00），不依赖系统时区或 tzdata，
Windows / 精简容器同样可用；确实不在东八区部署时可用
``BOOKING_TZ_OFFSET`` 覆盖（格式 ``+08:00`` / ``-05:00``）。
"""

from __future__ import annotations

import os
import re
from datetime import UTC, date, datetime, timedelta, timezone

DEFAULT_TZ_OFFSET = "+08:00"
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


def parse_tz_offset(value: str | None = None) -> timedelta:
    """解析 ``+HH:MM`` 偏移；非法配置直接报错，避免静默使用错误时区。"""
    raw = (
        value if value is not None else os.environ.get("BOOKING_TZ_OFFSET", DEFAULT_TZ_OFFSET)
    ).strip()
    match = _OFFSET_RE.match(raw)
    if not match:
        raise ValueError(f"BOOKING_TZ_OFFSET 格式应为 +HH:MM 或 -HH:MM，实际为 {raw!r}")
    sign = 1 if match.group(1) == "+" else -1
    hours, minutes = int(match.group(2)), int(match.group(3))
    if hours > 14 or minutes > 59:
        raise ValueError(f"BOOKING_TZ_OFFSET 超出范围：{raw!r}")
    return sign * timedelta(hours=hours, minutes=minutes)


def tz_offset_label(value: str | None = None) -> str:
    """返回规范化偏移文本，如 ``+08:00``。"""
    delta = parse_tz_offset(value)
    total = int(delta.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{(total % 3600) // 60:02d}"


def local_now() -> datetime:
    """业务时区的当前时刻（naive datetime，和数据库里的本地时间戳一致）。"""
    offset = parse_tz_offset()
    tz = timezone(offset)
    return datetime.now(UTC).astimezone(tz).replace(tzinfo=None)


def local_today() -> date:
    return local_now().date()


def now_text(moment: datetime | None = None) -> str:
    """落盘时间戳格式，与 SQLite ``datetime('now')`` 的文本格式一致。"""
    return (moment or local_now()).strftime("%Y-%m-%d %H:%M:%S")
