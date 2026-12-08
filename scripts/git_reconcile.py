# -*- coding: utf-8 -*-
"""本地工作区与远端 main 的逐文件对账（方案 P0-4）。

为什么需要
----------
本机 github.com 直连不通，`git fetch` 常年失败 → **本地 HEAD 长期落后**，
`git status` 会显示一堆"假改动"（其实是远端已更新）。推送工具走 API、
只上传差异，所以一直没出事，但没人能一眼看出"本地和远端到底差在哪"。

本脚本用 GitHub API 拉远端 main 的树，与本地**工作区实际内容**逐文件比对
git blob SHA，给出三类差异，并支持显式修复（从远端拉回覆盖）。

安全约定
--------
· 默认**只读**，只报告不改动。
· `--fix` 必须同时给 `--yes`；覆盖前会列出将被改动的文件。
· 只处理 git 跟踪范围内的文件（`git ls-files`），不碰未跟踪杂物。
· 不删除本地多出来的文件（删除是不可逆操作，交给人判断）。

用法
----
    python scripts/git_reconcile.py                 # 只报告
    python scripts/git_reconcile.py --fix --yes     # 报告并从远端拉回覆盖
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.github.com/repos/{repo}"


def git_blob_sha(data: bytes) -> str:
    """与 git 一致的 blob SHA（sha1("blob <len>\\0" + content)）。"""
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def get_token() -> str:
    out = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True, text=True, timeout=20, check=True).stdout
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1]
    raise RuntimeError("取不到 GitHub 凭据（git credential fill 无 password）")


def api(path: str, token: str, raw: bool = False):
    req = urllib.request.Request(
        API.format(repo=REPO) + path,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github.raw" if raw
                 else "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        data = resp.read()
    return data if raw else json.loads(data.decode("utf-8"))


def local_files() -> tuple[dict[str, str], list[str]]:
    """返回 (磁盘上存在的跟踪文件 → blob SHA, 跟踪但磁盘缺失的路径)。

    哈希必须走 `git hash-object --path=<rel>`：它会套用 autocrlf /
    .gitattributes 的过滤规则，与"这个文件提交后会变成什么"一致。直接读字节
    算 SHA 会把 CRLF 与 LF 的差异误报成"内容不同"（实测 15 个假差异）。
    """
    # 必须用 -z：默认输出会对非 ASCII 路径做八进制转义并加引号
    # （core.quotepath），直接当键用就匹配不上远端路径，中文文件名会全部
    # 误报成"本地缺失 + 远端独有"。
    raw = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                         capture_output=True, check=True).stdout
    out = [x.decode("utf-8") for x in raw.split(b"\0") if x]
    files: dict[str, str] = {}
    missing: list[str] = []
    for rel in out:
        p = ROOT / rel
        if not p.is_file():
            missing.append(rel)
            continue
        try:
            sha = subprocess.run(
                ["git", "hash-object", f"--path={rel}", str(p)],
                cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
            files[rel] = sha
        except (OSError, subprocess.CalledProcessError):
            continue
    return files, missing


def remote_files(token: str) -> dict[str, str]:
    ref = api("/git/ref/heads/main", token)
    commit = api(f"/git/commits/{ref['object']['sha']}", token)
    tree = api(f"/git/trees/{commit['tree']['sha']}?recursive=1", token)
    if tree.get("truncated"):
        raise RuntimeError("远端树被截断，无法安全对账")
    return {e["path"]: e["sha"] for e in tree.get("tree", [])
            if e.get("type") == "blob"}


_LINES: list[str] = []


def _emit(msg: str = "") -> None:
    print(msg)
    _LINES.append(msg)


def main() -> int:
    ap = argparse.ArgumentParser(description="本地工作区 ↔ 远端 main 对账")
    ap.add_argument("--repo", default="lzh745200/gwtool")
    ap.add_argument("--fix", action="store_true", help="从远端拉回覆盖差异文件")
    ap.add_argument("--yes", action="store_true", help="确认执行覆盖")
    ap.add_argument("--report", default="", help="把报告另存为 UTF-8 文件")
    args = ap.parse_args()
    global REPO
    REPO = args.repo

    token = get_token()
    loc, missing_on_disk = local_files()
    rem = remote_files(token)

    only_remote = sorted(set(rem) - set(loc) - set(missing_on_disk))
    only_local = sorted(set(loc) - set(rem))
    differ = sorted(p for p in set(loc) & set(rem) if loc[p] != rem[p])

    _emit(f"本地磁盘上存在的跟踪文件 {len(loc)} 个；远端 main {len(rem)} 个")
    _emit(f"  跟踪但磁盘缺失: {len(missing_on_disk)}")
    for p in missing_on_disk[:20]:
        _emit(f"    ! {p}")
    _emit(f"  仅远端有（本地未跟踪）: {len(only_remote)}")
    for p in only_remote[:10]:
        _emit(f"    - {p}")
    _emit(f"  仅本地有（远端缺）: {len(only_local)}")
    for p in only_local[:10]:
        _emit(f"    + {p}")
    _emit(f"  内容不同: {len(differ)}")
    for p in differ[:20]:
        _emit(f"    ~ {p}")

    if not (only_remote or only_local or differ or missing_on_disk):
        _emit("\n✓ 本地工作区与远端 main 完全一致")
        return 0

    if not args.fix:
        _emit("\n（只读模式：未做任何改动。需要修复请加 --fix --yes）")
        if args.report:
            Path(args.report).write_text("\n".join(_LINES), encoding="utf-8")
        return 1
    if not args.yes:
        _emit("\n✗ --fix 需要同时给 --yes（会覆盖本地文件）")
        return 2

    todo = sorted(set(only_remote) | set(differ) | set(missing_on_disk))
    _emit(f"\n即将从远端拉回覆盖 {len(todo)} 个文件：")
    for p in todo[:20]:
        _emit(f"    {p}")
    for p in todo:
        data = api(f"/contents/{p}?ref=main", token, raw=True)
        target = ROOT / p
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _emit(f"\n✓ 已同步 {len(todo)} 个文件（仅本地有的文件未删除，需人工判断）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
