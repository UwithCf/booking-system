"""端到端验证：分页、房间停用/恢复。

真实 HTTP 打服务器，不走 Flask 测试客户端 —— 测试客户端不会经过真正的
WSGI 服务器和 JSON 序列化路径，有些问题只有真打才能看出来。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.cookiejar import CookieJar

BASE = "http://127.0.0.1:5000"
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main() -> int:
    ok, fail = 0, 0

    def check(cond: bool, msg: str) -> None:
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  PASS  {msg}")
        else:
            fail += 1
            print(f"  FAIL  {msg}")

    print("[1] 管理员登录")
    st, body = call("POST", "/api/login", {"student_no": "admin", "password": "admin12345"})
    check(st == 200 and body["data"]["is_admin"], f"登录 status={st}")

    print("[2] 房间列表（管理端含停用）")
    st, body = call("GET", "/api/admin/rooms")
    rooms = body["data"]
    check(st == 200 and len(rooms) >= 4, f"管理端房间数={len(rooms)}")
    room = rooms[0]

    print("[3] 造 6 条预约用于分页")
    made = []
    day = (date.today() + timedelta(days=1)).isoformat()
    for period in range(8, 14):
        st, body = call("POST", "/api/bookings",
                        {"room_id": room["id"], "day": day, "period": period})
        if st == 201:
            made.append(body["data"]["id"])
    check(len(made) == 6, f"成功创建 {len(made)} 条预约")

    print("[4] 分页")
    st, body = call("GET", "/api/bookings?page=1&per_page=4")
    d = body["data"]
    check(st == 200 and d["total"] == 6, f"total={d['total']}")
    check(d["pages"] == 2, f"pages={d['pages']}")
    check(len(d["items"]) == 4, f"第1页 {len(d['items'])} 条")

    st, body2 = call("GET", "/api/bookings?page=2&per_page=4")
    d2 = body2["data"]
    check(len(d2["items"]) == 2, f"第2页 {len(d2['items'])} 条")
    ids1 = {b["id"] for b in d["items"]}
    ids2 = {b["id"] for b in d2["items"]}
    check(ids1.isdisjoint(ids2), "两页无重复")

    print("[5] 分页参数校验")
    for q, want in [("per_page=0", 400), ("per_page=101", 400), ("page=0", 400), ("page=abc", 400)]:
        st, _ = call("GET", f"/api/bookings?{q}")
        check(st == want, f"{q} -> {st}")

    print("[6] 停用房间")
    st, body = call("POST", f"/api/admin/rooms/{room['id']}/active", {"active": False})
    check(st == 200 and body["data"]["active"] is False, f"停用 status={st}")
    check(body["data"]["affected"] == 6, f"affected={body['data']['affected']}")

    st, body = call("GET", "/api/admin/rooms")
    tgt = next(r for r in body["data"] if r["id"] == room["id"])
    check(tgt["active"] == 0, "管理端仍能看到停用房间")
    st, body = call("GET", "/api/rooms")
    check(all(r["id"] != room["id"] for r in body["data"]), "对外列表已排除")

    print("[7] 停用后不能新预约")
    day = (date.today() + timedelta(days=2)).isoformat()
    st, body = call("POST", "/api/bookings",
                    {"room_id": room["id"], "day": day, "period": 10})
    check(st == 404 and body["code"] == "room_not_found", f"新预约被拒 status={st}")

    print("[8] 老预约还在，且能取消")
    st, body = call("GET", "/api/bookings?all=1&per_page=100")
    check(body["data"]["total"] == 6, f"历史仍为 {body['data']['total']}")
    st, _ = call("DELETE", f"/api/bookings/{made[0]}")
    check(st == 200, "取消成功")

    print("[9] 恢复房间后可再约")
    st, body = call("POST", f"/api/admin/rooms/{room['id']}/active", {"active": True})
    check(st == 200 and body["data"]["active"] is True, "恢复成功")
    st, _ = call("POST", "/api/bookings", {"room_id": room["id"], "day": day, "period": 10})
    check(st == 201, f"恢复后预约 status={st}")

    print("[10] 非管理员不能改房间状态")
    anon_id, anon_pw = "2029001", "password123"
    opener2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    req = urllib.request.Request(
        BASE + "/api/register",
        data=json.dumps({"student_no": anon_id, "name": "路人", "password": anon_pw}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener2.open(req) as r:
            _ = r.read()
    except urllib.error.HTTPError:
        pass
    req = urllib.request.Request(
        BASE + f"/api/admin/rooms/{room['id']}/active",
        data=json.dumps({"active": False}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener2.open(req) as r:
            st = r.status
    except urllib.error.HTTPError as exc:
        st = exc.code
    check(st == 403, f"普通用户 -> {st}")

    print("[11] 修改密码")
    st, body = call("POST", "/api/password",
                    {"old_password": "admin12345", "new_password": "newpass12345"})
    check(st == 200, f"改密 status={st}")

    # 原密码错时必须拒绝，且必须是 400 而不是 401——401 表示「没登录」，
    # 用户此刻明明登录着，只是原密码打错一个字，不该被任何「401 跳登录页」
    # 的逻辑踢下线。
    st, body = call("POST", "/api/password",
                    {"old_password": "wrongpass", "new_password": "another12345"})
    check(st == 400 and body["code"] == "old_password_wrong",
          f"原密码错 -> {st}/{body.get('code')}")

    # 太短的密码要拒绝
    st, body = call("POST", "/api/password",
                    {"old_password": "newpass12345", "new_password": "short"})
    check(st == 400 and body["code"] == "weak_password", f"新密码过短 -> {st}")

    # 新密码真的能登录
    opener3 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    req = urllib.request.Request(
        BASE + "/api/login",
        data=json.dumps({"student_no": "admin", "password": "newpass12345"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener3.open(req) as r:
            st = r.status
    except urllib.error.HTTPError as exc:
        st = exc.code
    check(st == 200, f"用新密码登录 -> {st}")

    print(f"\n结果: {ok} passed, {fail} failed")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
