"""测试夹具。

每个测试用独立的临时数据库，`AUTO_INIT_DB` 默认开启会自动建表。
用 `tmp_path` pytest 内置夹具，测试结束自动清理。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# 让 `import app` 生效（pytest 从项目根运行时通常已可用，这里兜底）
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import create_app
from app.db import connect

_ENV_VARS_TO_CLEAR = (
    "FLASK_ENV",
    "FLASK_DEBUG",
    "BOOKING_SECRET",
    "BOOKING_DB",
    "BOOKING_CORS",
    "BOOKING_COOKIE_SECURE",
    "BOOKING_TRUST_X_FORWARDED_FOR",
    "BOOKING_ADMIN_PASSWORD",
)


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    """每个测试从干净的环境变量开始。

    外部 shell 里的 FLASK_ENV=development 会让「生产环境缺少密钥必须报错」
    这类测试误判；BOOKING_* 也会把开发库/密钥带进临时库测试。
    """
    for name in _ENV_VARS_TO_CLEAR:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def app(tmp_path):
    db_path = tmp_path / "test.sqlite3"
    application = create_app(
        {
            "TESTING": True,
            "DATABASE": str(db_path),
            "SECRET_KEY": "test-secret",
            "AUTO_INIT_DB": True,
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def conn(app):
    """直连数据库，用于断言底层状态（不经过 API）。"""
    connection = connect(app.config["DATABASE"])
    yield connection
    connection.close()


@pytest.fixture()
def room(app, conn):
    """建一个容量 1 的自习室，返回 id。"""
    with conn:
        cur = conn.execute(
            "INSERT INTO room (name, building, capacity, kind, open_period, close_period) "
            "VALUES ('A101', '一教', 1, 'study', 8, 22)"
        )
    return cur.lastrowid


@pytest.fixture()
def big_room(app, conn):
    """建一个容量 30 的自习室，用于测试座位式预约。"""
    with conn:
        cur = conn.execute(
            "INSERT INTO room (name, building, capacity, kind, open_period, close_period) "
            "VALUES ('B201', '二教', 30, 'study', 8, 22)"
        )
    return cur.lastrowid


@pytest.fixture()
def user(client):
    """注册并返回已登录的测试客户端 + 用户信息。"""
    resp = client.post(
        "/api/register",
        json={"student_no": "2021001", "name": "张三", "password": "password123"},
    )
    assert resp.status_code == 201, resp.get_json()
    return {"client": client, "data": resp.get_json()["data"]}


def register_user(client, student_no: str, name: str = "测试用户"):
    resp = client.post(
        "/api/register",
        json={"student_no": student_no, "name": name, "password": "password123"},
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["data"]
