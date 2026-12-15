"""修正 GitHub 仓库的对外元信息。

作品集能不能被人搜到，全看这三项：description、topics、homepage。
默认值在多个仓库之间是各自独立的，所以这里用一张表统一维护。

用法：
    python tools/repo_meta.py             # 只看当前值（默认只读）
    python tools/repo_meta.py --apply     # 写入并复核
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from pathlib import Path

OWNER = "UwithCf"

REPOS = {
    "booking-system": {
        "description": (
            "校园自习室 / 实验室预约系统：Flask + SQLite，用一条带条件的原子 UPDATE 解决多进程抢座超卖，"
            "覆盖签到、超时释放、时段开关与 CSV 导出"
        ),
        "homepage": "",
        "topics": [
            "flask",
            "sqlite",
            "python",
            "booking-system",
            "rest-api",
            "concurrency",
            "pytest",
            "sql-injection",
            "vanilla-js",
        ],
    },
    "campus-rag": {
        "description": (
            "校园知识库问答助手：零第三方依赖的 RAG，手写 BM25 + LSA 双路召回与 RRF 融合，"
            "带查询改写、多轮追问、置信度拒答和引用溯源"
        ),
        "homepage": "",
        "topics": [
            "rag",
            "retrieval-augmented-generation",
            "bm25",
            "lsa",
            "python",
            "information-retrieval",
            "llm",
            "zero-dependency",
        ],
    },
}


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


def api(repo: str) -> str:
    return f"https://api.github.com/repos/{OWNER}/{repo}"


def show(repo: str, cur: dict) -> None:
    print(f"[{repo}]")
    print(f"  description: {cur.get('description')!r}")
    print(f"  topics     : {cur.get('topics')}")
    print(f"  homepage   : {cur.get('homepage')!r}")
    print(f"  private    : {cur.get('private')}  stars={cur.get('stargazers_count')}")


def apply_one(repo: str, want: dict) -> bool:
    base = api(repo)
    print(f"[{repo}] 写入 description / homepage ...")
    got = call("PATCH", base, {"description": want["description"], "homepage": want["homepage"]})
    print(f"  -> {got.get('description')!r}")
    print(f"[{repo}] 写入 topics ...")
    got = call("PUT", f"{base}/topics", {"names": want["topics"]})
    print(f"  -> {got.get('names')}")
    return True


def verify(repo: str, want: dict) -> bool:
    cur = call("GET", api(repo))
    desc_ok = cur.get("description") == want["description"]
    topics_ok = sorted(cur.get("topics") or []) == sorted(want["topics"])
    print(
        f"[{repo}] 复核: description={'OK' if desc_ok else '偏差'} "
        f"topics={'OK' if topics_ok else '偏差'}"
    )
    if not desc_ok:
        print(f"  实际: {cur.get('description')!r}")
    if not topics_ok:
        print(f"  实际: {cur.get('topics')}")
    return desc_ok and topics_ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--repo", choices=sorted(REPOS), help="只处理某一个仓库")
    args = parser.parse_args()

    targets = [args.repo] if args.repo else sorted(REPOS)

    for repo in targets:
        cur = call("GET", api(repo))
        show(repo, cur)
        print()

    if not args.apply:
        print("未加 --apply，不写任何东西")
        return 0

    for repo in targets:
        apply_one(repo, REPOS[repo])
        print()

    print("复核")
    results = [verify(repo, REPOS[repo]) for repo in targets]
    print("结果:", "全部一致" if all(results) else "仍有偏差")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
