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


def make_user(base: str, idx: int, run_id: str) -> tuple[str, float]:
    """注册一个用户并返回其 cookie。

    `run_id` 是每次运行唯一的批次号。学号如果只按序号生成（`lt000001`），
    第二次对同一个库跑就会全部撞 `409 student_no_taken`，脚本直接抛异常
    退出——看起来像服务器坏了，其实只是压测脚本不能重复运行。带上批次号
    之后，同一个库可以反复压，互不干扰。
    """
    student_no = f"lt{run_id}{idx:04d}"
    start = time.perf_counter()
    status, payload = request(
        "POST",
        f"{base}/api/register",
        {"student_no": student_no, "name": f"压测{idx}", "password": "password123"},
    )
    elapsed = time.perf_counter() - start
    if status not in (200, 201):
        raise RuntimeError(f"注册失败 {status}: {payload}")
    # 从 Set-Cookie 拿 session。这里用 urllib 的简易方式：登录一次取 cookie。
    # 为简化，直接用登录接口并解析响应头里的 Set-Cookie。
    req = urllib.request.Request(
        f"{base}/api/login",
        data=json.dumps({"student_no": student_no, "password": "password123"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        set_cookie = resp.headers.get("Set-Cookie", "")
    cookie = set_cookie.split(";")[0] if set_cookie else ""
    return cookie, elapsed


def pick_free_period(base: str, day: str, room_id: int) -> int | None:
    """在目标房间里挑一个还空着的时段。

    为什么必须挑：压测要验证「N 个人抢 1 个位置只成功 1 个」。如果目标
    时段在上一轮压测里已经被占满，这一轮的 N 个人会全部 409，成功率 0，
    脚本随即报告「超卖」——而其实什么都没坏，只是脚本自己用脏了数据库。
    先探明一个空位，脚本才能对同一个库反复运行。
    """
    status, payload = request("GET", f"{base}/api/availability?day={day}")
    if status != 200:
        return None
    for room in payload.get("data", {}).get("rooms", []):
        if room["room_id"] != room_id:
            continue
        for slot in room["slots"]:
            if not slot["full"] and not slot["closed"]:
                return int(slot["period"])
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:5000")
    parser.add_argument("--workers", type=int, default=20)
    parser.add_argument("--room", type=int, default=3, help="容量 1 的房间 id")
    parser.add_argument(
        "--period",
        type=int,
        default=0,
        help="时段；给 0 表示自动挑一个空着的（推荐，可反复运行）",
    )
    args = parser.parse_args()

    base = args.base.rstrip("/")
    day = (date.today() + timedelta(days=1)).isoformat()
    # 批次号：同一次运行内所有学号共享，跨次运行各不相同。
    run_id = f"{time.strftime('%H%M%S')}"

    period = args.period
    if period <= 0:
        picked = pick_free_period(base, day, args.room)
        if picked is None:
            print(f"[失败] 房间 {args.room} 在 {day} 已经没有空位了。")
            print("   压测需要至少一个空位才能验证不超卖；换 --room 或换一天再试。")
            return 1
        period = picked

    print(f"目标: {base}   房间: {args.room}   日期: {day}   时段: {period}")
    print(f"并发: {args.workers} 个用户   批次: {run_id}\n")

    print("准备用户…")
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        prepared = list(pool.map(lambda i: make_user(base, i, run_id), range(args.workers)))
    cookies = [c for c, _ in prepared]
    print(f"  完成 {len(cookies)} 个用户，耗时 {time.perf_counter() - t0:.2f}s\n")

    def attempt(cookie: str) -> tuple[int, float]:
        start = time.perf_counter()
        status, _ = request(
            "POST",
            f"{base}/api/bookings",
            {"room_id": args.room, "day": day, "period": period},
            cookie=cookie,
        )
        return status, time.perf_counter() - start

    print("开始并发抢号…")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(attempt, cookies))

    statuses = [s for s, _ in results]
    latencies = [t for _, t in results]

    print("\n结果分布:")
    for status in sorted(set(statuses)):
        print(f"  HTTP {status}: {statuses.count(status)} 个")
    print(
        f"\n延迟: 中位 {statistics.median(latencies) * 1000:.0f}ms, "
        f"最大 {max(latencies) * 1000:.0f}ms"
    )

    succeeded = statuses.count(201)
    print(f"\n成功预约: {succeeded} 个（容量 1，期望恰好 1 个）")

    # 断言真实服务器也没超卖
    #
    # 这里刻意不用 ✅ / ❌ 之类的表情符号：Windows 控制台默认是 GBK 代码页，
    # 打印这些字符会抛 `UnicodeEncodeError: 'gbk' codec can't encode
    # character '\\u2705'`。那意味着压测**全部通过**之后脚本自己崩掉、退出码
    # 变成 1 —— 一个「成功」被报告成失败，比测试失败更误导人。
    if succeeded != 1:
        print("[失败] 超卖！真实服务器在并发下失去了正确性")
        return 1
    if any(s == 500 for s in statuses):
        print("[失败] 出现 500，说明有未处理异常")
        return 1
    print("[通过] 未超卖，无 500 错误")
    return 0


if __name__ == "__main__":
    sys.exit(main())
