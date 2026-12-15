"""tools/ 下运维工具（pa_check / mutation_check / load_test）的轻量测试。

这些工具不进 app 覆盖率分母，测试只锁住本次修复依赖的行为：
- load_test 的批次号/学号跨进程唯一且符合学号长度约束，409 能识别为重试；
- pa_check 的自检账号确定性，真实探测 http→https 跳转，只读模式不注册；
- mutation_check 只在临时副本里变异，不修改工作区源码，并能区分有效/无效测试。
"""

from __future__ import annotations

import importlib.util
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_tool(name: str):
    path = ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"tool_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- load_test


def test_run_id_is_unique_and_fixed_width():
    load_test = _load_tool("load_test")
    ids = {load_test.make_run_id(8) for _ in range(200)}
    assert len(ids) == 200
    assert all(re.fullmatch(r"[0-9a-z]{8}", rid) for rid in ids)

    # 同样的输入（同一毫秒、同进程、同随机片段）→ 同样的批次号。
    a = load_test.make_run_id(8, now_ns=1_000_000_000, pid=1234, rand=7)
    b = load_test.make_run_id(8, now_ns=1_000_000_000, pid=1234, rand=7)
    assert a == b
    # 同毫秒不同进程 → 不同批次号（旧实现只精确到秒，必然相撞）。
    c = load_test.make_run_id(8, now_ns=1_000_000_000, pid=1235, rand=7)
    assert c != a
    # 同进程下一毫秒 → 不同批次号。
    d = load_test.make_run_id(8, now_ns=1_001_000_000, pid=1234, rand=7)
    assert d != a


def test_run_id_and_index_width_respect_student_no_limit():
    load_test = _load_tool("load_test")
    assert load_test.index_width(1) == 2
    assert load_test.index_width(36) == 2
    assert load_test.index_width(37) == 2
    assert load_test.index_width(1296) == 2
    assert load_test.index_width(1297) == 3

    for workers in (1, 50, 500, 1296, 5000):
        idx_width = load_test.index_width(workers)
        rid_width = load_test.run_id_width(workers)
        run_id = load_test.make_run_id(rid_width)
        assert len(run_id) == rid_width
        numbers = [load_test.student_no_for(run_id, i, idx_width) for i in range(min(workers, 20))]
        for no in numbers:
            assert 4 <= len(no) <= 12
            assert re.fullmatch(r"[0-9a-z]+", no)
            assert no != "admin"
        assert len(set(numbers)) == len(numbers)

    with pytest.raises(ValueError):
        load_test.run_id_width(36**9)
    with pytest.raises(ValueError):
        load_test.index_width(0)
    with pytest.raises(ValueError):
        load_test.make_run_id(3)
    with pytest.raises(ValueError):
        load_test._base36(36**3, 3)


def test_make_user_treats_409_as_collision(monkeypatch):
    load_test = _load_tool("load_test")
    monkeypatch.setattr(load_test, "request", lambda *a, **k: (409, {"error": "dup"}))
    with pytest.raises(load_test.RunIdCollision):
        load_test.make_user("http://x", 0, "abcd1234", 2)


def test_make_user_registers_other_errors_raise(monkeypatch):
    load_test = _load_tool("load_test")
    monkeypatch.setattr(load_test, "request", lambda *a, **k: (500, {"error": "boom"}))
    with pytest.raises(RuntimeError):
        load_test.make_user("http://x", 0, "abcd1234", 2)


# ------------------------------------------------------------------ pa_check


def test_self_check_student_no_is_deterministic():
    pa_check = _load_tool("pa_check")
    a = pa_check.self_check_student_no("https://Example.pythonanywhere.com")
    b = pa_check.self_check_student_no("https://example.pythonanywhere.com/")
    assert a == b
    assert re.fullmatch(r"2024\d{6}", a)
    assert pa_check.self_check_student_no("https://other.example") != a


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, path, payload=None):
        self.calls.append((path, payload))
        return self.responses.pop(0)


