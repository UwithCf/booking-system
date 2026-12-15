"""安全加固回归测试。

覆盖三块审计修复：
1. SECRET_KEY 生产 fail-fast，仅开发/测试允许随机临时密钥；
2. `must_change_password` 强制改密流程与旧默认口令管理员的平滑迁移；
3. 登录节流新增 IP 维度，以及 `X-Forwarded-For` 的可信开关。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import timedelta

import pytest

from app import create_app
from app.api.routes import _client_ip
from app.clock import local_now
from app.db import connect, init_db
from app.services import auth as auth_svc
from app.services.auth import MAX_FAILED_ATTEMPTS, MAX_FAILED_ATTEMPTS_PER_IP, AuthError


def _register(client, student_no: str, password: str = "password123"):
    resp = client.post(
        "/api/register",
        json={"student_no": student_no, "name": "测试用户", "password": password},
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["data"]


# ---------------------------------------------------------------------------
# SECRET_KEY：生产缺配置必须启动失败
# ---------------------------------------------------------------------------


def test_secret_key_from_environment(monkeypatch):
    monkeypatch.setenv("BOOKING_SECRET", "env-provided-secret")
    app = create_app({"AUTO_INIT_DB": False})
    assert app.config["SECRET_KEY"] == "env-provided-secret"


def test_empty_environment_secret_is_treated_as_missing(monkeypatch):
    """空字符串不能当成有效密钥（部署模板里留空是常见错误）。"""
    monkeypatch.setenv("BOOKING_SECRET", "")
    monkeypatch.delenv("FLASK_ENV", raising=False)
    with pytest.raises(RuntimeError, match="BOOKING_SECRET"):
        create_app({"AUTO_INIT_DB": False})


def test_secret_key_falls_back_in_testing_mode(monkeypatch):
    monkeypatch.delenv("BOOKING_SECRET", raising=False)
    app = create_app({"TESTING": True, "AUTO_INIT_DB": False})
    assert len(app.config["SECRET_KEY"]) == 64


def test_secret_key_falls_back_in_debug_mode(monkeypatch):
    monkeypatch.delenv("BOOKING_SECRET", raising=False)
    app = create_app({"DEBUG": True, "AUTO_INIT_DB": False})
    assert len(app.config["SECRET_KEY"]) == 64


def test_secret_key_falls_back_with_flask_env_development(monkeypatch):
    monkeypatch.delenv("BOOKING_SECRET", raising=False)
    monkeypatch.setenv("FLASK_ENV", "development")
    app = create_app({"AUTO_INIT_DB": False})
    assert len(app.config["SECRET_KEY"]) == 64


def test_secret_key_production_fails_fast_with_clear_message(monkeypatch):
    monkeypatch.delenv("BOOKING_SECRET", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    with pytest.raises(RuntimeError) as exc:
        create_app({"AUTO_INIT_DB": False})
    assert "BOOKING_SECRET" in str(exc.value)
    assert "多 worker" in str(exc.value)


# ---------------------------------------------------------------------------
# 强制改密
# ---------------------------------------------------------------------------


def test_flagged_user_can_login_only_to_password_change(client, conn):
    auth_svc.register(conn, "2021001", "张三", "password123", must_change_password=True)
    resp = client.post("/api/login", json={"student_no": "2021001", "password": "password123"})
    assert resp.status_code == 200
    assert resp.get_json()["data"]["must_change_password"] is True

    # /api/me 放行，前端才能读到标记并渲染改密卡片
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.get_json()["data"]["must_change_password"] is True

    # /api/logout 放行，用户可以从卡住的界面退出
    assert client.post("/api/logout").status_code == 200
    assert (
        client.post(
            "/api/login", json={"student_no": "2021001", "password": "password123"}
        ).status_code
        == 200
    )

    blocked = client.get("/api/bookings")
    assert blocked.status_code == 403
    assert blocked.get_json()["code"] == "password_change_required"

    # 改密本身放行，且成功后标记清除、业务恢复
    changed = client.post(
        "/api/password",
        json={"old_password": "password123", "new_password": "StrongPass123"},
    )
    assert changed.status_code == 200, changed.get_json()
    assert client.get("/api/me").get_json()["data"]["must_change_password"] is False
    assert client.get("/api/bookings").status_code == 200
    row = conn.execute(
        'SELECT must_change_password FROM "user" WHERE student_no = ?', ("2021001",)
    ).fetchone()
    assert row["must_change_password"] == 0


def test_flagged_admin_is_blocked_from_admin_endpoints(client, conn):
    auth_svc.register(
        conn,
        "admin1",
        "管理员",
        "password123",
        role="admin",
        must_change_password=True,
    )
    assert (
        client.post(
            "/api/login", json={"student_no": "admin1", "password": "password123"}
        ).status_code
        == 200
    )

    blocked = client.get("/api/admin/settings")
    assert blocked.status_code == 403
    assert blocked.get_json()["code"] == "password_change_required"

    assert (
        client.post(
            "/api/password",
            json={"old_password": "password123", "new_password": "StrongPass123"},
        ).status_code
        == 200
    )
    assert client.get("/api/admin/settings").status_code == 200


def test_register_payload_exposes_flag(client):
    data = _register(client, "2021001")
    assert data["must_change_password"] is False


def test_legacy_default_admin_is_auto_flagged(app, conn):
    auth_svc.register(conn, "admin1", "管理员", "admin12345", role="admin")
    auth_svc.register(conn, "admin2", "另一个", "StrongPass123", role="admin")
    auth_svc.register(conn, "2021001", "学生", "admin12345")

    assert auth_svc.flag_legacy_default_admins(conn) == 1
    rows = conn.execute(
        'SELECT student_no, must_change_password FROM "user" ORDER BY student_no'
    ).fetchall()
    by_no = {row["student_no"]: row["must_change_password"] for row in rows}
    assert by_no == {"2021001": 0, "admin1": 1, "admin2": 0}
    # 再跑一次不会重复改，也不会把已改过的管理员重新标记
    assert auth_svc.flag_legacy_default_admins(conn) == 0


def test_flag_legacy_admins_with_no_admin(conn):
    auth_svc.register(conn, "2021001", "学生", "password123")
    assert auth_svc.flag_legacy_default_admins(conn) == 0


def test_init_db_flags_legacy_admin_on_restart(tmp_path):
    """老库重启后自动补标记，不需要管理员手动迁移数据库。"""
    path = str(tmp_path / "legacy.sqlite3")
    init_db(path)
    conn = connect(path)
    auth_svc.register(conn, "admin1", "管理员", "admin12345", role="admin")
    conn.close()

    init_db(path)
    conn = connect(path)
    row = conn.execute(
        'SELECT must_change_password FROM "user" WHERE student_no = ?', ("admin1",)
    ).fetchone()
    assert row["must_change_password"] == 1
    conn.close()


def test_legacy_default_password_cannot_be_reused(conn):
    user = auth_svc.register(conn, "2021001", "张三", "oldpassword1")
    with pytest.raises(AuthError) as exc:
        auth_svc.change_password(conn, user.id, "oldpassword1", "admin12345")
    assert exc.value.code == "weak_password"


# ---------------------------------------------------------------------------
# 登录节流：IP 维度
# ---------------------------------------------------------------------------


def test_ip_dimension_blocks_after_threshold(conn):
    user = auth_svc.register(conn, "2021001", "张三", "password123")
    now = local_now()
    # 20 次失败来自同一个 IP，但学号各不相同 —— 学号维度每次都只有 1 次，
    # 只有 IP 维度能挡住这种「换学号爆破」。
    for i in range(MAX_FAILED_ATTEMPTS_PER_IP):
        auth_svc._record_failure(conn, f"9{i:06d}", now, "10.0.0.1")

    with pytest.raises(AuthError) as exc:
        auth_svc.authenticate(conn, user.student_no, "password123", now=now, ip="10.0.0.1")
    assert exc.value.code == "too_many_attempts"
    assert "此 IP" in exc.value.message

    # 换一个 IP 立刻恢复；同一学号在同一 IP 上撞到阈值也不能绕过
    ok = auth_svc.authenticate(conn, user.student_no, "password123", now=now, ip="10.0.0.2")
    assert ok.student_no == "2021001"


def test_ip_dimension_below_threshold_allows_login(conn):
    user = auth_svc.register(conn, "2021001", "张三", "password123")
    now = local_now()
    for i in range(MAX_FAILED_ATTEMPTS_PER_IP - 1):
        auth_svc._record_failure(conn, f"9{i:06d}", now, "10.0.0.1")
    ok = auth_svc.authenticate(conn, user.student_no, "password123", now=now, ip="10.0.0.1")
    assert ok.id == user.id


def test_student_dimension_still_blocks(conn):
    user = auth_svc.register(conn, "2021001", "张三", "password123")
    now = local_now()
    for _ in range(5):
        auth_svc._record_failure(conn, user.student_no, now, "10.0.0.1")
    with pytest.raises(AuthError) as exc:
        auth_svc.authenticate(conn, user.student_no, "password123", now=now, ip="10.0.0.2")
    assert exc.value.code == "too_many_attempts"
    assert "此 IP" not in exc.value.message


def test_ip_failures_outside_window_are_ignored(conn):
    user = auth_svc.register(conn, "2021001", "张三", "password123")
    now = local_now()
    stale = now - timedelta(minutes=16)
    for i in range(MAX_FAILED_ATTEMPTS_PER_IP):
        auth_svc._record_failure(conn, f"9{i:06d}", stale, "10.0.0.1")
    ok = auth_svc.authenticate(conn, user.student_no, "password123", now=now, ip="10.0.0.1")
    assert ok.id == user.id


def test_failed_login_records_source_ip(client, conn):
    _register(client, "2021001")
    resp = client.post(
        "/api/login",
        json={"student_no": "2021001", "password": "wrong-password"},
        environ_base={"REMOTE_ADDR": "10.0.0.7"},
    )
    assert resp.status_code == 401
    row = conn.execute("SELECT student_no, ip FROM login_attempt").fetchone()
    assert row["student_no"] == "2021001"
    assert row["ip"] == "10.0.0.7"


def test_successful_login_does_not_reset_ip_counter(client, conn):
    """成功只清该学号；同 IP 下其他学号的失败记录不能被一次成功洗掉。"""
    _register(client, "2021001")
    conn.execute(
        "INSERT INTO login_attempt (student_no, ip, at) VALUES (?, ?, ?)",
        ("999999", "10.0.0.7", local_now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    resp = client.post(
        "/api/login",
        json={"student_no": "2021001", "password": "password123"},
        environ_base={"REMOTE_ADDR": "10.0.0.7"},
    )
    assert resp.status_code == 200
    rows = conn.execute("SELECT ip FROM login_attempt").fetchall()
    assert [row["ip"] for row in rows] == ["10.0.0.7"]


def test_client_ip_default_ignores_forwarded_header(app):
    with app.test_request_context(
        headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
    ):
        assert _client_ip() == "10.0.0.1"


def test_client_ip_trusts_forwarded_header_only_when_opted_in(app, monkeypatch):
    monkeypatch.setenv("BOOKING_TRUST_X_FORWARDED_FOR", "1")
    with app.test_request_context(
        headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
    ):
        # 追加式代理把真实对端放在最右端；最左侧可被客户端伪造。
        assert _client_ip() == "5.6.7.8"


def test_client_ip_falls_back_when_forwarded_header_empty(app, monkeypatch):
    monkeypatch.setenv("BOOKING_TRUST_X_FORWARDED_FOR", "1")
    with app.test_request_context(
        headers={"X-Forwarded-For": "1.2.3.4,  "},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
    ):
        assert _client_ip() == "10.0.0.1"


# ---------------------------------------------------------------------------
# 审计修复回归：输入类型 / 抢占 admin / 改密节流 / 并发登录 / cookie Secure
# ---------------------------------------------------------------------------


def test_register_cannot_squat_admin_student_no(client, conn):
    """公开注册不能抢走 seed 固定使用的 admin 学号。"""
    resp = client.post(
        "/api/register",
        json={"student_no": "admin", "name": "抢注", "password": "password123"},
    )
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "student_no_taken"
    # 大小写变体同样保留
    resp = client.post(
        "/api/register",
        json={"student_no": "Admin", "name": "抢注", "password": "password123"},
    )
    assert resp.status_code == 409
    # 管理员角色的 admin 仍然可以创建（seed 走服务层）
    admin = auth_svc.register(conn, "admin", "管理员", "password123", role="admin")
    assert admin.role == "admin"


def test_non_object_json_body_returns_4xx_not_500(client):
    """JSON 数组/数字不能让接口抛 AttributeError 变 500。"""
    resp = client.post("/api/login", json=[1, 2])
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "bad_credentials"
    resp = client.post("/api/register", json=["not", "an", "object"])
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "bad_student_no"


def test_non_string_auth_fields_return_4xx_not_500(client):
    """数字/数组类型的字段按空字符串处理，走字段校验而不是 500。"""
    resp = client.post("/api/login", json={"student_no": 123, "password": 456})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "bad_credentials"

    resp = client.post(
        "/api/register",
        json={"student_no": 123, "name": 456, "password": 789},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "bad_student_no"

    resp = client.post(
        "/api/register",
        json={"student_no": "2021400", "name": 456, "password": "password123"},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "bad_name"

    resp = client.post(
        "/api/register",
        json={"student_no": "2021401", "name": "正常", "password": 12345678},
    )
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "weak_password"


def test_change_password_non_string_fields_return_400(client):
    _register(client, "2021402")
    resp = client.post("/api/password", json={"old_password": 123, "new_password": 456})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "old_password_wrong"


def test_change_password_throttled_after_repeated_wrong_old(client, conn):
    """拿到会话后也不能无限次试原密码。"""
    _register(client, "2021300")
    for _ in range(MAX_FAILED_ATTEMPTS - 1):
        resp = client.post(
            "/api/password",
            json={"old_password": "wrongpass", "new_password": "newpassword456"},
        )
        assert resp.status_code == 400
        assert resp.get_json()["code"] == "old_password_wrong"
    fifth = client.post(
        "/api/password",
        json={"old_password": "wrongpass", "new_password": "newpassword456"},
    )
    assert fifth.status_code == 429
    assert fifth.get_json()["code"] == "too_many_attempts"
    locked = client.post(
        "/api/password",
        json={"old_password": "password123", "new_password": "newpassword456"},
    )
    assert locked.status_code == 429
    assert locked.get_json()["code"] == "too_many_attempts"


def test_change_password_rejects_concurrent_update(tmp_path, monkeypatch):
    """读-校验-写之间被另一个请求抢先改密时，不能覆盖 token_version。"""
    path = str(tmp_path / "race.sqlite3")
    init_db(path)
    conn = connect(path)
    try:
        user = auth_svc.register(conn, "2021301", "张三", "password123")
        real_hash = auth_svc.generate_password_hash
        raced = False

        def racing_hash(password: str) -> str:
            nonlocal raced
            if not raced:
                raced = True
                other = sqlite3.connect(path)
                try:
                    other.execute(
                        'UPDATE "user" SET password_hash = ?, '
                        "token_version = token_version + 1 WHERE id = ?",
                        (real_hash("concurrent-pass"), user.id),
                    )
                    other.commit()
                finally:
                    other.close()
            return real_hash(password)

        monkeypatch.setattr(auth_svc, "generate_password_hash", racing_hash)
        with pytest.raises(AuthError) as exc:
            auth_svc.change_password(conn, user.id, "password123", "newpassword456")
        assert exc.value.code == "old_password_wrong"
        row = conn.execute('SELECT token_version FROM "user" WHERE id = ?', (user.id,)).fetchone()
        assert row["token_version"] == 1
    finally:
        conn.close()


def test_concurrent_wrong_logins_cannot_exceed_threshold(tmp_path):
    """并发打同一个学号时，阈值必须仍然封顶在 MAX_FAILED_ATTEMPTS。"""
    path = str(tmp_path / "attempts.sqlite3")
    init_db(path)
    setup = connect(path)
    try:
        auth_svc.register(setup, "2021302", "李四", "password123")
    finally:
        setup.close()

    barrier = threading.Barrier(8)
    errors: list[Exception] = []

    def worker() -> None:
        conn = connect(path)
        try:
            barrier.wait()
            auth_svc.authenticate(conn, "2021302", "wrongpass")
        except AuthError as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(errors) == 8
    assert any(exc.code == "too_many_attempts" for exc in errors)
    check = connect(path)
    try:
        count = check.execute(
            "SELECT COUNT(*) FROM login_attempt WHERE student_no = ?", ("2021302",)
        ).fetchone()[0]
        assert count == MAX_FAILED_ATTEMPTS
    finally:
        check.close()


def _clear_cookie_env(monkeypatch):
    monkeypatch.delenv("BOOKING_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.setenv("BOOKING_SECRET", "cookie-test-secret")


def test_cookie_secure_defaults_on_in_production(monkeypatch):
    _clear_cookie_env(monkeypatch)
    app = create_app({"AUTO_INIT_DB": False})
    assert app.config["SESSION_COOKIE_SECURE"] is True


def test_cookie_secure_defaults_off_in_testing(monkeypatch):
    _clear_cookie_env(monkeypatch)
    app = create_app({"TESTING": True, "AUTO_INIT_DB": False})
    assert app.config["SESSION_COOKIE_SECURE"] is False


def test_cookie_secure_env_and_explicit_config_override(monkeypatch):
    _clear_cookie_env(monkeypatch)
    monkeypatch.setenv("BOOKING_COOKIE_SECURE", "0")
    app = create_app({"AUTO_INIT_DB": False})
    assert app.config["SESSION_COOKIE_SECURE"] is False

    monkeypatch.setenv("BOOKING_COOKIE_SECURE", "0")
    app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": True, "AUTO_INIT_DB": False})
    assert app.config["SESSION_COOKIE_SECURE"] is True
