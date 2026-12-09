"""用 Gitee OAuth 密码模式换 access_token，并把仓库改为公开。

背景：`shi-yuanxiang/booking-system` 匿名访问 403 / git-upload-pack 401，
而同账号另外两个库匿名 200 —— 说明是这个库被建成了私有（Gitee 新建仓库
默认私有），不是被平台屏蔽。带凭据的 git push 一直正常，所以凭据是有效的，
只是缺一个 access_token 来调 API 改可见性。

用法：
    python tools/gitee_public.py            # 只查询当前状态
    python tools/gitee_public.py --apply    # 改成公开

凭据从 git credential 体系读，不落盘、不打印。
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

OWNER = "shi-yuanxiang"
REPO = "booking-system"
SHOW = f"{OWNER}/{REPO}"


def credential() -> tuple[str, str]:
    payload = "protocol=https\nhost=gitee.com\n\n"
    out = subprocess.run(
        ["git", "credential", "fill"],
        input=payload.encode(),
        capture_output=True,
        timeout=30,
        check=True,
    ).stdout.decode("utf-8", "replace")
    user = pwd = ""
    for line in out.splitlines():
        if line.startswith("username="):
            user = line.split("=", 1)[1]
        elif line.startswith("password="):
            pwd = line.split("=", 1)[1]
    if not (user and pwd):
        raise SystemExit("读不到 gitee 凭据，请先 git push 一次让凭据管理器记住密码")
    return user, pwd


def post_form(url: str, fields: dict[str, str]) -> tuple[int, dict]:
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "booking-system-tool")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def api(method: str, path: str, token: str, fields: dict[str, str] | None = None):
    url = f"https://gitee.com/api/v5{path}"
    data = None
    if fields:
        data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "booking-system-tool")
    if data:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Authorization", f"token {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:400]}


def main() -> int:
    apply = "--apply" in sys.argv
    user, pwd = credential()

    status, tok = post_form(
        "https://gitee.com/oauth/token",
        {
            "grant_type": "password",
            "username": user,
            "password": pwd,
            "client_id": "",  # 密码模式在 Gitee 上不需要 client_id
        },
    )
    if status != 200 or "access_token" not in tok:
        print(f"换 token 失败: HTTP {status}")
        print(json.dumps(tok, ensure_ascii=False)[:400])
        print(
            "\n如果返回 invalid_client，说明 Gitee 关闭了密码模式，"
            "那就只能到网页端 Settings → 仓库设置 → 开源/私有 手动切换。"
        )
        return 1

    token = tok["access_token"]
    print(f"拿到 access_token（{len(token)} 字符，有效期 {tok.get('expires_in')} 秒）")

    status, repo = api("GET", f"/repos/{SHOW}", token)
    print(f"GET /repos/{SHOW} -> {status}")
    if status != 200:
        print(json.dumps(repo, ensure_ascii=False)[:400])
        return 1
    print(f"  private={repo.get('private')}  public={repo.get('public')}")

    if repo.get("private") is False:
        print("  已经是公开库，无需改动")
        return 0

    if not apply:
        print("\n当前是私有库。加 --apply 执行改成公开。")
        return 0

    status, updated = api("PATCH", f"/repos/{SHOW}", token, {"private": "false"})
    print(f"PATCH /repos/{SHOW} (private=false) -> {status}")
    if status == 200:
        print(f"  现在 private={updated.get('private')} public={updated.get('public')}")
        Path("instance/gitee_repo.json").write_text(
            json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    else:
        print(json.dumps(updated, ensure_ascii=False)[:400])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
