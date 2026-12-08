"""PythonAnywhere / 通用 WSGI 入口。

PythonAnywhere 的 WSGI 配置里写：

    from app.wsgi import application

注意：模块名不能叫 `wsgi.py` 放在根目录又被 `app` 包同名遮蔽，
所以显式放在 `app/wsgi.py` 并从包内导入，避免歧义。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 让 `import app` 在 WSGI 加载时也能找到项目根（PythonAnywhere 上
# working dir 不一定是项目根）。
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import create_app  # noqa: E402  (必须在 sys.path 调整之后)

application = create_app()

# Flask 的 `app` 变量名是另一种常见约定，一并暴露
app = application


if __name__ == "__main__":
    # 本地调试用，生产请用 WSGI 服务器
    port = int(os.environ.get("PORT", "5000"))
    application.run(host="127.0.0.1", port=port, debug=True)
