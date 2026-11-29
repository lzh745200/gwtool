# -*- coding: utf-8 -*-
"""v1.21.5：麒麟一键安装脚本的静态护栏。

为什么用静态断言而不是跑真机：脚本的失败形态是"某条分支没走到"，而单测环境
（Windows/CI 容器）既没有 dpkg 也没有麒麟，跑起来必然走"环境不符"那条分支，
把真问题掩盖掉。这里钉住的是**结构性不变量** —— 少任何一条，回到"变量未赋值
就使用 / 失败无提示"的老路。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_kylin.sh"
LAUNCHER = ROOT / "scripts" / "gwtool.sh"


def _src() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_script_exists_and_is_shell():
    assert SCRIPT.is_file(), "缺少麒麟一键安装脚本"
    text = _src()
    assert text.startswith("#!/bin/sh"), "必须是 POSIX sh（麒麟只有 dash，不保证有 bash）"
    assert len(text.splitlines()) > 80, "脚本过短，可疑"


def test_all_variables_are_initialised():
    """`set -u` 下任何未赋值引用都会炸 —— 本脚本要根除的正是这类缺陷。"""
    text = _src()
    assert "set -u" in text, "必须开 set -u，否则拼写错的变量会静默传空值"
    refs = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", text))
    assigned = set(re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=", text, re.M))
    assigned |= set(re.findall(r"for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in", text))
    assigned |= set(re.findall(r"read\s+-r\s+([A-Za-z_][A-Za-z0-9_]*)", text))
    special = {"0", "1", "2", "3", "4", "9", "#", "?", "@", "*", "$", "!", "-", "_"}
    undeclared = sorted(refs - assigned - special)
    assert not undeclared, f"存在可能未初始化的变量：{undeclared}"


def test_read_is_guarded_against_eof():
    """非交互/管道下 read 返回非零且不赋值，必须显式兜住。"""
    text = _src()
    reads = [ln for ln in text.splitlines() if re.search(r"\bread\s+-r\b", ln)]
    assert reads, "脚本应当有交互确认（或说明为何没有）"
    for ln in reads:
        assert "||" in ln, f"read 未兜住 EOF：{ln.strip()}"


def test_install_path_has_hard_gates():
    """四个硬闸门缺一不可：包完整性、架构、glibc、磁盘。"""
    text = _src()
    assert "dpkg-deb -I" in text, "缺安装包完整性校验（半截下载是最常见的坑）"
    assert "uname -m" in text and "aarch64" in text, "缺架构校验"
    assert "GNU_LIBC_VERSION" in text, "缺 glibc 版本校验"
    assert "df -Pk" in text, "缺磁盘空间校验"


def test_lock_and_verify_paths_exist():
    text = _src()
    assert "lock-frontend" in text, "缺 dpkg 锁等待（软件中心占用时会莫名失败）"
    assert "--runtime-report" in text, "缺安装后无界面自检"
    assert "dpkg -r" in text or "卸载" in text, "缺卸载指引"


def test_launcher_reports_missing_libs():
    """缺运行库必须翻译成可执行的 apt 命令 —— 放在启动器里，每次启动都查。

    原先打算放进 .deb 的 postinst，但那只在安装时查一次，且改工作流文件需要
    额外的 token 权限（缺权限时 GitHub 返回 404 而不是 403，极易误判）。
    启动器既在包内又每次启动都跑，覆盖面更好。
    """
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "ldd" in text, "启动器缺运行库自检"
    assert "not found" in text
    assert "apt-get install -y" in text, "缺修复命令提示"
