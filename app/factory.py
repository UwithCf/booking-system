"""应用工厂。

用工厂函数而不是模块级 `app = Flask(__name__)`，是为了让测试能创建
多个独立实例（各自的临时数据库），互不干扰。
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from flask import Flask, jsonify, request

from . import db as db_module
from .api.pages import bp as pages_bp
from .api.routes import bp as api_bp


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.from_mapping(
        # 数据库放在实例目录，PythonAnywhere 上该目录可写
        DATABASE=os.environ.get("BOOKING_DB", str(_default_db_path())),
        SECRET_KEY=os.environ.get("BOOKING_SECRET") or secrets.token_hex(32),
        # 会话 cookie 安全项。没有 HTTPS 时只能用 Lax，否则本地开发无法登录。
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_env_flag("BOOKING_COOKIE_SECURE", default=False),
        # 允许前端跨源调试（生产留空即为同源，不下发任何 CORS 头）
        CORS_ORIGIN=os.environ.get("BOOKING_CORS", ""),
    )
    if config:
        app.config.update(config)

    # 让接口直接返回中文，而不是 `\u5b9e\u9a8c\u697c`。
    # Flask 2.3 之后 `JSON_AS_ASCII` 这个配置项已经不再生效（不报错、
    # 也不起作用），必须改用 `app.json.ensure_ascii`。直接调接口看响应
    # 会以为中文乱了，其实只是被转义了。
    app.json.ensure_ascii = False

    db_module.init_app(app)
    app.register_blueprint(pages_bp)
    app.register_blueprint(api_bp, url_prefix="/api")

    if app.config.get("AUTO_INIT_DB", True):
        Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
        db_module.init_db(app.config["DATABASE"])

    _register_error_handlers(app)
    _register_security_headers(app)
    return app


def _register_security_headers(app: Flask) -> None:
    """给每个响应补上安全相关的头，以及可选的 CORS 头。

    这个项目正常部署时前后端同源，不需要 CORS；`BOOKING_CORS` 只在
    想单独调接口调试时才有用。但如果配置了却没人读，那就是个谎——
    用户以为设了有效，其实一条头都没下发。所以要么真实现，要么删掉，
    这里选择真实现。

    只回显**精确匹配**的来源，不做前缀/包含判断：`startswith` 那种写法
    会让 `https://evil-example.com` 匹配到 `https://evil.example.com`
    的前缀而放行。
    """

    @app.after_request
    def _add_headers(resp):
        # 阻止浏览器把响应猜成别的类型（比如把上传的文件当 HTML 执行）
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        # 不允许被嵌进别人的 iframe，避免点击劫持
        resp.headers.setdefault("X-Frame-Options", "DENY")
        # 跳转到外部站点时不带 Referer，避免把内部地址泄露出去
        resp.headers.setdefault("Referrer-Policy", "same-origin")

        origin = app.config.get("CORS_ORIGIN") or ""
        if origin:
            allowed = {o.strip() for o in origin.split(",") if o.strip()}
            request_origin = request.headers.get("Origin")
            if request_origin in allowed:
                resp.headers["Access-Control-Allow-Origin"] = request_origin
                resp.headers["Access-Control-Allow-Credentials"] = "true"
                resp.headers["Vary"] = "Origin"
        return resp


def _default_db_path() -> Path:
    return Path(__file__).resolve().parent.parent / "instance" / "booking.sqlite3"


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _register_error_handlers(app: Flask) -> None:
    from .services.auth import AuthError
    from .services.booking import BookingError

    @app.errorhandler(AuthError)
    def _auth_error(exc: AuthError):
        # 认证失败一律 400/401，但错误码区分原因供前端展示。
        # 注意不把「学号不存在」和「密码错误」区分开。
        status = 401 if exc.code == "bad_credentials" else 400
        return jsonify({"ok": False, "code": exc.code, "error": exc.message}), status

    @app.errorhandler(BookingError)
    def _booking_error(exc: BookingError):
        status = 404 if exc.code in {"not_found", "room_not_found", "no_such_slot"} else 409
        if exc.code in {"bad_day", "past_day", "too_far", "past_period", "bad_request"}:
            status = 400
        return jsonify({"ok": False, "code": exc.code, "error": exc.message}), status

    @app.errorhandler(404)
    def _not_found(exc):
        return jsonify({"ok": False, "code": "http_404", "error": "接口不存在"}), 404

    @app.errorhandler(500)
    def _server_error(exc):
        # 不把堆栈泄露给客户端。真实排查看服务端日志。
        app.logger.exception("unhandled error")
        return jsonify({"ok": False, "code": "server_error", "error": "服务器内部错误"}), 500
