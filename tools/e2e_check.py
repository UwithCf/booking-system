"""端到端验证：真实 HTTP 打真实 WSGI 服务器。

为什么不走 Flask 测试客户端：测试客户端不经过真正的 HTTP 栈和 JSON
序列化路径，有些问题只有真打才能看出来（比如中文转义、响应头、会话
cookie 属性）。

**为什么自带服务器和临时数据库**：这个脚本最初直接打 `127.0.0.1:5000`
上的开发服务器，副作用是往开发库写数据、还会把管理员密码改掉。结果是
脚本只能跑一次 —— 第二次跑就卡在「管理员登录 401」，看起来像系统坏了，
实际是脚本自己把环境弄脏了。检查脚本必须能反复运行、不污染任何人的
环境，所以这里自己起服务、自己建临时库、跑完就删。

用法：
    python tools/e2e_check.py
"""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import timedelta
from http.cookiejar import CookieJar
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.clock import local_today  # noqa: E402

# seed.py 不再写死 admin12345：e2e 用环境变量指定一个已知初始密码，
# 登录后立即改掉，才能验证真实的「首次登录强制改密」路径。
INITIAL_ADMIN_PASSWORD = "e2e-initial-password-123"
FIRST_CHANGE_PASSWORD = "newpass12345"
SECOND_CHANGE_PASSWORD = "newpass12345x"


