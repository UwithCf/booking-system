"""页面路由：返回单页应用外壳。"""

from __future__ import annotations

from flask import Blueprint, jsonify, render_template

from .. import __version__
from ..clock import local_now, tz_offset_label

bp = Blueprint("pages", __name__)


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/health")
def health():
    """供部署平台探活。

    真查一次数据库，而不是无脑返回 `ok` —— 探活的意义就是发现「进程活着
    但用不了」的状态。数据库文件权限错了、磁盘满了、schema 没初始化，
    这些都是最常见的上线事故，而它们发生时进程本身完全正常。只回 200 的
    探活会让你以为一切正常，直到用户报错。

    数据库不可用时返回 503，部署平台据此重启或告警。
    """
    from ..db import get_db

    try:
        get_db().execute("SELECT 1 FROM room LIMIT 1").fetchone()
        room_ok = True
    except Exception:
        # 探活要吞掉一切异常，只报「能不能用」。这里抛出去就没有探活可言了。
        room_ok = False

    payload = {
        "ok": room_ok,
        "service": "booking",
        "version": __version__,
        "database": "ok" if room_ok else "unavailable",
        "server_time": local_now().strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": f"UTC{tz_offset_label()}",
    }
    return jsonify(payload), (200 if room_ok else 503)