def test_account_login_existing_account_never_registers():
    pa_check = _load_tool("pa_check")
    client = _FakeClient([(200, {"data": {"name": "部署自检"}})])
    result = pa_check.account_login_or_register(client, "2024123456", "pw")
    assert result["ok"] and result["action"] == "logged_in"
    assert [p for p, _ in client.calls] == ["/api/login"]


def test_account_registers_only_when_login_401():
    pa_check = _load_tool("pa_check")
    client = _FakeClient([(401, {"error": "bad"}), (201, {"data": {}})])
    result = pa_check.account_login_or_register(client, "2024123456", "pw")
    assert result["ok"] and result["action"] == "registered"
    assert [p for p, _ in client.calls] == ["/api/login", "/api/register"]


def test_account_read_only_never_registers():
    pa_check = _load_tool("pa_check")
    client = _FakeClient([(401, {"error": "bad"})])
    result = pa_check.account_login_or_register(client, "2024123456", "pw", read_only=True)
    assert not result["ok"] and result["action"] == "read_only_login_failed"
    assert [p for p, _ in client.calls] == ["/api/login"]


def test_account_throttled_login_reports_without_registering():
    pa_check = _load_tool("pa_check")
    client = _FakeClient([(429, {"error": "rate"})])
    result = pa_check.account_login_or_register(client, "2024123456", "pw")
    assert not result["ok"] and result["action"] == "login_failed"
    assert [p for p, _ in client.calls] == ["/api/login"]


def test_derive_http_base():
    pa_check = _load_tool("pa_check")
    assert pa_check._derive_http_base("https://a.example/") == "http://a.example"
    assert pa_check._derive_http_base("http://a.example") == "http://a.example"
    assert pa_check._derive_http_base("ftp://a.example") is None


class _RedirectHandler(BaseHTTPRequestHandler):
    status = 302
    location = "https://secure.example/"

    def do_GET(self):
        self.send_response(self.status)
        self.send_header("Location", self.location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_probe_https_redirect_accepts_302_to_https():
    pa_check = _load_tool("pa_check")
    handler = type("H", (_RedirectHandler,), {"status": 302})
    server = _serve(handler)
    try:
        base = f"https://127.0.0.1:{server.server_address[1]}"
        ok, detail = pa_check.probe_https_redirect(base, timeout=5.0)
    finally:
        server.shutdown()
        server.server_close()
    assert ok and "302" in detail and "https://" in detail


def test_probe_https_redirect_rejects_200_and_bad_location():
    pa_check = _load_tool("pa_check")
    handler_200 = type("H", (_RedirectHandler,), {"status": 200})
    server = _serve(handler_200)
    try:
        base = f"https://127.0.0.1:{server.server_address[1]}"
        ok, detail = pa_check.probe_https_redirect(base, timeout=5.0)
    finally:
        server.shutdown()
        server.server_close()
    assert not ok and "301/302" in detail

    handler_bad = type("H", (_RedirectHandler,), {"status": 301, "location": "/login"})
    server = _serve(handler_bad)
    try:
        base = f"https://127.0.0.1:{server.server_address[1]}"
        ok, detail = pa_check.probe_https_redirect(base, timeout=5.0)
    finally:
        server.shutdown()
        server.server_close()
    assert not ok and "Location" in detail


def test_probe_https_redirect_fails_when_unreachable():
    pa_check = _load_tool("pa_check")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    ok, detail = pa_check.probe_https_redirect(f"https://127.0.0.1:{port}", timeout=1.0)
    assert not ok and "失败" in detail


def test_main_read_only_offline_reports_failures_not_traceback(capsys):
    pa_check = _load_tool("pa_check")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    code = pa_check.main(["--base", f"https://127.0.0.1:{port}", "--read-only"])
    out = capsys.readouterr().out
    assert code == 1
    assert "Traceback" not in out
    assert "[SKIP]" in out
    assert "通过 0 项" in out and "跳过" in out


# ------------------------------------------------------------ mutation_check


_BOOKING_BLOCK = '''        cur = conn.execute(
            """
            UPDATE slot
               SET booked_count = booked_count + 1
             WHERE id = ?
               AND closed = 0
               AND booked_count < (SELECT capacity FROM room WHERE id = slot.room_id)
            """,
            (slot["id"],),
        )
        if cur.rowcount == 0:'''

_DB_BLOCK = '    conn.execute("BEGIN IMMEDIATE")'


def _fake_project(tmp_path: Path, test_body: str) -> Path:
    project = tmp_path / "proj"
    (project / "app" / "services").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "app" / "services" / "booking.py").write_text(
        "# 伪 booking\n\ndef f():\n" + _BOOKING_BLOCK + "\n        pass\n",
        encoding="utf-8",
    )
    (project / "app" / "db.py").write_text(
        "# 伪 db\n\ndef connect():\n" + _DB_BLOCK + "\n",
        encoding="utf-8",
    )
    (project / "tests" / "test_concurrency.py").write_text(test_body, encoding="utf-8")
    return project


