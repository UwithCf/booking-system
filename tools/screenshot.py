"""用 Edge 的 DevTools 协议抓前端截图，供 README 使用。

为什么不用 Playwright：本机没装，而 Edge 自带 CDP，装一个 websockets 就够了。
为什么不用 `msedge --screenshot`：那个只能截「首屏原始页面」，
而我们要截的是「登录后、造好数据」的界面，必须能执行 JS。

截图按**元素边界裁剪**，不整页截：整页在 2 倍缩放下能到 15692px 高，
既超出图片查看器的解码上限，塞进 README 也看不清任何东西。

用法：
    python tools/screenshot.py --base http://127.0.0.1:5099 --out docs/images
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.demo_data import DEMO_ADMIN_PASSWORD  # noqa: E402


def find_edge() -> str:
    for path in EDGE_CANDIDATES:
        if Path(path).exists():
            return path
    found = shutil.which("msedge") or shutil.which("chrome")
    if found:
        return found
    raise SystemExit("找不到 Edge / Chrome 可执行文件")


class Session:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0

    async def send(self, method: str, **params):
        self.next_id += 1
        mid = self.next_id
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    async def eval(self, expr: str):
        result = await self.send(
            "Runtime.evaluate",
            expression=expr,
            awaitPromise=True,
            returnByValue=True,
        )
        return result.get("result", {}).get("value")

    async def wait_js(self, expr: str, timeout: float = 25.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if await self.eval(expr):
                return True
            await asyncio.sleep(0.25)
        raise RuntimeError(f"等待超时: {expr}")

    async def box_of(self, selector: str):
        """返回元素在页面坐标系里的位置，供裁剪用。"""
        return await self.eval(
            f"""
            (() => {{
              const el = document.querySelector({json.dumps(selector)});
              if (!el) return null;
              const r = el.getBoundingClientRect();
              return {{x: r.x + scrollX, y: r.y + scrollY, w: r.width, h: r.height}};
            }})()
            """
        )

    async def shot_el(self, selector: str, out: Path, pad: int = 16, scale: float = 2.0):
        box = await self.box_of(selector)
        if not box:
            raise RuntimeError(f"找不到元素: {selector}")
        await self.send(
            "Page.captureScreenshot",
            format="png",
            captureBeyondViewport=True,
            clip={
                "x": max(0, box["x"] - pad),
                "y": max(0, box["y"] - pad),
                "width": box["w"] + pad * 2,
                "height": box["h"] + pad * 2,
                "scale": scale,
            },
        )
        data = await self._last_data
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(data))
        w = int((box["w"] + pad * 2) * scale)
        h = int((box["h"] + pad * 2) * scale)
        print(f"  {out.name}: {w}x{h} ({out.stat().st_size // 1024} KB)")

    async def capture_el(self, selector: str, out: Path, pad: int = 16, scale: float = 2.0):
        box = await self.box_of(selector)
        if not box:
            raise RuntimeError(f"找不到元素: {selector}")
        res = await self.send(
            "Page.captureScreenshot",
            format="png",
            captureBeyondViewport=True,
            clip={
                "x": max(0, box["x"] - pad),
                "y": max(0, box["y"] - pad),
                "width": box["w"] + pad * 2,
                "height": box["h"] + pad * 2,
                "scale": scale,
            },
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(res["data"]))
        w = int((box["w"] + pad * 2) * scale)
        h = int((box["h"] + pad * 2) * scale)
        print(f"  {out.name}: {w}x{h} ({out.stat().st_size // 1024} KB)")

    async def login(self, base: str, user: str, password: str):
        await self.send("Page.navigate", url=f"{base}/")
        await self.wait_js("document.readyState === 'complete'")
        await asyncio.sleep(0.8)
        await self.eval(
            f"""
            (() => {{
              const form = document.querySelector('#auth-view form');
              form.querySelector('[name=student_no]').value = {json.dumps(user)};
              form.querySelector('[name=password]').value = {json.dumps(password)};
              form.dispatchEvent(new Event('submit', {{cancelable: true, bubbles: true}}));
              return true;
            }})()
            """
        )
        await self.wait_js("!document.querySelector('#main-view').classList.contains('hidden')")


async def main_async(base: str, out: Path) -> int:
    edge = find_edge()
    profile = Path(tempfile.mkdtemp(prefix="dsh-shot-"))
    port = 9333
    proc = subprocess.Popen(
        [
            edge,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # 注意：要用「页面 target」的 ws 地址，而不是 /json/version 返回的
        # 浏览器级地址——后者没有 Page/Runtime 域，会报 Page.enable not found。
        ws_url = None
        for _ in range(60):
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2)
                pages = [t for t in json.loads(raw.read()) if t.get("type") == "page"]
                if pages:
                    ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not ws_url:
            raise SystemExit("Edge 调试端口没起来")

        async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
            page = Session(ws)
            await page.send("Page.enable")
            await page.send("Runtime.enable")
            await page.send(
                "Emulation.setDeviceMetricsOverride",
                width=1180,
                height=900,
                deviceScaleFactor=2,
                mobile=False,
            )

            print("1/4 登录页")
            # 登录卡片是定宽拉伸的（max-width: 1080 的容器里），1180 宽下会拖出
            # 一大片右侧空白，缩到手机宽度截出来才像真实登录界面。
            await page.send(
                "Emulation.setDeviceMetricsOverride",
                width=520,
                height=820,
                deviceScaleFactor=2,
                mobile=False,
            )
            await page.send("Page.navigate", url=f"{base}/")
            await page.wait_js("document.readyState === 'complete'")
            await page.wait_js("!document.querySelector('#auth-view').classList.contains('hidden')")
            await asyncio.sleep(1.0)
            # #auth-view 自己就是那张卡片（class="card"），不是它的子元素
            await page.capture_el("#auth-view", out / "login.png", scale=2.0)

            print("2/4 时段网格（学生视角）")
            await page.send(
                "Emulation.setDeviceMetricsOverride",
                width=1180,
                height=900,
                deviceScaleFactor=2,
                mobile=False,
            )
            await page.login(base, "2023010101", "pass12345")
            await asyncio.sleep(1.8)
            await page.capture_el("#main-view > .card", out / "grid.png", scale=1.6)

            print("3/4 我的预约")
            await asyncio.sleep(0.4)
            # 连标题和状态筛选一起截，否则看图的人不知道这堆卡片是什么
            await page.capture_el(
                "#main-view > .card:nth-of-type(2)", out / "bookings.png", scale=1.8
            )

            print("4/4 管理端")
            await page.eval("api('/api/logout', {method: 'POST'}).catch(() => {})")
            await asyncio.sleep(0.5)
            await page.login(base, "admin", DEMO_ADMIN_PASSWORD)
            await page.wait_js(
                "document.querySelectorAll('#admin-rooms .admin-room').length > 0",
                timeout=25,
            )
            await asyncio.sleep(1.2)
            await page.capture_el("#admin-card", out / "admin.png", scale=1.6)
            await page.capture_el("#admin-query-card", out / "admin-query.png", scale=1.6)

        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="抓 README 截图")
    parser.add_argument("--base", default="http://127.0.0.1:5099")
    parser.add_argument("--out", default=str(_ROOT / "docs" / "images"))
    args = parser.parse_args()
    return asyncio.run(main_async(args.base, Path(args.out)))


if __name__ == "__main__":
    raise SystemExit(main())
