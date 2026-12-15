"""对已部署的 PythonAnywhere 站点做端到端自检。

用法：
    python tools/pa_check.py                       # 默认查 UwithCf.pythonanywhere.com
    python tools/pa_check.py --base https://xxx    # 指定站点
    python tools/pa_check.py --base https://xxx --read-only   # 只读模式

说明：
- 自检账号的学号由 base 经 sha256 推导，**跨进程稳定**，不会再每次运行生成
  一个随机学号。默认先用该账号登录，账号不存在时才注册；因此同一站点反复
  运行只会留下一个可识别的自检账号（`2024xxxxxx`，姓名「部署自检」）。
- `--read-only`：只登录已有自检账号、不注册新账号、不创建/取消预约；适合
  只想确认线上是否正常、不想写数据的场景。账号不存在时相关检查会失败/跳过。
- `force_https` 的 301/302 跳转并非本应用实现，而是部署平台（PythonAnywhere
  Web 页的 Force HTTPS）负责。脚本会真的向 `http://` 版本发请求并检查
  301/302 + Location 指向 https；平台没开强制 HTTPS 时这一项会 FAIL，这是
  真实结论而不是误报。

为什么用 Python 而不是 curl/PowerShell：Windows 的 PowerShell 5.1 在
`Invoke-RestMethod` 里默认按 Latin-1 解 JSON，中文会显示成 `é¨ç½²`，
让人误以为服务端存了乱码。这里显式按 UTF-8 解码，结论才可信。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import __version__  # noqa: E402
from app.clock import local_today  # noqa: E402

DEFAULT_BASE = "https://UwithCf.pythonanywhere.com"
CHECK_NAME = "部署自检"
CHECK_PASSWORD = "Check123456"

_passed = 0
_failed = 0
_skipped = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK]   {name}" + (f"  {detail}" if detail else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f"  {detail}" if detail else ""))


def skip(name: str, detail: str = "") -> None:
    global _skipped
    _skipped += 1
    print(f"  [SKIP] {name}" + (f"  {detail}" if detail else ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随 3xx，让调用方能看到真实的 301/302 与 Location。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def request(self, method: str, path: str, payload: dict | None = None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            # ensure_ascii=False 后按 UTF-8 编码，服务端才能拿到真正的中文。
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, _maybe_json(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            return exc.code, _maybe_json(raw)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # 连不上时不要在第一条请求就 traceback，交给 check() 报 FAIL。
            return 0, {"error": str(exc)}

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, payload: dict | None = None):
        return self.request("POST", path, payload if payload is not None else {})


def _maybe_json(raw: str):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def self_check_student_no(base: str) -> str:
    """由站点地址推导确定性学号：`2024` + 6 位数字，共 10 位（合法范围 4-12 位）。

    用 sha256 而不是内置 `hash()`：后者带每进程随机盐，每次运行学号都不同，
    会在线上越积越多测试用户。这里同一 base 永远得到同一学号。
    """
    digest = hashlib.sha256(base.rstrip("/").lower().encode("utf-8")).digest()
    number = int.from_bytes(digest[:4], "big") % 1_000_000
    return f"2024{number:06d}"


def account_login_or_register(
    client: Client,
    student_no: str,
    password: str,
    name: str = CHECK_NAME,
    *,
    read_only: bool = False,
) -> dict:
    """先登录已有自检账号，不存在（401）时再注册；只读模式绝不注册。

    返回 `{"ok": bool, "action": str, "status": int, "body": ...}`。
    action 取值：`logged_in` / `registered` / `read_only_login_failed` /
    `login_failed` / `register_failed`。
    """
    status, body = client.post("/api/login", {"student_no": student_no, "password": password})
    if status == 200:
        return {"ok": True, "action": "logged_in", "status": status, "body": body}
    if read_only:
        return {
            "ok": False,
            "action": "read_only_login_failed",
            "status": status,
            "body": body,
        }
    if status != 401:
        # 429（节流）等异常不应当靠注册绕过，直接如实报告。
        return {"ok": False, "action": "login_failed", "status": status, "body": body}
    status, body = client.post(
        "/api/register",
        {"student_no": student_no, "name": name, "password": password},
    )
    if status in (200, 201):
        return {"ok": True, "action": "registered", "status": status, "body": body}
    return {"ok": False, "action": "register_failed", "status": status, "body": body}


def _derive_http_base(base: str) -> str | None:
    """把 https base 换成 http 版本；本身是 http base 则原样返回。"""
    base = base.rstrip("/")
    if base.startswith("https://"):
        return "http://" + base[len("https://") :]
    if base.startswith("http://"):
        return base
    return None


def probe_https_redirect(base: str, timeout: float = 30.0) -> tuple[bool, str]:
    """真实向 http 地址发请求，要求返回 301/302 且 Location 指向 https。

    应用代码本身没有 HTTP→HTTPS 重定向（见 app/factory.py），线上依赖
    PythonAnywhere 的 Force HTTPS 平台设置；没开时这里必须明确 FAIL，
    不能因为传入的 base 是 https 就空通过。
    """
    http_base = _derive_http_base(base)
    if http_base is None:
        return False, f"无法从 base={base!r} 推导出 http 地址"
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(http_base + "/", headers={"Accept": "text/html"}, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            location = resp.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        status = exc.code
        location = exc.headers.get("Location", "") if exc.headers is not None else ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"请求 {http_base}/ 失败: {exc}"
    if status not in (301, 302):
        return False, (
            f"GET {http_base}/ 返回 {status}，没有 301/302 跳转（请检查平台侧强制 HTTPS 配置）"
        )
    if not location.lower().startswith("https://"):
        return False, f"status={status} 但 Location={location!r} 未指向 https"
    return True, f"status={status} Location={location}"


def main(argv: list[str] | None = None) -> int:
    global _passed, _failed, _skipped
    _passed = _failed = _skipped = 0

    parser = argparse.ArgumentParser(description="PythonAnywhere 部署自检")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="只读模式：不注册新账号、不创建/取消预约，只登录已有自检账号",
    )
    args = parser.parse_args(argv)
    base = args.base.rstrip("/")
    mode_label = "  （只读模式）" if args.read_only else ""
    print(f"自检目标: {base}{mode_label}\n")

    client = Client(base)

    print("1) 探活")
    status, body = client.get("/health")
    check("/health 返回 200", status == 200, f"status={status}")
    check(
        "数据库可用",
        isinstance(body, dict) and body.get("database") == "ok",
        f"body={body}",
    )
    health = body if isinstance(body, dict) else {}
    check(
        "版本号与仓库一致",
        health.get("version") == __version__,
        f"线上={health.get('version')!r} 期望={__version__!r}（线上落后时需 pull + Reload）",
    )
    try:
        server_time = datetime.strptime(health.get("server_time", ""), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        server_time = None
    check(
        "服务时间与业务时区可用",
        server_time is not None
        and isinstance(health.get("timezone"), str)
        and health["timezone"].startswith("UTC+"),
    )

    print("\n2) 首页与房间")
    status, body = client.get("/")
    check("/ 返回 200", status == 200, f"status={status}")
    check("首页是 HTML", isinstance(body, str) and "<html" in body.lower())

    status, body = client.get("/api/rooms")
    rooms = body.get("data") if isinstance(body, dict) else None
    check("/api/rooms 返回 200", status == 200, f"status={status}")
    check(
        "房间数量至少 4",
        isinstance(rooms, list) and len(rooms) >= 4,
        f"n={len(rooms) if isinstance(rooms, list) else 0}",
    )
    if isinstance(rooms, list) and rooms:
        names = [r.get("name", "") for r in rooms if isinstance(r, dict)]
        # 这条专门抓中文编码事故：如果服务端把中文存成问号或乱码，这里会失败。
        check(
            "房间名是正常中文",
            len(names) == len(rooms) and all(n and "?" not in n for n in names),
            f"names={names}",
        )
        check(
            "房间 id 与名称有效",
            all(
                isinstance(r, dict) and isinstance(r.get("id"), int) and bool(r.get("name"))
                for r in rooms
            ),
        )
    else:
        check("房间名是正常中文", False, "房间列表为空或格式不对")
        check("房间 id 与名称有效", False, "房间列表为空或格式不对")

    print("\n3) 自检账号（确定性学号，可重复运行）")
    student_no = self_check_student_no(base)
    account = account_login_or_register(
        client,
        student_no,
        CHECK_PASSWORD,
        CHECK_NAME,
        read_only=args.read_only,
    )
    account_ok = bool(account["ok"])
    account_detail = (
        f"action={account['action']} status={account['status']} student_no={student_no}"
    )
    if account_ok:
        check("自检账号可用（登录或注册）", True, account_detail)
    elif args.read_only:
        check(
            "自检账号可用（登录或注册）",
            False,
            f"只读模式只登录已有账号、未注册；先完整运行一次即可。{account_detail}",
        )
    else:
        check(
            "自检账号可用（登录或注册）",
            False,
            f"{account_detail} body={account['body']}",
        )

    if account_ok:
        status, body = client.get("/api/me")
        me = body.get("data") if isinstance(body, dict) else None
        if account["action"] == "registered" and isinstance(account["body"], dict):
            got_name = account["body"].get("data", {}).get("name", "")
        else:
            got_name = me.get("name", "") if isinstance(me, dict) else ""
        check("中文名往返无损", got_name == CHECK_NAME, f"got={got_name!r}")
        check("/api/me 已登录", status == 200 and isinstance(me, dict), f"status={status}")
        if isinstance(me, dict):
            check(
                "me 里学号正确",
                me.get("student_no") == student_no,
                f"got={me.get('student_no')}",
            )
            check("me 里中文名正确", me.get("name") == CHECK_NAME, f"got={me.get('name')!r}")
        else:
            check("me 里学号正确", False, f"body={body}")
            check("me 里中文名正确", False, f"body={body}")
    else:
        for name in ("中文名往返无损", "/api/me 已登录", "me 里学号正确", "me 里中文名正确"):
            skip(name, "自检账号不可用")

    print("\n4) 预约与并发约束")
    day = (local_today() + timedelta(days=1)).isoformat()
    # 不写死 room_id：管理员可以停用/新增房间，自动挑第一个有空位的房间即可。
    status, body = client.get(f"/api/availability?day={day}")
    data = body.get("data") if isinstance(body, dict) else None
    check("可用时段接口 200", status == 200, f"status={status}")
    free_slot = None
    if isinstance(data, dict):
        for room in data.get("rooms", []):
            for slot in room.get("slots", []):
                if not slot.get("closed") and not slot.get("full"):
                    free_slot = (room.get("room_id"), slot.get("period"))
                    break
            if free_slot:
                break
    check("找到可预约时段", free_slot is not None, f"slot={free_slot}")

    booking_checks = ("预约成功", "重复预约被拒", "返回预约码", "取消预约成功")
    if args.read_only:
        for name in booking_checks:
            skip(name, "只读模式不创建/取消预约")
    elif not account_ok:
        for name in booking_checks:
            skip(name, "自检账号不可用，无法登录后预约")
    elif free_slot is None:
        for name in booking_checks:
            skip(name, "没有可预约时段")
    else:
        room_id, period = free_slot
        status, body = client.post(
            "/api/bookings", {"room_id": room_id, "day": day, "period": period}
        )
        booked = status in (200, 201)
        check("预约成功", booked, f"status={status} body={body}")

        # 同一人同一时段再抢一次必须被拒（部分唯一索引 uq_booking_user_slot_active）。
        status2, body2 = client.post(
            "/api/bookings", {"room_id": room_id, "day": day, "period": period}
        )
        check("重复预约被拒", status2 in (400, 409), f"status={status2} body={body2}")

        if booked and isinstance(body, dict):
            data = body.get("data", {})
            code = data.get("code")
            booking_id = data.get("id")
            check("返回预约码", bool(code), f"code={code}")
            # 取消是 DELETE /api/bookings/<id>，按 id 而不是按 code ——
            # 早期版本这里试过 POST /api/bookings/cancel，那个端点根本不存在。
            if code and booking_id:
                status3, body3 = client.request("DELETE", f"/api/bookings/{booking_id}")
                check("取消预约成功", status3 == 200, f"status={status3} body={body3}")
            else:
                skip("取消预约成功", "没有拿到预约码或 id，无法取消")
        else:
            check("返回预约码", False, f"预约未成功，body={body}")
            skip("取消预约成功", "预约未成功，无可取消的预约")

    print("\n5) 鉴权边界")
    anon = Client(base)
    status, body = anon.get("/api/bookings")
    check("未登录看预约被拒", status in (401, 403), f"status={status}")
    status, body = anon.post("/api/admin/rooms", {"name": "x"})
    check("未登录改房间被拒", status in (401, 403), f"status={status}")

    print("\n6) 安全头")
    hdrs: dict[str, str] = {}
    try:
        req = urllib.request.Request(base + "/", headers={"Accept": "text/html"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"  获取响应头失败: {exc}")
    check(
        "X-Frame-Options",
        hdrs.get("x-frame-options", "").upper() == "DENY",
        hdrs.get("x-frame-options", ""),
    )
    check("X-Content-Type-Options", hdrs.get("x-content-type-options", "") == "nosniff")
    check("有 Content-Security-Policy", "content-security-policy" in hdrs)
    redirect_ok, redirect_detail = probe_https_redirect(base)
    check("强制 HTTPS 跳转可用", redirect_ok, redirect_detail)

    print(f"\n{'=' * 46}")
    summary = f"通过 {_passed} 项，失败 {_failed} 项"
    if _skipped:
        summary += f"，跳过 {_skipped} 项"
    print(summary)
    print(f"{'=' * 46}")
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
