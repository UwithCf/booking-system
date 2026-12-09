"""WSGI 入口测试（`app/wsgi.py`）。

为什么需要这个文件
------------------
`app/wsgi.py` 是部署到 PythonAnywhere 时**唯一**被加载的模块，但它是全仓
唯一长期 0% 覆盖的文件——因为本地测试全都走 Flask 的 `test_client()`，
从没真正用 WSGI 加载过它。

这正是最危险的盲区：本地 147 个测试全绿，上线后 WSGI 那一行 import 炸了，
整个网站 502。容易炸的点都在这个文件里：
  * 它靠 `sys.path.insert` 让 `import app` 生效（PythonAnywhere 的 cwd
    不是项目根）；
  * 它必须在模块顶层就 `create_app()`；
  * 它同时暴露 `application` 和 `app` 两个名字（两种框架约定）。

这里用一个真实的 `wsgiref` 服务器把应用跑起来发几个请求，而不是只
`assert application is not None`——后者连「app 根本启动不了」都测不出来。
`wsgiref` 和 PythonAnywhere 用的 uWSGI 同为 WSGI 接口，能不能跑通是一回事。
"""

from __future__ import annotations

import importlib.util
import runpy
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from wsgiref.simple_server import make_server

import flask
import pytest


@pytest.fixture()
def wsgi_module(tmp_path, monkeypatch):
    """在受控环境下加载 `app/wsgi.py`，用完把它从模块表里摘掉。

    必须控制环境变量：`app/wsgi.py` 在 import 时就 `create_app()`，而
    `create_app()` 会读 `BOOKING_DB`——不拦截的话它会在仓库里生成一个
    `instance/booking.sqlite3`，把本地工作区弄脏。

    还要先把项目根从 `sys.path` 里摘掉，模拟「cwd 不是项目根」的部署环境，
    否则 `conftest.py` 早就插好了根目录，模块里那句
    `if str(_ROOT) not in sys.path` 永远走不到插入分支，也就测不到它。

    注意加载方式：不能用 `importlib.import_module("app.wsgi")`。摘掉项目根之后
    `app` 包本身就导不进来，会 `ModuleNotFoundError`——而模块体内的插入动作
    发生在导入**之后**，指望它救这次导入是自相矛盾的。改用
    `spec_from_file_location` 按文件路径加载，导入这一步不经过 `sys.path`，
    于是模块体里的 `sys.path.insert` 才有机会执行，第 21 行才被真正覆盖。
    """
    db = tmp_path / "wsgi.sqlite3"
    monkeypatch.setenv("BOOKING_DB", str(db))
    monkeypatch.setenv("BOOKING_SECRET", "wsgi-test-secret-" + "x" * 32)
    monkeypatch.delenv("BOOKING_COOKIE_SECURE", raising=False)
    monkeypatch.delenv("BOOKING_CORS", raising=False)

    root = Path(__file__).resolve().parent.parent
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in ("", str(root))])

    name = "_wsgi_entry_under_test"
    spec = importlib.util.spec_from_file_location(name, root / "app" / "wsgi.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        yield module, db
    finally:
        sys.modules.pop(name, None)


def test_wsgi_module_exposes_both_names(wsgi_module):
    """`application`（WSGI 标准名）和 `app`（Flask 常见约定）都要有。

    PythonAnywhere 的 WSGI 配置模板默认找 `application`，但不少人写
    `from app import app`。两个都暴露，粘哪段配置都不会因为名字不对而
    白屏——这种兼容成本是零，收益是少一类求助。
    """
    module, _ = wsgi_module

    assert module.application is not None
    assert module.app is module.application


def test_wsgi_application_is_a_real_flask_app(wsgi_module):
    """顶层就完成 `create_app()`，而不是留一个待调用的工厂函数。

    WSGI 服务器只会拿 `application` 当可调用对象直接用，不会替我们调用
    工厂；如果这里是个函数而不是 Flask 实例，上线后请求会以
    `TypeError: 'function' object is not callable` 之外的怪方式失败。
    """
    module, db = wsgi_module

    assert module.application.__class__.__name__ == "Flask"
    assert callable(module.application)
    # 建库发生在 create_app() 里，说明初始化确实跑了而不只是构造了对象
    assert db.exists()
    assert module.application.config["DATABASE"] == str(db)


def test_wsgi_adds_project_root_to_sys_path(wsgi_module):
    """`sys.path` 里必须有项目根，否则 `import app` 在部署环境下会失败。

    PythonAnywhere 的 WSGI 文件由平台自己的进程加载，工作目录不保证是
    项目根。夹具已经先把项目根摘掉了，所以这里断言的是「那条防线真的
    补回来了」，而不是「本来就恰好在里面」。
    """
    module, _ = wsgi_module

    root = str(module._ROOT)
    assert root in sys.path
    # 应该指向项目根（包含 app/ 的那一层），不是 app/ 自己
    assert (module._ROOT / "app").is_dir()


def test_wsgi_does_not_duplicate_sys_path_entry(tmp_path, monkeypatch):
    """项目根已经在 `sys.path` 里时，不能再插一遍。

    重复插入会让 `sys.path` 越滚越长（每次 reload 加一条），而且遮住
    「顺序已经正确」这个事实，排查导入问题时更难看清。这里预先放好
    项目根，再加载模块，断言条数没变。
    """
    db = tmp_path / "wsgi2.sqlite3"
    monkeypatch.setenv("BOOKING_DB", str(db))
    monkeypatch.setenv("BOOKING_SECRET", "wsgi-test-secret-" + "x" * 32)

    root = str(Path(__file__).resolve().parent.parent)
    before = list(sys.path)
    if root not in before:
        monkeypatch.setattr(sys, "path", [root, *before])
        before = list(sys.path)
    expected = before.count(root)

    name = "_wsgi_entry_under_test_dup"
    spec = importlib.util.spec_from_file_location(name, Path(root) / "app" / "wsgi.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        assert sys.path == before, "项目根已在 sys.path 里，不应重复插入"
        assert sys.path.count(root) == expected
    finally:
        sys.modules.pop(name, None)


def test_wsgi_main_block_runs_development_server(tmp_path, monkeypatch):
    """`python -m app.wsgi` 这条本地调试入口不能是坏的。

    它不在部署路径上，但文档里写了「本地调试可直接跑」，如果端口读法
    写错，用户照着敲一次就卡住。这里把 `Flask.run` 整个类的方法拦掉，
    只记录参数，不真启动服务器。

    为什么拦类而不是拦实例：模块以 `__main__` 身份加载时会重新执行顶层
    的 `application = create_app()`，那是一个**新**的 Flask 对象，事先
    在旧对象上打补丁根本拦不住——第一版就是这么写的，结果真拉起了一个
    debug 服务器（开着自动重载，反复 fork）把测试挂死了。
    """
    db = tmp_path / "wsgi3.sqlite3"
    monkeypatch.setenv("BOOKING_DB", str(db))
    monkeypatch.setenv("BOOKING_SECRET", "wsgi-test-secret-" + "x" * 32)
    monkeypatch.setenv("PORT", "5099")

    calls: list[dict] = []
    monkeypatch.setattr(flask.Flask, "run", lambda self, **kw: calls.append(kw))

    root = Path(__file__).resolve().parent.parent
    # runpy 以 `__main__` 身份执行整份文件，就是 `python -m app.wsgi` 干的事。
    runpy.run_path(str(root / "app" / "wsgi.py"), run_name="__main__")

    assert calls == [{"host": "127.0.0.1", "port": 5099, "debug": True}]


def test_wsgi_serves_requests_through_real_wsgi_server(wsgi_module):
    """用真正的 WSGI 服务器跑几个请求，证明换掉 Flask 开发服务器也能活。

    只断言「对象非空」是不够的：开发服务器能跑不代表 WSGI 层能跑。
    这里让 `wsgiref.simple_server` 加载同一个 `application`，实际发
    HTTP 请求看响应——这就是 PythonAnywhere 上 uWSGI 干的事。
    """
    module, _ = wsgi_module
    server = make_server("127.0.0.1", 0, module.application)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.1)

    def request(path: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:  # 4xx 也要能拿到状态码
            return exc.code, exc.read()

    try:
        status, body = request("/health")
        assert status == 200
        assert b'"ok"' in body

        status, body = request("/api/rooms")
        assert status == 200
        assert b'"ok"' in body

        # 走一遍 404：证明异常处理路径在 WSGI 下也正常，不会 502
        status, _ = request("/api/definitely-not-a-route")
        assert status == 404
    finally:
        server.shutdown()
        thread.join(timeout=5)
