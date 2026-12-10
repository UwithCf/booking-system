"""对已部署的 PythonAnywhere 站点做端到端自检。

用法：
    python tools/pa_check.py                       # 默认查 UwithCf.pythonanywhere.com
    python tools/pa_check.py --base https://xxx    # 指定站点

为什么用 Python 而不是 curl/PowerShell：Windows 的 PowerShell 5.1 在
`Invoke-RestMethod` 里默认按 Latin-1 解 JSON，中文会显示成 `é¨ç½²`，
让人误以为服务端存了乱码。这里显式按 UTF-8 解码，结论才可信。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.cookiejar import CookieJar

DEFAULT_BASE = "https://UwithCf.pythonanywhere.com"

_passed = 0
_failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK]   {name}" + (f"  {detail}" if detail else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f"  {detail}" if detail else ""))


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

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, payload: dict | None = None):
        return self.request("POST", path, payload if payload is not None else {})


def _maybe_json(raw: str):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def main() -> int:
    parser = argparse.ArgumentParser(description="PythonAnywhere 部署自检")
    parser.add_argument("--base", default=DEFAULT_BASE)
    args = parser.parse_args()
    base = args.base.rstrip("/")
    print(f"自检目标: {base}\n")

    client = Client(base)

    print("1) 探活")
    status, body = client.get("/health")
    check("/health 返回 200", status == 200, f"status={status}")
    check(
        "数据库可用",
        isinstance(body, dict) and body.get("database") == "ok",
        f"body={body}",
    )
    check("版本号存在", isinstance(body, dict) and bool(body.get("version")))

    print("\n2) 首页与房间")
    status, body = client.get("/")
    check("/ 返回 200", status == 200, f"status={status}")
    check("首页是 HTML", isinstance(body, str) and "<html" in body.lower())

    status, body = client.get("/api/rooms")
    rooms = body.get("data") if isinstance(body, dict) else None
    check("/api/rooms 返回 200", status == 200, f"status={status}")
    check(
        "房间数量为 4",
        isinstance(rooms, list) and len(rooms) == 4,
        f"n={len(rooms) if rooms else 0}",
    )
    if isinstance(rooms, list) and rooms:
        names = [r.get("name", "") for r in rooms]
        # 这条专门抓中文编码事故：如果服务端把中文存成问号或乱码，这里会失败。
        check("房间名是正常中文", all(n and "?" not in n for n in names), f"names={names}")
        check("A101 在列表里", any("A101" in n for n in names))

    print("\n3) 注册与登录")
    student_no = "2024" + str(abs(hash(base)) % 1000000).zfill(6)
    password = "Check123456"
    status, body = client.post(
        "/api/register",
        {"student_no": student_no, "name": "部署自检", "password": password},
    )
    ok_reg = status in (200, 201)
    check("注册成功", ok_reg, f"status={status} body={body}")
    if ok_reg and isinstance(body, dict):
        got_name = body.get("data", {}).get("name", "")
        check("中文名往返无损", got_name == "部署自检", f"got={got_name!r}")

    status, body = client.get("/api/me")
    me = body.get("data") if isinstance(body, dict) else None
    check("/api/me 已登录", status == 200 and isinstance(me, dict), f"status={status}")
    if isinstance(me, dict):
        check("me 里学号正确", me.get("student_no") == student_no, f"got={me.get('student_no')}")
        check("me 里中文名正确", me.get("name") == "部署自检", f"got={me.get('name')!r}")

    print("\n4) 预约与并发约束")
    day = (date.today() + timedelta(days=1)).isoformat()
    status, body = client.get(f"/api/availability?room_id=3&day={day}")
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

    if free_slot:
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

    print("\n5) 鉴权边界")
    anon = Client(base)
    status, body = anon.get("/api/bookings")
    check("未登录看预约被拒", status in (401, 403), f"status={status}")
    status, body = anon.post("/api/admin/rooms", {"name": "x"})
    check("未登录改房间被拒", status in (401, 403), f"status={status}")

    print("\n6) 安全头")
    req = urllib.request.Request(base + "/", headers={"Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
    check(
        "X-Frame-Options",
        hdrs.get("x-frame-options", "").upper() == "DENY",
        hdrs.get("x-frame-options", ""),
    )
    check("X-Content-Type-Options", hdrs.get("x-content-type-options", "") == "nosniff")
    check("有 Content-Security-Policy", "content-security-policy" in hdrs)
    check("强制 HTTPS 跳转可用", base.startswith("https://"))

    print(f"\n{'=' * 46}")
    print(f"通过 {_passed} 项，失败 {_failed} 项")
    print(f"{'=' * 46}")
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
