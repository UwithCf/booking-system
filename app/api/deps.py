"""API 层公共依赖：登录校验、参数解析。"""

from __future__ import annotations

import functools

from flask import g, jsonify, session

from ..db import get_db
from ..services.auth import User, get_user


def current_user() -> User | None:
    """取当前登录用户，结果缓存在 `g` 上供一次请求多次使用。

    除了「会话里有没有 uid」，还要比对会话版本号：改密码会让
    `user.token_version` 加一，于是其它设备上带着旧版本号的 cookie 在
    这里被认不出来，等于被踢下线。无状态 cookie 本身做不到这件事，
    见 `app/services/auth.py` 的模块 docstring。

    老 cookie（本次升级前签发）里没有 `tv` 字段，按 0 处理，而
    `token_version` 默认值也是 0，所以部署时不踢人。
    """
    if "current_user" in g:
        return g.current_user
    user = None
    user_id = session.get("uid")
    if user_id:
        user = get_user(get_db(), user_id)
        if user is None:
            # 用户已被删除但 cookie 还在，清掉会话避免反复查询
            session.clear()
        elif int(session.get("tv", 0)) != user.token_version:
            # 密码在别处改过了，这个 cookie 已作废。清掉它，让前端看到
            # 未登录而不是反复撞 401。
            session.clear()
            user = None
    g.current_user = user
    return user


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            return jsonify({"ok": False, "code": "login_required", "error": "请先登录"}), 401
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify({"ok": False, "code": "login_required", "error": "请先登录"}), 401
        if not user.is_admin:
            return jsonify({"ok": False, "code": "forbidden", "error": "需要管理员权限"}), 403
        return view(*args, **kwargs)

    return wrapped


def user_payload(user: User) -> dict:
    return {
        "id": user.id,
        "student_no": user.student_no,
        "name": user.name,
        "role": user.role,
        "is_admin": user.is_admin,
    }


def start_session(user: User) -> None:
    """登录 / 注册成功后的会话换发。

    `session.clear()` 必须在写 uid 之前：不清的话，攻击者可以预先在
    受害者浏览器里种一个自己的会话（会话固定），受害者登录后仍然用着
    那个已知的 session。换发一个新的才安全。

    同时记下当前的 `token_version`，供 `current_user()` 比对。
    """
    session.clear()
    session["uid"] = user.id
    session["tv"] = user.token_version
