"""页面路由：返回单页应用外壳。"""

from __future__ import annotations

from flask import Blueprint, render_template

bp = Blueprint("pages", __name__)


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/health")
def health():
    """供部署平台探活。

    PythonAnywhere 不强制要求，但 Render / Koyeb 之类会用它判断服务是否
    就绪。返回 JSON 而不是 204，方便人工排查。
    """
    from flask import jsonify

    return jsonify({"ok": True, "service": "booking", "version": "1.0.0"})
