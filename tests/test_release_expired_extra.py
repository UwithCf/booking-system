"""scripts/release_expired.py 的数据库路径与 schema 校验测试。

脚本属于运维工具，不在 app 覆盖率分母内；这里的测试只保证新行为稳定：
- `--db` 参数优先于 `BOOKING_DB` 环境变量；
- 数据库文件不存在时明确报错并非零退出，不自动创建空库；
- 数据库存在但缺少必要表时同样拒绝运行，不往空库里写任何东西。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_script():
    path = ROOT / "scripts" / "release_expired.py"
    spec = importlib.util.spec_from_file_location("release_expired_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_db(tmp_path: Path) -> Path:
    from app.db import init_db

    db_path = tmp_path / "booking.sqlite3"
    init_db(db_path)
    return db_path


def test_db_flag_runs_on_initialized_db(tmp_path, capsys):
    script = _load_script()
    db_path = _make_db(tmp_path)

    assert script.main(["--db", str(db_path)]) == 0
    output = capsys.readouterr().out
    assert "已释放" in output and "已清理" in output


def test_missing_db_is_refused_without_creating_file(tmp_path, capsys):
    script = _load_script()
    db_path = tmp_path / "no-such-dir" / "booking.sqlite3"

    assert script.main(["--db", str(db_path)]) != 0
    assert not db_path.exists()
    assert not db_path.parent.exists()
    assert "不存在" in capsys.readouterr().err


def test_env_var_used_when_db_flag_absent(tmp_path, monkeypatch):
    script = _load_script()
    db_path = _make_db(tmp_path)
    monkeypatch.setenv("BOOKING_DB", str(db_path))

    assert script.main([]) == 0


def test_missing_env_db_is_refused_without_creating_file(tmp_path, monkeypatch, capsys):
    script = _load_script()
    db_path = tmp_path / "missing.sqlite3"
    monkeypatch.setenv("BOOKING_DB", str(db_path))

    assert script.main([]) != 0
    assert not db_path.exists()
    assert "不存在" in capsys.readouterr().err


def test_db_flag_overrides_env(tmp_path, monkeypatch):
    script = _load_script()
    good_db = _make_db(tmp_path)
    missing_db = tmp_path / "env-missing.sqlite3"
    monkeypatch.setenv("BOOKING_DB", str(missing_db))

    assert script.main(["--db", str(good_db)]) == 0
    assert not missing_db.exists()


def test_existing_db_without_tables_is_refused(tmp_path, capsys):
    script = _load_script()
    db_path = tmp_path / "empty.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE unrelated (id INTEGER)")
    conn.commit()
    conn.close()

    assert script.main(["--db", str(db_path)]) != 0
    err = capsys.readouterr().err
    assert "缺少必要的表" in err
    assert "booking" in err and "login_attempt" in err

    # 不能顺手把缺的表建出来：空库仍然只有无关表。
    conn = sqlite3.connect(db_path)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert tables == {"unrelated"}


def test_non_sqlite_file_is_refused(tmp_path, capsys):
    script = _load_script()
    db_path = tmp_path / "not-a-db.sqlite3"
    db_path.write_text("这不是 sqlite 数据库", encoding="utf-8")

    assert script.main(["--db", str(db_path)]) != 0
    assert "无法读取数据库" in capsys.readouterr().err


def test_directory_path_is_refused(tmp_path, capsys):
    script = _load_script()

    assert script.main(["--db", str(tmp_path)]) != 0
    assert "不是文件" in capsys.readouterr().err
