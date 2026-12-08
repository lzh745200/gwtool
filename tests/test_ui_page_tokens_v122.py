# -*- coding: utf-8 -*-
"""v1.22.0：页级留白令牌（UI 设计方案 v2 §2.3）。

原先只有 4/8/12 三档，页面级容器没有专属边距——这是界面"挤"的根因。
本版补 PAGE=16 / SECTION_GAP=24，并只在一处**整页视图**（EmptyState）上应用，
其余页级容器留待 P1 走视觉走查（避免一次性改动过多布局）。
"""
from __future__ import annotations

from gwtool.ui import theme, widgets


def test_page_level_tokens_exist_and_are_ordered():
    """页级令牌必须大于组件级，且成 4 的倍数体系。"""
    assert theme.PAGE == 16
    assert theme.SECTION_GAP == 24
    assert theme.ROW_GAP < theme.GROUP_GAP < theme.MARGIN < theme.PAGE < theme.SECTION_GAP
    for v in (theme.ROW_GAP, theme.GROUP_GAP, theme.MARGIN, theme.PAGE,
              theme.SECTION_GAP):
        assert v % 4 == 0, f"{v} 不在 4 的倍数体系里"


def test_empty_state_uses_page_margin():
    """空状态是整页视图，必须用 PAGE 而不是组件级 MARGIN。"""
    src = (__import__("pathlib").Path(widgets.__file__)
           .read_text(encoding="utf-8"))
    assert "theme.PAGE, theme.PAGE, theme.PAGE, theme.PAGE" in src, \
        "EmptyState 应使用页级边距"
