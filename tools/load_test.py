"""真实 HTTP 并发压测。

与 pytest 里的并发测试不同：这里打的是**真实跑起来的服务器**，
走 TCP、真实 cookie、真实 WSGI，比 test_client 更接近生产。

用法：
    python tools/load_test.py                     # 默认压 http://127.0.0.1:5000
    python tools/load_test.py --base http://...   # 指定地址
    python tools/load_test.py --workers 50 --rooms 5

依赖：只用标准库（urllib），不引入 requests。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta


def request(method: str, url: str, body: dict | None = None, cookie: str = "") -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw or "{}")
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}
    except Exception as exc:  # 连接失败等
        return 0, {"error": str(exc)}


def make_user(base: str, idx: int) -> tuple[str, float]:
    """注册一个用户并返回其 cookie。"""
    start = time.perf_counter()
    status, payload = request(
        "POST",
        f"{base}/api/register",
        {"student_no": f"lt{idx:06d}", "name": f"压测{idx}", "password": "password123"},
    )
    elapsed = time.perf_counter() - start
    if status not in (200, 201):
        raise RuntimeError(f"注册失败 {status}: {payload}")
    # 从 Set-Cookie 拿 session。这里用 urllib 的简易方式：登录一次取 cookie。
    # 为简化，直接用登录接口并解析响应头里的 Set-Cookie。
    req = urllib.request.Request(
        f"{base}/api/login",
        data=json.dumps({"student_no": f"lt{idx:06d}", "password": "password123"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        set_cookie = resp.headers.get("Set-Cookie", "")
    cookie = set_cookie.split(";")[0] if set_cookie else ""
    return cookie, elapsed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:5000")
    parser.add_argument("--workers", type=int, default=20)
    parser.add_argument("--room", type=int, default=3, help="容量 1 的房间 id")
    parser.add_argument("--period", type=int, default=16)
    args = parser.parse_args()

    base = args.base.rstrip("/")
    day = (date.today() + timedelta(days=1)).isoformat()

    print(f"目标: {base}   房间: {args.room}   日期: {day}   时段: {args.period}")
    print(f"并发: {args.workers} 个用户\n")

    print("准备用户…")
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        prepared = list(pool.map(lambda i: make_user(base, i), range(args.workers)))
    cookies = [c for c, _ in prepared]
    print(f"  完成 {len(cookies)} 个用户，耗时 {time.perf_counter() - t0:.2f}s\n")

    def attempt(cookie: str) -> tuple[int, float]:
        start = time.perf_counter()
        status, _ = request(
            "POST",
            f"{base}/api/bookings",
            {"room_id": args.room, "day": day, "period": args.period},
            cookie=cookie,
        )
        return status, time.perf_counter() - start

    print("开始并发抢号…")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(attempt, cookies))

    statuses = [s for s, _ in results]
    latencies = [t for _, t in results]

    print(f"\n结果分布:")
    for status in sorted(set(statuses)):
        print(f"  HTTP {status}: {statuses.count(status)} 个")
    print(f"\n延迟: 中位 {statistics.median(latencies)*1000:.0f}ms, "
          f"最大 {max(latencies)*1000:.0f}ms")

    succeeded = statuses.count(201)
    print(f"\n成功预约: {succeeded} 个（容量 1，期望恰好 1 个）")

    # 断言真实服务器也没超卖
    if succeeded != 1:
        print("❌ 超卖！真实服务器在并发下失去了正确性")
        return 1
    if any(s == 500 for s in statuses):
        print("❌ 出现 500，说明有未处理异常")
        return 1
    print("✅ 未超卖，无 500 错误")
    return 0


if __name__ == "__main__":
    sys.exit(main())
