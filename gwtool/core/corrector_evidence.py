# -*- coding: utf-8 -*-
"""模型层候选的证据闸门（v1.21.7）。

为什么需要
----------
实测装了 MacBERT4CSC（L4）与 Mengzi-T5（L5）后，模型在词表外错字上**确实
产出候选**，但质量不够直接采信：

    落施→实 ✓   贡→责 ✓   沏→彻 ✓
    据绝→严守 ✗ 贡任→遵守 ✗ 经捡→遵守 ✗ 贯沏→实施 ✗

错的那几条置信度还不低（0.67–0.95）。所以模型层的定位只能是"候选生成者"，
**判定权交回人工**（提示级，见 corrector.ADVISORY_CATEGORIES）。

本模块只做一件事：把**明显是语义漂移**的候选滤掉，少干扰用户。
判据刻意保守——只丢"同长 + 一个字都不共享 + 拼音完全不同"的整词替换，
这类形态在实测里全是错的；单字替换与增删改序一律保留（无法可靠判定）。

不引入新依赖：拼音取自随包词典（dictionary 表的单字条目），一次查询、进程内缓存。
"""
from __future__ import annotations

import threading

from ..db import connection as dbconn

_CACHE: dict = {}
_LOCK = threading.RLock()
MAX_LEN = 4


def invalidate_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _char_pinyin() -> dict[str, str]:
    """单字 → 无声调拼音（取词典里单字条目的第一读音）。"""
    with _LOCK:
        if "py" in _CACHE:
            return _CACHE["py"]
        table: dict[str, str] = {}
        try:
            conn = dbconn.get_conn()
            for row in conn.execute(
                    "SELECT word, pinyin FROM dictionary "
                    "WHERE length(word)=1 AND COALESCE(pinyin,'')<>''"):
                w = row["word"]
                if w in table:
                    continue
                first = (row["pinyin"] or "").split("/")[0].split()
                if first:
                    table[w] = "".join(ch for ch in first[0] if not ch.isdigit())
        except Exception:
            table = {}
        _CACHE["py"] = table
        return table


def _pinyin_of(word: str) -> str:
    table = _char_pinyin()
    return "".join(table.get(ch, "?") for ch in word)


def _same_pinyin(a: str, b: str) -> bool:
    pa, pb = _pinyin_of(a), _pinyin_of(b)
    if "?" in pa or "?" in pb:
        return True          # 读音未知时**不判死刑**（宁可放过）
    return pa == pb


def is_semantic_drift(wrong: str, suggestion: str) -> bool:
    """是否为"语义漂移"伪影：同长、零共享字、拼音完全不同。"""
    if len(wrong) < 2 or len(wrong) != len(suggestion):
        return False
    if len(wrong) > MAX_LEN:
        return False
    if any(ch in suggestion for ch in wrong):
        return False
    return not _same_pinyin(wrong, suggestion)


def filter_candidates(cands):
    """过滤模型层候选，返回 (保留项, 被丢弃的错形列表)。"""
    keep, dropped = [], []
    for c in cands:
        if is_semantic_drift(c.wrong, c.suggestion):
            dropped.append((c.wrong, c.suggestion))
            continue
        keep.append(c)
    return keep, dropped
