"""API 层公共依赖：登录校验、参数解析。"""

from __future__ import annotations

import functools

from flask import g, jsonify, session

from ..db import get_db
from ..services.auth import User, get_user


def current_user() -> User | None:
    """取当前登录用户，结果缓存在 `g` 上供一次请求多次使用。"""
    if "current_user" in g:
        return g.current_user
    user_id = session.get("uid")
    user = get_user(get_db(), user_id) if user_id else None
    if user_id and user is None:
        # 用户已被删除但 cookie 还在，清掉会话避免反复查询
        session.clear()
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
