"""修正 GitHub 仓库的对外元信息。

三件事：
1. description —— 原来是乱码（写入时编码被破坏，成了字面问号）
2. topics —— 空数组，招聘方搜索时找不到
3. homepage —— 留空

用法：
    python tools/repo_meta.py --check     # 只看当前值
    python tools/repo_meta.py --apply     # 写入
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from pathlib import Path

REPO = "UwithCf/booking-system"
API = f"https://api.github.com/repos/{REPO}"

DESCRIPTION = (
    "校园自习室 / 实验室预约系统：Flask + SQLite，用一条带条件的原子 UPDATE 解决多进程抢座超卖，"
    "覆盖签到、超时释放、时段开关与 CSV 导出"
)

TOPICS = [
    "flask",
    "sqlite",
    "python",
    "booking-system",
    "rest-api",
    "concurrency",
    "pytest",
    "sql-injection",
    "vanilla-js",
]


def token() -> str:
    p = Path(os.environ.get("TEMP", "/tmp")) / ".gh_tok"
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    env = os.environ.get("GITHUB_TOKEN")
    if env:
        return env.strip()
    raise SystemExit("找不到 GitHub token")


def call(method: str, url: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token()}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "dsh")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    return json.loads(body) if body else {}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    cur = call("GET", API)
    print("当前仓库信息")
    print(f"  description: {cur.get('description')!r}")
    print(f"  topics     : {cur.get('topics')}")
    print(f"  homepage   : {cur.get('homepage')!r}")
    print(f"  private    : {cur.get('private')}  stars={cur.get('stargazers_count')}")

    if not args.apply:
        print("\n未加 --apply，不写任何东西")
        return 0

    print("\n写入 description ...")
    r = call("PATCH", API, {"description": DESCRIPTION})
    print(f"  -> {r.get('description')!r}")

    print("写入 topics ...")
    r = call("PUT", f"{API}/topics", {"names": TOPICS})
    print(f"  -> {r.get('names')}")

    print("\n复核")
    cur = call("GET", API)
    ok = cur.get("description") == DESCRIPTION and sorted(cur.get("topics") or []) == sorted(TOPICS)
    print(f"  description: {cur.get('description')!r}")
    print(f"  topics     : {cur.get('topics')}")
    print("结果:", "OK" if ok else "仍有偏差")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
