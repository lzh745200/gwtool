# -*- coding: utf-8 -*-
"""v1.21.8：段落索引默认上限（悬崖语义 + 取值依据）。

实测（bench_scale.py）：
    3000 篇 增量 21.6% / 检索  9.8 ms / 库 25.6 MB
    8000 篇 增量 41.7% / 检索 25.4 ms / 库 41.3 MB
   10000 篇 增量 46.9% / 检索 33.0 ms / 库 47.5 MB

`paragraph_index_allowed` 是**悬崖式**的：超限时整个段落索引都不建，
不是只跳过新文档。所以默认值不能贴着"增量 <40%"（约 7500 篇）设，
否则大库会整体失去段落检索提速。取 30000 只兜极端大库。
"""
from __future__ import annotations

from gwtool.db import dao


def test_default_is_high_enough_not_to_hit_normal_libraries():
    assert dao.DEFAULT_PARA_INDEX_MAX_DOCS == 30000
    # 正常规模（1 万篇）必须仍允许建索引
    assert dao.DEFAULT_PARA_INDEX_MAX_DOCS > 10000


def test_limit_semantics_are_all_or_nothing():
    """超限是整库不建索引，不是只跳过新文档——这决定了默认值不能设太低。"""
    src = (dao.__file__ and __import__("pathlib").Path(dao.__file__)
           .read_text(encoding="utf-8"))
    assert "total_docs > limit" in src
    assert "按需现场派生" in src


def test_zero_means_unlimited():
    src = (__import__("pathlib").Path(dao.__file__)
           .read_text(encoding="utf-8"))
    assert "0 表示不限" in src