def _free_port() -> int:
    """向系统要一个当前空闲的端口。

    硬编码 5000 的坏处不只是端口冲突：如果开发服务器正好开着，脚本就会
    静默地去打那个实例的数据库，而使用者以为它在测临时环境。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, db_path: Path, port: int) -> None:
        self.db_path = db_path
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> Server:
        env = {
            "PYTHONIOENCODING": "utf-8",
            "BOOKING_DB": str(self.db_path),
            "BOOKING_SECRET": "e2e-fixed-secret-not-for-production",
            "BOOKING_ADMIN_PASSWORD": INITIAL_ADMIN_PASSWORD,
            "PORT": str(self.port),
            "HOST": "127.0.0.1",
        }
        full_env = {**os.environ, **env}
        seed = subprocess.run(
            [sys.executable, str(_ROOT / "scripts" / "seed.py"), "--db", str(self.db_path)],
            env=full_env,
            capture_output=True,
        )
        # 种子脚本失败必须当场报出来。以前用 Popen + wait 丢掉返回码，
        # 结果建库失败后服务器照样起来（只是没有管理员），脚本卡在一个
        # 莫名其妙的「登录 401」上，排查方向完全跑偏。
        if seed.returncode != 0:
            raise RuntimeError(
                "初始化数据库失败：\n"
                + seed.stdout.decode("utf-8", "replace")
                + seed.stderr.decode("utf-8", "replace")
            )
        self.proc = subprocess.Popen(
            [sys.executable, str(_ROOT / "run.py")],
            cwd=str(_ROOT),
            env=full_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # 等服务器真的能应答，而不是 sleep 一个拍脑袋的秒数
        for _ in range(100):
            try:
                urllib.request.urlopen(self.base + "/health", timeout=0.5).read()
                return self
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("服务器启动失败，检查 run.py 是否可运行") from None
                time.sleep(0.1)
        raise RuntimeError("服务器 10 秒内没有就绪")

    def __exit__(self, *exc) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def main() -> int:
    counts = {"ok": 0, "fail": 0}

    def check(cond: bool, msg: str) -> None:
        if cond:
            counts["ok"] += 1
            print(f"  PASS  {msg}")
        else:
            counts["fail"] += 1
            print(f"  FAIL  {msg}")

    tmpdir = tempfile.mkdtemp(prefix="booking-e2e-")
    db_path = Path(tmpdir) / "e2e.sqlite3"
    try:
        _run(db_path, check)
    finally:
        # 临时库连同 wal/shm 一起删掉。留着只会越积越多，而且里面
        # 有真实密码哈希，没有任何理由留在磁盘上。
        shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"\n结果: {counts['ok']} passed, {counts['fail']} failed")
    return 0 if counts["fail"] == 0 else 1


def _run(db_path: Path, check) -> None:
    with Server(db_path, _free_port()) as srv:
        base = srv.base
        # 每个「身份」用独立的 cookie jar，模拟不同的浏览器
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

        def call(method: str, path: str, body: dict | None = None, op=None) -> tuple[int, dict]:
            op = op or opener
            data = None
            headers = {}
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"
            req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
            try:
                with op.open(req) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        print("[1] 管理员登录")
        st, body = call(
            "POST", "/api/login", {"student_no": "admin", "password": INITIAL_ADMIN_PASSWORD}
        )
        check(
            st == 200 and body["data"]["is_admin"] and body["data"]["must_change_password"] is True,
            f"登录 status={st}，首次改密标记={body.get('data', {}).get('must_change_password')}",
        )

        print("[1b] 首次登录必须改密后才能用业务接口")
        st, _ = call("GET", "/api/admin/rooms")
        check(st == 403, f"改密前管理端 -> {st}")
        st, body = call(
            "POST",
            "/api/password",
            {"old_password": INITIAL_ADMIN_PASSWORD, "new_password": FIRST_CHANGE_PASSWORD},
        )
        check(st == 200, f"首次改密 status={st}")
        st, body = call("GET", "/api/me")
        check(
            st == 200 and body["data"]["must_change_password"] is False,
            f"改密后标记已清除 -> {st}",
        )

        print("[2] 房间列表（管理端含停用）")
        st, body = call("GET", "/api/admin/rooms")
        rooms = body.get("data") or []
        check(st == 200 and len(rooms) >= 4, f"管理端房间数={len(rooms)}")
        if not rooms:
            print("无法继续：没有房间数据")
            return 1
        room = rooms[0]

        print("[3] 造 6 条预约用于分页")
        made = []
        day = (local_today() + timedelta(days=1)).isoformat()
        for period in range(8, 14):
            st, body = call(
                "POST",
                "/api/bookings",
                {"room_id": room["id"], "day": day, "period": period},
            )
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
        for q, want in [
            ("per_page=0", 400),
            ("per_page=101", 400),
            ("page=0", 400),
            ("page=abc", 400),
        ]:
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
        day = (local_today() + timedelta(days=2)).isoformat()
        st, body = call(
            "POST",
            "/api/bookings",
            {"room_id": room["id"], "day": day, "period": 10},
        )
        check(st == 404 and body["code"] == "room_not_found", f"新预约被拒 status={st}")

        print("[8] 老预约还在，且能取消")
        st, body = call("GET", "/api/bookings?all=1&per_page=100")
        check(body["data"]["total"] == 6, f"历史仍为 {body['data']['total']}")
        st, _ = call("DELETE", f"/api/bookings/{made[0]}")
        check(st == 200, "取消成功")

        print("[9] 恢复房间后可再约")
        st, body = call("POST", f"/api/admin/rooms/{room['id']}/active", {"active": True})
        check(st == 200 and body["data"]["active"] is True, "恢复成功")
        st, _ = call(
            "POST",
            "/api/bookings",
            {"room_id": room["id"], "day": day, "period": 10},
        )
        check(st == 201, f"恢复后预约 status={st}")

        print("[10] 非管理员不能改房间状态")
        # 用独立 opener：共用管理员会话的话，请求会以管理员身份发出，
        # 403 断言就变成了「什么都没验证」。
        anon = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        st, _ = call(
            "POST",
            "/api/register",
            {"student_no": "2029001", "name": "路人", "password": "password123"},
            op=anon,
        )
        check(st == 201, f"注册普通用户 status={st}")
        st, _ = call(
            "POST",
            f"/api/admin/rooms/{room['id']}/active",
            {"active": False},
            op=anon,
        )
        check(st == 403, f"普通用户 -> {st}")

        print("[11] 修改密码")
        st, _ = call(
            "POST",
            "/api/password",
            {"old_password": FIRST_CHANGE_PASSWORD, "new_password": SECOND_CHANGE_PASSWORD},
        )
        check(st == 200, f"改密 status={st}")

        # 原密码错时必须拒绝，且必须是 400 而不是 401——401 表示「没登录」，
        # 用户此刻明明登录着，只是原密码打错一个字，不该被任何「401 跳登录页」
        # 的逻辑踢下线。
        st, body = call(
            "POST",
            "/api/password",
            {"old_password": "wrongpass", "new_password": "another12345"},
        )
        check(
            st == 400 and body["code"] == "old_password_wrong",
            f"原密码错 -> {st}/{body.get('code')}",
        )

        st, body = call(
            "POST",
            "/api/password",
            {"old_password": SECOND_CHANGE_PASSWORD, "new_password": "short"},
        )
        check(st == 400 and body["code"] == "weak_password", f"新密码过短 -> {st}")

        fresh = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        st, _ = call(
            "POST",
            "/api/login",
            {"student_no": "admin", "password": SECOND_CHANGE_PASSWORD},
            op=fresh,
        )
        check(st == 200, f"用新密码登录 -> {st}")

        print("[12] 安全响应头与健康检查")
        req = urllib.request.Request(base + "/health")
        with urllib.request.urlopen(req) as r:
            h = r.headers
            body = json.loads(r.read().decode("utf-8"))
            check(r.status == 200 and body["database"] == "ok", f"health -> {body}")
        check(h.get("X-Content-Type-Options") == "nosniff", "nosniff 头在")
        check(h.get("X-Frame-Options") == "DENY", "X-Frame-Options 头在")

        print("[13] 中文不被转义")
        req = urllib.request.Request(base + "/api/rooms")
        with urllib.request.urlopen(req) as r:
            raw = r.read()
        check("实验楼".encode() in raw, "响应里是原样中文")

        print("[14] 预约不会被提前释放")
        st, body = call("GET", "/api/bookings?all=1&per_page=100")
        future = [b for b in body["data"]["items"] if b["status"] == "confirmed"]
        check(len(future) >= 1, f"仍有 {len(future)} 条待用预约（未被超时任务误删）")

        print("[15] 关闭一个从没人约过的日期")
        # 缺陷 A 的原始复现路径：slot 行是懒创建的，直接 UPDATE 会
        # 影响 0 行却返回成功。必须验证「关完之后真的约不上」。
        #
        # 时段数按房间自己的营业时间算，不能写死 14：`rooms[0]` 是按
        # `kind, name` 排序后的第一个，可能是实验楼那种 08:00-18:00 的
        # 房间（10 个时段），写死 14 会让这条检查假失败。
        expected_slots = room["close_period"] - room["open_period"]
        close_day = (local_today() + timedelta(days=3)).isoformat()
        st, body = call(
            "POST",
            "/api/admin/slots/close",
            {"room_id": room["id"], "day": close_day},
        )
        check(
            st == 200 and body["data"]["closed"] == expected_slots,
            f"关闭 status={st} closed={body.get('data', {}).get('closed')}"
            f"（应为 {expected_slots}）",
        )
        st, body = call(
            "POST",
            "/api/bookings",
            {"room_id": room["id"], "day": close_day, "period": 10},
        )
        check(st == 409 and body["code"] == "slot_closed", f"关后预约被拒 -> {st}")

        st, body = call("GET", f"/api/availability?day={close_day}")
        target = next(r for r in body["data"]["rooms"] if r["room_id"] == room["id"])
        check(all(s["closed"] for s in target["slots"]), "网格显示为已关闭")

        print("[16] 重新开放后可以再约")
        st, body = call(
            "POST",
            "/api/admin/slots/open",
            {"room_id": room["id"], "day": close_day},
        )
        check(
            st == 200 and body["data"]["closed"] == expected_slots,
            f"开放 status={st} 解开 {body.get('data', {}).get('closed')} 个",
        )
        st, _ = call(
            "POST",
            "/api/bookings",
            {"room_id": room["id"], "day": close_day, "period": 10},
        )
        check(st == 201, f"开放后可约 -> {st}")

        print("[17] 预约策略读写")
        st, body = call("GET", "/api/admin/settings")
        d = body["data"]
        check(st == 200 and d["max_advance_days"] >= 1, f"读策略 -> {d.get('max_advance_days')}")
        check("limits" in d, "带取值范围")

        st, body = call(
            "POST",
            "/api/admin/settings",
            {"max_advance_days": 2, "hold_minutes": 45},
        )
        check(
            st == 200 and body["data"]["hold_minutes"] == 45,
            f"写策略 -> {st}/{body.get('data', {}).get('hold_minutes')}",
        )

        st, body = call("GET", "/api/days")
        check(len(body["data"]) == 3, f"日期数随策略变化 -> {len(body['data'])}")

        # 调小之后，原本合法的远期日期要立刻被拒
        st, body = call(
            "POST",
            "/api/bookings",
            {
                "room_id": room["id"],
                "day": (local_today() + timedelta(days=5)).isoformat(),
                "period": 11,
            },
        )
        check(st == 400 and body["code"] == "too_far", f"超期预约被拒 -> {st}")

        for payload, want in [
            ({"max_advance_days": 0}, 400),
            ({"hold_minutes": 9999}, 400),
        ]:
            st, _ = call("POST", "/api/admin/settings", payload)
            check(st == want, f"{payload} -> {st}")

        # 改回默认值，免得影响后面的检查
        call("POST", "/api/admin/settings", {"max_advance_days": 7, "hold_minutes": 30})

        print("[18] 405 / 413 也走 JSON 错误格式")
        # 前端所有请求都先 res.json()。服务器要是返回 Flask 默认的 HTML
        # 错误页，前端解析会抛异常，用户看到「服务器返回了无法解析的内容」
        # ——把真正的原因（方法不对 / 请求体太大）完全盖住了。
        st, body = call("DELETE", "/api/rooms")
        check(st == 405 and body["code"] == "http_405", f"405 -> {st}/{body.get('code')}")

        st, body = call(
            "POST",
            "/api/login",
            {"student_no": "x" * 100000, "password": "y"},
        )
        check(st == 413 and body["code"] == "http_413", f"413 -> {st}/{body.get('code')}")

        print("[19] 管理端全量预约查询")
        st, body = call("GET", "/api/admin/bookings?per_page=100")
        d = body["data"]
        check(st == 200, f"查询 status={st}")
        check(d["total"] >= 1, f"total={d['total']}")
        first = d["items"][0]
        # 管理端要能一眼看出「谁约的、约的哪儿」，所以这几列必须齐全。
        # 少了 student_no / user_name，管理员还得拿 id 去别的表里对。
        for key in ("code", "day", "period", "room_name", "student_no", "user_name", "status"):
            check(key in first, f"字段 {key} 在")

        print("[20] 查询筛选条件")
        st, body = call("GET", "/api/admin/bookings?status=cancelled&per_page=100")
        items = body["data"]["items"]
        check(
            all(b["status"] == "cancelled" for b in items),
            f"status 筛选生效（{len(items)} 条 cancelled）",
        )

        st, body = call("GET", f"/api/admin/bookings?day={day}&per_page=100")
        check(all(b["day"] == day for b in body["data"]["items"]), "day 筛选生效")

        st, body = call("GET", f"/api/admin/bookings?room_id={room['id']}&per_page=100")
        check(all(b["room_id"] == room["id"] for b in body["data"]["items"]), "room_id 筛选生效")

        # 关键字要能同时命中预约码和学号：管理员手里可能只有其中一样
        code = first["code"]
        st, body = call("GET", f"/api/admin/bookings?q={code}")
        check(body["data"]["total"] == 1, f"按预约码搜到 {body['data']['total']} 条")
        st, body = call("GET", f"/api/admin/bookings?q={first['student_no']}")
        check(body["data"]["total"] >= 1, f"按学号搜到 {body['data']['total']} 条")

        st, _ = call("GET", "/api/admin/bookings?status=not_a_status")
        check(st == 400, f"非法 status -> {st}")

        st, _ = call("GET", "/api/admin/bookings?room_id=abc")
        check(st == 400, f"非法 room_id -> {st}")

        st, _ = call("GET", "/api/admin/bookings?per_page=101")
        check(st == 400, f"per_page 超限 -> {st}")

        print("[21] CSV 导出")
        req = urllib.request.Request(base + "/api/admin/bookings.csv")
        with opener.open(req) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            disp = r.headers.get("Content-Disposition", "")
            cache = r.headers.get("Cache-Control", "")
        # BOM 必须是最前面三个字节，否则 Excel 在中文 Windows 上按 GBK
        # 解释，打开就是乱码。
        check(raw.startswith(b"\xef\xbb\xbf"), "CSV 带 UTF-8 BOM")
        check("text/csv" in ctype, f"Content-Type={ctype}")
        check("attachment" in disp, "是附件下载")
        check("filename*=UTF-8''" in disp, "文件名带 UTF-8 编码声明")
        check("no-store" in cache, f"不可缓存 Cache-Control={cache}")

        text = raw.decode("utf-8-sig")
        lines = text.splitlines()
        check(len(lines) >= 2, f"CSV 有 {len(lines)} 行（表头 + 数据）")
        check("预约码" in lines[0], f"表头是中文：{lines[0][:40]}")

        # 导出的行数要和筛选后的总数对得上，否则「导出全部」会悄悄丢数据
        st, body = call("GET", "/api/admin/bookings?per_page=1")
        total = body["data"]["total"]
        check(len(lines) - 1 == total, f"导出行数 {len(lines) - 1} == 总数 {total}")

        print("[22] CSV 注入防护")
        # 注册一个名字就是公式的用户，再看导出里它有没有被中和。
        evil = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        call(
            "POST",
            "/api/register",
            {"student_no": "2029002", "name": "=1+1", "password": "password123"},
            op=evil,
        )
        # 用「明天 + 房间当前可约的某个时段」：前面几步已经把 day 里的
        # 部分时段占掉了，写死 period=20 会撞上「超出营业时间」或「已满」，
        # 于是测试自己失败、看起来像功能坏了。这里从 availability 里挑一个
        # 真正空着的时段。
        st, avail = call("GET", f"/api/availability?day={day}")
        target = next(r for r in avail["data"]["rooms"] if r["room_id"] == room["id"])
        # 字段是 `full` / `closed` / `mine`（见 availability() 返回的格子结构），
        # 没有 `available` —— 写成它只会拿到 KeyError，把「功能坏了」和
        # 「测试写错了」混在一起。
        free = next(
            s["period"]
            for s in target["slots"]
            if not s["full"] and not s["closed"] and not s["mine"]
        )
        st, _ = call(
            "POST", "/api/bookings", {"room_id": room["id"], "day": day, "period": free}, op=evil
        )
        check(st == 201, f"恶意用户名用户的预约 status={st}")

        with opener.open(urllib.request.Request(base + "/api/admin/bookings.csv")) as r:
            text = r.read().decode("utf-8-sig")
        # 关键：不能出现「裸」的公式单元格。加前缀单引号之后是 '=1+1。
        # 用 csv 模块解析而不是 split(",")：姓名里带逗号时按逗号切会错位，
        # 而且引号内的逗号本来是合法的。
        rows = list(csv.reader(io.StringIO(text)))
        cells = [cell for row in rows[1:] for cell in row]
        check("'=1+1" in cells, "公式开头的单元格已被加上单引号")
        check("=1+1" not in cells, "不存在未中和的公式单元格")

        print("[23] 签到端点")
        # 这里只验确定性的三条分支。**成功的签到没法在 e2e 里造**：
        # 接口不允许约「今天已开始的时段」，而签到窗口是「开始前 15 分钟
        # 到开始后宽限期」—— 想命中窗口就得等到整点前 15 分钟，会让脚本
        # 每天大部分时间都失败。成功路径由 tests/test_api.py 里注入 now
        # 的单元测试覆盖（test_check_in_succeeds_inside_window 等）。
        st, body = call("POST", f"/api/bookings/{made[1]}/checkin")
        # too_early 属于「请求本身不合法」→ 400（见 factory.py 的
        # _BAD_REQUEST 集合），不是 409：409 留给「状态冲突」。
        check(
            st == 400 and body["code"] == "too_early",
            f"明天 9 点的预约现在签到 -> {st}/{body.get('code')}",
        )

        # 第 8 步已经取消掉 made[0]，签到必须拒绝
        st, body = call("POST", f"/api/bookings/{made[0]}/checkin")
        check(
            st == 409 and body["code"] == "not_checkinable",
            f"已取消的预约签到 -> {st}/{body.get('code')}",
        )

        # 别人的预约要报「不存在」，不能泄露「存在但不属于你」
        st, body = call("POST", f"/api/bookings/{made[1]}/checkin", op=evil)
        check(
            st == 404 and body["code"] == "not_found",
            f"替别人签到 -> {st}/{body.get('code')}",
        )

        # 未登录不能签到
        anon2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        st, body = call("POST", f"/api/bookings/{made[1]}/checkin", op=anon2)
        check(st == 401, f"未登录签到 -> {st}")

        print("[24] 前端静态资源")
        with urllib.request.urlopen(base + "/") as r:
            html = r.read().decode("utf-8")
        with urllib.request.urlopen(base + "/static/app.js") as r:
            js = r.read().decode("utf-8")
        with urllib.request.urlopen(base + "/static/style.css") as r:
            css = r.read().decode("utf-8")
        check(
            html.count('minlength="8"') >= 2,
            "注册/改密输入框带 minlength=8",
        )
        check(
            'id="toast"' in html and 'role="status"' in html and 'aria-live="polite"' in html,
            "toast 带 role/aria-live 语义",
        )
        check(
            'role="tablist"' in html
            and html.count('role="tab"') >= 2
            and html.count("aria-selected=") >= 2
            and 'role="tabpanel"' in html,
            "登录/注册 tab 带 ARIA 角色与选中状态",
        )
        check(
            "/api/admin/bookings.csv" in js
            and "window.location.assign" not in js
            and "Content-Type" in js
            and "URL.createObjectURL" in js,
            "CSV 导出使用 fetch + blob 而不是整页导航",
        )
        check(
            "resetClientData" in js and "sessionEpoch" in js,
            "退出/切换账号会清理客户端数据并丢弃过期响应",
        )
        check(
            "querySeq" in js and "refreshSeq" in js and "closeDayAuto" in js,
            "查询/刷新防乱序且保留管理员已选停用日期",
        )
        check(
            "flex-wrap: wrap" in css and "overflow-wrap: anywhere" in css,
            "窄屏顶部栏允许换行且文本可断行",
        )


if __name__ == "__main__":
    sys.exit(main())
