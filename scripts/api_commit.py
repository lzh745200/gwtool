# -*- coding: utf-8 -*-
"""GitHub API 提交工具：当 github.com:443 被阻断时，改用 api.github.com
创建 blob/tree/commit 并更新分支引用（等效 git push）。

用法：python scripts/api_commit.py <message> <file1> [file2 ...] [--tag=vX.Y.Z]
      python scripts/api_commit.py <message> --auto [--tag=vX.Y.Z]
      --auto：自动比对远端 main，只上传新增/变更的文件（推荐）。
      给出 --tag 时在推送后把该标签移到新提交，用于触发 Release 构建。
凭据：复用 Git Credential Manager 已缓存令牌（git credential fill）。
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import subprocess
import sys
import time
from pathlib import Path

REPO = "lzh745200/gwtool"
API_HOST = "api.github.com"

# 本地产物与虚拟环境，绝不能上传（与 .gitignore 保持一致）。
# 深探修复（2026-09-13）：此前 SKIP_DIRS 漏掉 .venv64/.convlib/.zcode/
# .workbuddy 与 packs/，--auto 会把 3.7 万个环境文件（含 740MB 模型包，
# 超 GitHub 100MB 单文件上限）全部读入比对并逐个上传，永久卡死且污染仓库。
#
# 二次事故（2026-09-22）：改用 --distpath dist_new/--workpath build_new 绕开
# "沙箱不允许删 dist/" 后，**同样的事故原地复现** —— 精确集合匹配挡不住新目录名，
# 420 个产物文件（含整个 Qt 运行时）被逐个上传，只能中途 kill。
# 教训：靠"人工维护一份与 .gitignore 相同的目录名清单"必然漂移（.gitignore 已改、
# 这里没改就是一次全量污染）。故改为**前缀匹配**，任何 build*/dist*/ 变体自动覆盖。
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".ruff_cache",
             "node_modules", ".qoder", "wheels_aarch64", "dist_samples",
             ".convlib", ".zcode", ".workbuddy", "packs", "backups",
             "Data", "attachments", "install_test"}

# 前缀匹配的目录名：build/ build_new/ dist/ dist_new/ dist_old/ .venv/ .venv64/ …
# 注意 "buildings" 这类同前缀目录会被误伤，故要求前缀后紧跟结尾或分隔符（见 _is_skipped）。
SKIP_DIR_PREFIXES = (".venv", "build", "dist")

# 文件级忽略（目录名过滤覆盖不到的单文件），与 .gitignore 同步
SKIP_FILE_PATTERNS = ("*.pyc", "*.tmp", "*.log", ".coverage", "m1.pdf", "probe.pdf",
                      "t1.pdf", "t2.pdf", "_diag_*.py", "_quant_variants*.py",
                      "_t5_diag.py", "_t5_quant_test.py", ".workbuddy_collect.txt")


def git_blob_sha(raw: bytes) -> str:
    """git 的对象哈希：blob <len>\\0<content> 的 sha1，与 trees 接口返回值可直接比对。"""
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(raw))
    h.update(raw)
    return h.hexdigest()


def is_skipped_dir(name: str) -> bool:
    """目录名是否应跳过。

    精确匹配 SKIP_DIRS，或前缀匹配 SKIP_DIR_PREFIXES —— 但前缀后必须紧跟
    结尾、分隔符或**数字**，避免误伤同前缀的正常目录（"buildings"）。

    为什么要把数字也算进去：真实存在的环境目录里有 `.venv64`（历史事故里
    明确点名的一个），它的分隔符是数字而不是 `_`/`-`/`.`。只允许符号分隔
    会让 `.venv64` 漏网 —— 正是这类"看着像边界、实际不是"的缺口造成了事故。
    "buildings" 这类词在数字上不冲突（b-u-i-l-d-i-n-g-s 无数字），故安全。
    """
    if name in SKIP_DIRS:
        return True
    for pre in SKIP_DIR_PREFIXES:
        if name == pre:
            return True
        rest = name[len(pre):] if name.startswith(pre) else None
        if rest and (rest[0] in "_-." or rest[0].isdigit()):
            return True
    return False


def _git_visible_files(root: Path) -> list[str]:
    """**git 会纳入版本控制的文件**：已跟踪 + 未跟踪但未被 .gitignore 忽略。

    为什么不再遍历文件系统（2026-10-24 事故）：`scan_local` 原先 `os.walk` 全盘
    收集，只用一份**人工维护的目录名单**过滤；而 `.gitignore` 里排除的
    `doc/corpus/**`（真实公文语料与 AUTHORIZATION.json）不在那份名单里，
    于是 `--auto` 把 85 个语料文件推上了**公开仓库**。教训：忽略规则只能有一个
    事实源 —— git 自己。这里直接问 git，`.gitignore`/全局 exclude 全部自动生效。
    """
    files: list[str] = []
    # `safe.directory`：CI 容器里仓库属主与运行用户不同，git 会拒绝读索引
    # （"detected dubious ownership"）。本工具只读索引、不写仓库，放宽安全。
    # 同时给**精确路径**与 `*`：老版本 git 不支持通配符（只认精确路径），
    # 新版本两者都认；任一不识别时该键为空操作，不影响行为。
    abs_root = str(Path(root).resolve())
    base_cmd = ["git",
                "-c", f"safe.directory={abs_root}",
                "-c", "safe.directory=*",
                "-c", "core.quotepath=false"]
    for args in (["ls-files", "-z"],
                 ["ls-files", "-z", "--others", "--exclude-standard"]):
        proc = subprocess.run([*base_cmd, *args], cwd=str(root),
                              capture_output=True, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(
                "无法读取 git 文件清单（请在仓库内运行）："
                + proc.stderr.decode("utf-8", "replace")[:200])
        files.extend(p for p in proc.stdout.decode("utf-8", "replace").split("\0")
                     if p)
    return files


def _git_cmd(root: Path) -> list[str]:
    """git 基础命令：safe.directory（CI 容器属主不同）+ 中文路径不转义。"""
    abs_root = str(Path(root).resolve())
    return ["git",
            "-c", f"safe.directory={abs_root}",
            "-c", "safe.directory=*",
            "-c", "core.quotepath=false"]


def _index_blobs(root: Path) -> dict[str, str]:
    """工作区相对路径 → 索引 blob sha（stage 0，即已跟踪文件）。

    为什么要索引内容而不是磁盘字节（2026-10-25 收口）：`.gitattributes` 的
    `text`/`eol` 会在 checkin 时把工作区 CRLF 归一化成索引里的 LF；而 API
    直推此前读磁盘原始字节，把 CRLF blob 写进了远端，导致本地 `git status`
    永远显示 `.bat` 被修改（内容其实相同）。以索引 blob 为准后，API 推送与
    `git commit` 语义一致，行尾/过滤器不再反复漂移。
    """
    proc = subprocess.run([*_git_cmd(root), "ls-files", "-s", "-z"],
                          cwd=str(root), capture_output=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(
            "无法读取 git 索引（请在仓库内运行）："
            + proc.stderr.decode("utf-8", "replace")[:200])
    out: dict[str, str] = {}
    for entry in proc.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) >= 3 and parts[2] == b"0":
            out[path.decode("utf-8", "replace")] = parts[1].decode()
    return out


def _cat_blobs(root: Path, shas: list[str]) -> dict[str, bytes]:
    """按 sha 批量取 blob 内容（已过 clean 过滤器，等价于 git commit 的入库内容）。"""
    if not shas:
        return {}
    proc = subprocess.run([*_git_cmd(root), "cat-file", "--batch"],
                          cwd=str(root),
                          input=("\n".join(shas) + "\n").encode(),
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            "无法读取 git blob："
            + proc.stderr.decode("utf-8", "replace")[:200])
    data = proc.stdout
    out: dict[str, bytes] = {}
    pos = 0
    while pos < len(data):
        nl = data.index(b"\n", pos)
        header = data[pos:nl].split()
        if len(header) < 3 or header[1] != b"blob":
            break
        sha = header[0].decode()
        size = int(header[2])
        start = nl + 1
        out[sha] = data[start:start + size]
        pos = start + size + 1
    return out


def scan_local(root: Path = Path(".")) -> dict[str, bytes]:
    """收集本地待上传文件：**只含 git 可见文件**（尊重 .gitignore）。

    已跟踪文件取**索引 blob**（含 clean 过滤器，行尾归一化与 `git commit` 一致）；
    未跟踪但未被忽略的文件取磁盘字节（它们还没过 git 过滤器）。

    历史：① 跳过名单漂移导致 .venv64/packs 全量上传（2026-09-13）；
    ② build_new/dist_new 再犯（2026-09-22）；③ `.gitignore` 里的语料被推上
    公开仓库（2026-10-24）；④ 磁盘字节绕过 `.gitattributes` 造成远端行尾
    非规范、本地 git status 长期脏（2026-10-25）。每次都是"多一份事实源"
    惹的祸，最终改为**完全以 git 为准**。
    """
    import fnmatch
    tracked = _index_blobs(root)
    contents = _cat_blobs(root, sorted(set(tracked.values())))
    out: dict[str, bytes] = {}
    for rel in _git_visible_files(root):
        parts = Path(rel).parts
        # 目录过滤只看**目录部分**：只看最简单的 `parts` 会把 build_windows.bat /
        # build.yml 这类文件名也当成构建目录丢掉（v1.15 收口实测：6 个构建脚本
        # 因此长期只存在于远端，每次推送都报"本地缺失"）。
        if any(is_skipped_dir(part) for part in parts[:-1]):
            continue
        if any(fnmatch.fnmatch(Path(rel).name, pat) for pat in SKIP_FILE_PATTERNS):
            continue
        if rel in tracked:
            blob = contents.get(tracked[rel])
            if blob is None:
                continue
            out[rel] = blob
        else:
            full = root / rel
            if full.is_file():
                out[rel] = full.read_bytes()
    return out


def detect_changes(token: str, tree_sha: str) -> list[tuple[str, bytes]]:
    """与远端 main 树逐文件比对，返回需要上传的 (路径, 内容) 列表。"""
    tree = api("GET", f"/git/trees/{tree_sha}?recursive=1", token)
    if tree.get("truncated"):
        raise RuntimeError("远端树被截断，无法安全比对，请改用显式文件列表")
    remote = {e["path"]: e["sha"] for e in tree.get("tree", []) if e["type"] == "blob"}
    local = scan_local()
    changed = [(p, data) for p, data in sorted(local.items())
               if remote.get(p) != git_blob_sha(data)]
    missing = sorted(set(remote) - set(local))
    if missing:
        # 本工具只能新增/修改，无法删除远端文件；出现这种情况必须人工处理
        print("[api] 警告：以下文件仅存在于远端，本地缺失（本工具不会删除它们）：",
              file=sys.stderr)
        for p in missing:
            print(f"       {p}", file=sys.stderr)
    return changed


def get_token() -> str:
    out = subprocess.run(
        ["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
        capture_output=True, text=True, timeout=20, check=True).stdout
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("未取到缓存凭据（请先成功 git push 一次）")


def api(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    """直连 api.github.com。path 以 "//" 开头表示 API 根路径，否则相对仓库。"""
    if path.startswith("//"):
        request_path = path[1:]
    else:
        request_path = f"/repos/{REPO}{path}"
    body = json.dumps(payload).encode() if payload is not None else None
    for attempt in (1, 2, 3):
        try:
            conn = http.client.HTTPSConnection(API_HOST, timeout=180)
            conn.request(method, request_path, body=body, headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "gwtool-api-commit",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)) if body else "0",
            })
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            if resp.status >= 400:
                raise RuntimeError(
                    f"{method} {path} -> HTTP {resp.status}: "
                    f"{data.decode('utf-8', errors='replace')[:300]}")
            return json.loads(data) if data else {}
        except (http.client.HTTPException, ConnectionError, TimeoutError) as exc:
            if attempt == 3:
                raise RuntimeError(f"{method} {path} 网络失败：{exc}") from exc
            time.sleep(3)


def main() -> int:
    tag = ""
    auto = False
    positional = []
    for a in sys.argv[1:]:
        if a.startswith("--tag="):
            tag = a.split("=", 1)[1].strip()
        elif a == "--auto":
            auto = True
        else:
            positional.append(a)
    if not positional or (not auto and len(positional) < 2):
        print("用法：python scripts/api_commit.py <提交说明> <文件1> [文件2 ...] "
              "[--tag=vX.Y.Z]", file=sys.stderr)
        print("      python scripts/api_commit.py <提交说明> --auto [--tag=vX.Y.Z]",
              file=sys.stderr)
        print("      --auto 自动比对远端 main，只上传新增/变更的文件。", file=sys.stderr)
        print("      给出 --tag 时，推送后把该标签移到新提交以触发 Release 构建。",
              file=sys.stderr)
        return 2
    message = positional[0]
    token = get_token()

    me = api("GET", "//user", token)
    print(f"[api] 凭据有效：{me.get('login')}")

    ref = api("GET", "/git/ref/heads/main", token)
    base_sha = ref["object"]["sha"]
    # 建树接口要的是**树** SHA，不是提交 SHA。直接拿提交 SHA 当 base_tree，
    # GitHub 有时能解析、有时返回 404 Not Found（实测：同一台机器上时灵时不灵）。
    # 显式取提交对应的 tree，语义正确且不依赖服务端的宽松解析。
    base_commit = api("GET", f"/git/commits/{base_sha}", token)
    base_tree = base_commit["tree"]["sha"]
    print(f"[api] 远端 main = {base_sha[:10]}（tree {base_tree[:10]}）")

    if auto:
        payloads = detect_changes(token, base_tree)
        print(f"[api] 自动比对：{len(payloads)} 个文件需要上传")
        if not payloads:
            print("[api] 本地与远端一致，无需提交")
            return 0
    else:
        payloads = []
        for p in positional[1:]:
            path = Path(p)
            if not path.is_file():
                print(f"[api] 错误：文件不存在 {p}", file=sys.stderr)
                return 2
            payloads.append((path.as_posix(), path.read_bytes()))

    tree_items = []
    for rel_path, data in payloads:
        blob = api("POST", "/git/blobs", token,
                   {"content": base64.b64encode(data).decode(),
                    "encoding": "base64"})
        tree_items.append({"path": rel_path, "mode": "100644",
                           "type": "blob", "sha": blob["sha"]})
        print(f"[api] blob {rel_path} ({len(data)} 字节) -> {blob['sha'][:10]}")

    tree = api("POST", "/git/trees", token,
               {"base_tree": base_tree, "tree": tree_items})
    commit = api("POST", "/git/commits", token,
                 {"message": message, "tree": tree["sha"], "parents": [base_sha]})
    print(f"[api] commit = {commit['sha'][:10]}")

    api("PATCH", "/git/refs/heads/main", token,
        {"sha": commit["sha"], "force": False})
    print("[api] main 已更新")

    if tag:
        try:
            api("PATCH", f"/git/refs/tags/{tag}", token,
                {"sha": commit["sha"], "force": True})
            print(f"[api] tag {tag} 已移动 -> 触发工作流")
        except RuntimeError as exc:
            # 标签尚不存在时 GitHub 返回 404 或 422（"Reference does not
            # exist"）。两者都回退到 POST 创建，其余错误照常抛出。
            if not any(s in str(exc) for s in ("404", "422", "does not exist")):
                raise
            api("POST", "/git/refs", token,
                {"ref": f"refs/tags/{tag}", "sha": commit["sha"], "force": True})
            print(f"[api] tag {tag} 已创建 -> 触发工作流")
    return 0


if __name__ == "__main__":
    sys.exit(main())
