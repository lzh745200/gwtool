# -*- coding: utf-8 -*-
"""v1.21.8：对账脚本的结构性护栏。

钉住三件容易复发的事：
  1. 必须用 `git ls-files -z` —— 默认输出对中文路径做八进制转义并加引号，
     会把全部中文文件误报成"本地缺失 + 远端独有"（实测 62 个假缺失）。
  2. 必须用 `git hash-object --path=` —— 直接读字节算 SHA 会把 CRLF/LF
     差异误报成"内容不同"（实测 15 个假差异）。
  3. `--fix` 必须同时给 `--yes`，且默认只读 —— 覆盖本地文件是不可逆的。
"""
from __future__ import annotations

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "git_reconcile.py"


def _src() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_script_exists():
    assert SCRIPT.is_file(), "缺少本地/远端对账脚本"


def test_uses_nul_separated_ls_files():
    src = _src()
    assert '"ls-files", "-z"' in src or "ls-files\", \"-z" in src, \
        "必须用 -z 取原始路径，否则中文文件名全部误报"
    assert "quotepath" in src, "应说明为什么必须用 -z（防后人改回去）"


def test_uses_git_hash_object_with_path_filter():
    src = _src()
    assert "hash-object" in src and "--path=" in src, \
        "必须按 git 过滤规则取哈希，否则 CRLF/LF 会造成假差异"


def test_fix_requires_explicit_yes_and_default_is_readonly():
    src = _src()
    assert '"--fix"' in src and '"--yes"' in src
    assert "if not args.fix:" in src, "默认必须是只读"
    assert "if not args.yes:" in src, "--fix 必须要求 --yes"
    assert "只读模式" in src
