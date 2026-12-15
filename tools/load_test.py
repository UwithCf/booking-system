"""真实 HTTP 并发压测。

与 pytest 里的并发测试不同：这里打的是**真实跑起来的服务器**，
走 TCP、真实 cookie、真实 WSGI，比 test_client 更接近生产。

用法：
    python tools/load_test.py                       # 默认压 http://127.0.0.1:5000
    python tools/load_test.py --base http://...     # 指定地址
    python tools/load_test.py --workers 50 --room 3 # 50 人抢房间 3 的同一个位置

依赖：只用标准库（urllib），不引入 requests。
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import secrets
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.clock import local_today  # noqa: E402

_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
# 学号格式约束（见 app/services/auth.py）：4-12 位字母数字。
_STUDENT_NO_MAX = 12
_RUN_ID_ENTROPY_WIDTH = 5
# 进程内调用计数：同一毫秒内连续生成多个批次号也不会撞（跨进程由 pid+随机保证）。
_run_id_counter = itertools.count()


def _base36(value: int, width: int) -> str:
    """把非负整数编码成固定宽度的 base36 小写字符串。"""
    if value < 0:
        raise ValueError("value 不能为负")
    chars: list[str] = []
    for _ in range(width):
        value, rem = divmod(value, 36)
        chars.append(_BASE36[rem])
    if value:
        raise ValueError(f"数值超出 {width} 位 base36 能表示的范围")
    return "".join(reversed(chars))


def index_width(workers: int) -> int:
    """每批用户序号占用的 base36 位数（至少 2 位，容纳 0..1295）。"""
    if workers < 1:
        raise ValueError("workers 至少为 1")
    width = 2
    while 36**width < workers:
        width += 1
    return width


def run_id_width(workers: int) -> int:
    """批次号长度，保证 `lt` + run_id + 序号 总长不超过学号上限。"""
    width = _STUDENT_NO_MAX - 2 - index_width(workers)
    if width < 1 + _RUN_ID_ENTROPY_WIDTH:
        raise ValueError("并发用户数过大，学号长度不足以同时容纳批次号与序号")
    return width


def make_run_id(
    width: int = 8,
    *,
    now_ns: int | None = None,
    pid: int | None = None,
    rand: int | None = None,
) -> str:
    """生成一次压测批次号（小写 base36，长度 width）。

    旧实现的批次号只精确到秒（`%H%M%S`，6 位）且没有进程/随机成分：
    同秒启动两次、或上一次运行残留同秒用户时，学号会碰撞并注册 409。
    现在由「毫秒时间戳低位 + 进程号/随机/调用计数混合片段」组成：

    - 混合部分固定占 5 位 base36（36^5 ≈ 6 千万种），把 pid、`secrets`
      随机值和进程内调用计数混在一起；同进程连续调用由计数保证不撞，
      跨进程同时启动由 pid + 随机保证几乎不撞；
    - 时间部分占 width-5 位 base36 毫秒（默认 width=8 时为 3 位，约 46.6 秒
      回绕），负责区分不同时刻的批次。

    学号总长固定不超过 12 位：`lt`(2) + width + 序号位数 <= 12。
    """
    if width < 1 + _RUN_ID_ENTROPY_WIDTH:
        raise ValueError(f"批次号至少需要 {1 + _RUN_ID_ENTROPY_WIDTH} 位（1 位时间 + 5 位混合）")
    now_ns = time.time_ns() if now_ns is None else now_ns
    pid = os.getpid() if pid is None else pid
    space = 36**_RUN_ID_ENTROPY_WIDTH
    if rand is None:
        # 显式传入 rand 时保持纯函数（测试可复现）；默认路径带进程内计数。
        rand = secrets.randbelow(space) + next(_run_id_counter) * 100003
    time_width = width - _RUN_ID_ENTROPY_WIDTH
    time_part = (now_ns // 1_000_000) % (36**time_width)
    entropy = (rand + pid * 7919) % space
    return _base36(time_part, time_width) + _base36(entropy, _RUN_ID_ENTROPY_WIDTH)


def student_no_for(run_id: str, idx: int, idx_width: int = 2) -> str:
    """由批次号 + 序号生成压测学号（如 `ltab12cd3401`）。"""
    return f"lt{run_id}{_base36(idx, idx_width)}"


class RunIdCollision(RuntimeError):
    """注册碰到 409：批次号与已有用户撞了，调用方应换一个批次号重试。"""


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


def make_user(base: str, idx: int, run_id: str, idx_width: int = 2) -> tuple[str, float]:
    """注册一个用户并返回其 cookie。

    `run_id` 是每次运行唯一的批次号。学号如果只按序号生成（`lt000001`），
    第二次对同一个库跑就会全部撞 `409 student_no_taken`，脚本直接抛异常
    退出——看起来像服务器坏了，其实只是压测脚本不能重复运行。带上批次号
    之后，同一个库可以反复压，互不干扰。
    """
    student_no = student_no_for(run_id, idx, idx_width)
    start = time.perf_counter()
    status, payload = request(
        "POST",
        f"{base}/api/register",
        {"student_no": student_no, "name": f"压测{idx}", "password": "password123"},
    )
    elapsed = time.perf_counter() - start
    if status == 409:
        raise RunIdCollision(f"学号 {student_no} 已存在（409）")
    if status not in (200, 201):
        raise RuntimeError(f"注册失败 {status}: {payload}")
    # 从 Set-Cookie 拿 session。登录同样要包起来：服务器半路挂掉的话，
    # urllib 抛的是 URLError，不接住就会在并发池里变成一屏 traceback，
    # 而真正的信息只有「连不上」三个字。
    req = urllib.request.Request(
        f"{base}/api/login",
        data=json.dumps({"student_no": student_no, "password": "password123"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            set_cookie = resp.headers.get("Set-Cookie", "")
    except Exception as exc:
        raise RuntimeError(f"登录失败（{student_no}）: {exc}") from exc
    cookie = set_cookie.split(";")[0] if set_cookie else ""
    if not cookie:
        raise RuntimeError(f"登录成功但没拿到 Set-Cookie（{student_no}），无法继续压测")
    return cookie, elapsed


def fetch_slots(base: str, day: str) -> list[dict]:
    """取当天全部房间的时段；连不上服务器时直接抛异常。

    这里必须把「服务器连不上」和「今天没空位」区分开。原先探空位时对任何
    非 200 都返回 None，调用方于是打印「已经没有空位了，换 --room 或换一天」
    —— 服务器根本没启动时，用户会照着这句提示去换房间，白折腾半天。
    网络故障是故障，不是排满。
    """
    status, payload = request("GET", f"{base}/api/availability?day={day}")
    if status != 200:
        detail = payload.get("error") or payload.get("message") or payload.get("raw") or ""
        raise RuntimeError(
            f"GET /api/availability 失败（HTTP {status}）{detail}。\n"
            "   压测打的是真实服务器，先确认它已经启动、--base 地址正确。"
        )
    return payload.get("data", {}).get("rooms", [])


def probe_slot(base: str, day: str, room_id: int) -> tuple[int, int, int] | None:
    """返回 (可抢的时段, 该时段剩余名额, 容量)，没有空位时返回 None。

    为什么必须挑空位：压测要验证「N 个人抢同一个位置，成功数恰好等于剩余
    名额」。如果目标时段在上一轮压测里已经被占满，这一轮的 N 个人会全部
    409，成功率 0，脚本随即报告「超卖」——而其实什么都没坏，只是脚本自己
    用脏了数据库。先探明一个空位，脚本才能对同一个库反复运行。

    剩余名额要连**容量**一起返回：种子数据里既有容量 1 的自习间，也有
    容量 24 的大教室，把期望值写死成 1 会让后者被判成「超卖」。
    """
    for room in fetch_slots(base, day):
        if room["room_id"] != room_id:
            continue
        for slot in room["slots"]:
            if not slot["closed"] and not slot["full"]:
                free = int(slot["capacity"]) - int(slot["booked"])
                return int(slot["period"]), free, int(slot["capacity"])
    return None


def slot_capacity(base: str, day: str, room_id: int, period: int) -> tuple[int, int] | None:
    """指定时段时，单独探一次「剩余名额 + 容量」，用于算期望成功数。"""
    for room in fetch_slots(base, day):
        if room["room_id"] != room_id:
            continue
        for slot in room["slots"]:
            if int(slot["period"]) == period:
                free = int(slot["capacity"]) - int(slot["booked"])
                return free, int(slot["capacity"])
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:5000")
    parser.add_argument("--workers", type=int, default=20)
    parser.add_argument(
        "--room", type=int, default=3, help="要抢的房间 id（默认 3 是容量 1 的自习间）"
    )
    parser.add_argument(
        "--period",
        type=int,
        default=0,
        help="时段；给 0 表示自动挑一个空着的（推荐，可反复运行）",
    )
    args = parser.parse_args()

    base = args.base.rstrip("/")
    day = (local_today() + timedelta(days=1)).isoformat()

    period = args.period
    try:
        if period <= 0:
            probed = probe_slot(base, day, args.room)
            if probed is None:
                print(f"[失败] 房间 {args.room} 在 {day} 已经没有空位了。")
                print("   压测需要至少一个空位才能验证不超卖；换 --room 或换一天再试。")
                return 1
            period, free, capacity = probed
        else:
            probed = slot_capacity(base, day, args.room, period)
            if probed is None:
                print(f"[失败] 房间 {args.room} 在 {day} 没有时段 {period}。")
                return 1
            free, capacity = probed
    except RuntimeError as exc:
        print(f"[失败] {exc}")
        return 1

    if free <= 0:
        print(f"[失败] 房间 {args.room} 在 {day} 时段 {period} 已约满，无法验证并发争抢。")
        return 1

    # 并发人数必须**多于**剩余名额，否则没人和别人抢，测不出任何东西。
    # 用户要的并发数不够时就补到 free+1：至少有一个必然失败的人。
    workers = max(args.workers, free + 1)
    expected = min(workers, free)
    # 批次号：同一次运行内所有学号共享；毫秒 + 进程/随机片段，跨次跨进程唯一。
    idx_width = index_width(workers)
    run_id = make_run_id(run_id_width(workers))

    print(f"目标: {base}   房间: {args.room}   日期: {day}   时段: {period}")
    print(f"容量: {capacity}   剩余: {free}   期望成功: {expected}")
    print(f"并发: {workers} 个用户\n")

    print("准备用户…")
    t0 = time.perf_counter()
    try:
        prepared = None
        for attempt in range(3):
            try:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    prepared = list(
                        pool.map(
                            lambda i, rid=run_id: make_user(base, i, rid, idx_width),
                            range(workers),
                        )
                    )
                break
            except RunIdCollision as exc:
                if attempt == 2:
                    raise
                print(f"  批次号冲突（{exc}），换新批次号重试…")
                run_id = make_run_id(run_id_width(workers))
    except RuntimeError as exc:
        print(f"[失败] {exc}")
        return 1
    assert prepared is not None
    cookies = [c for c, _ in prepared]
    print(f"  完成 {len(cookies)} 个用户，批次 {run_id}，耗时 {time.perf_counter() - t0:.2f}s\n")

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
    with ThreadPoolExecutor(max_workers=workers) as pool:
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
    print(f"\n成功预约: {succeeded} 个（剩余 {free} 个名额，期望恰好 {expected} 个）")

    # 断言真实服务器也没超卖
    #
    # 这里刻意不用 ✅ / ❌ 之类的表情符号：Windows 控制台默认是 GBK 代码页，
    # 打印这些字符会抛 `UnicodeEncodeError: 'gbk' codec can't encode
    # character '\\u2705'`。那意味着压测**全部通过**之后脚本自己崩掉、退出码
    # 变成 1 —— 一个「成功」被报告成失败，比测试失败更误导人。
    #
    # 连接失败（HTTP 0）要单独报：服务器半路挂掉时成功数也会对不上，
    # 但那时真正的问题是「服务器死了」，不是「超卖」，报错文案不能指错方向。
    unreachable = statuses.count(0)
    if unreachable:
        print(f"[失败] {unreachable} 个请求根本没连上服务器，压测结果不可信")
        print("   先确认服务器在整个压测过程中都活着（看它的日志有没有异常退出）。")
        return 1
    if succeeded != expected:
        print(f"[失败] 超卖或异常！期望 {expected} 个成功，实际 {succeeded} 个")
        return 1
    if any(s == 500 for s in statuses):
        print("[失败] 出现 500，说明有未处理异常")
        return 1
    print("[通过] 未超卖，无 500 错误")
    return 0


if __name__ == "__main__":
    sys.exit(main())
