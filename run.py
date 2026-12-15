"""本地开发服务器入口：python run.py"""

from __future__ import annotations

import os

from app import create_app


def main() -> None:
    # 仓库自带的开发入口。显式标记为开发环境，工厂才允许使用临时随机
    # SECRET_KEY；生产请走 app/wsgi.py 并设置 BOOKING_SECRET。
    #
    # 放在 main() 里而不是模块顶层：import run 不应该改写进程环境，
    # 否则同进程里后续测试会意外继承 FLASK_ENV=development。
    os.environ.setdefault("FLASK_ENV", "development")
    app = create_app()

    # 云平台会注入 PORT；本地默认 5000
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port, debug=os.environ.get("FLASK_DEBUG") == "1")


if __name__ == "__main__":
    main()