_PASS_ON_CORRECT_TEST = """
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_only_passes_against_correct_source():
    booking = (ROOT / "app" / "services" / "booking.py").read_text(encoding="utf-8")
    db = (ROOT / "app" / "db.py").read_text(encoding="utf-8")
    assert "BEGIN IMMEDIATE" in db
    assert "AND booked_count <" in booking
    assert "BEGIN" not in db.replace("BEGIN IMMEDIATE", "")
"""


def _patch_temp(mutation_check, tmp_path):
    counter = iter(range(1000))
    base = tmp_path / "mtmp"
    base.mkdir(exist_ok=True)

    def mkdtemp(prefix=""):
        path = base / f"{prefix}{next(counter)}"
        path.mkdir(parents=True)
        return str(path)

    mutation_check.tempfile = SimpleNamespace(mkdtemp=mkdtemp)
    return base


def test_mutation_check_mutates_only_temp_copy(tmp_path):
    mutation_check = _load_tool("mutation_check")
    project = _fake_project(tmp_path, _PASS_ON_CORRECT_TEST)
    booking = project / "app" / "services" / "booking.py"
    db = project / "app" / "db.py"
    before = (booking.read_bytes(), db.read_bytes())
    temp_base = _patch_temp(mutation_check, tmp_path)

    code = mutation_check.main(project_root=project)

    # 测试只在原源码上通过、在变异副本上失败 → 脚本判定测试有效（返回 0）。
    assert code == 0
    # 工作区受控文件一个字节都不能变。
    assert (booking.read_bytes(), db.read_bytes()) == before
    # 临时副本已清理。
    assert list(temp_base.iterdir()) == []


def test_mutation_check_flags_useless_test(tmp_path):
    mutation_check = _load_tool("mutation_check")
    project = _fake_project(tmp_path, "def test_always_green():\n    assert True\n")
    booking = project / "app" / "services" / "booking.py"
    before = booking.read_bytes()
    _patch_temp(mutation_check, tmp_path)

    code = mutation_check.main(project_root=project)

    assert code == 1
    assert booking.read_bytes() == before


def test_mutation_check_missing_marker_returns_error(tmp_path):
    mutation_check = _load_tool("mutation_check")
    project = _fake_project(tmp_path, "def test_always_green():\n    assert True\n")
    booking = project / "app" / "services" / "booking.py"
    booking.write_text("# 没有目标代码块\n", encoding="utf-8")
    before = booking.read_bytes()
    _patch_temp(mutation_check, tmp_path)

    code = mutation_check.main(project_root=project)

    assert code == 2
    assert booking.read_bytes() == before


def test_run_tests_reports_no_tests(tmp_path):
    mutation_check = _load_tool("mutation_check")
    project = _fake_project(tmp_path, "def test_always_green():\n    assert True\n")
    (project / "tests" / "test_concurrency.py").unlink()
    code, output = mutation_check.run_tests(project)
    assert code != 0
    assert mutation_check.check_no_tests(output)
