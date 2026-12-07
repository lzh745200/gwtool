# -*- coding: utf-8 -*-
"""v1.21.7：模型层的三处修正（提示级 / 证据闸门 / E4 口径与层开关）。

背景（都是实测出来的，不是设计推演）：
  1. 模型层命中（"神经纠错"/"语法纠错"）原先不在提示类里 → error 级 →
     会被"全部替换/批量写回"**自动改进正文**。实测模型会产出
     `据绝→严守`(0.67)、`经捡→遵守`(0.81) 这类高置信错误建议。
  2. 评测的 E4 号称"增强层应显著提升"，但测量时**从未打开增强层**
     （`_force_settings` 只在 E6 前后调用）→ 该门禁按设计永远红，
     且它报的 4.3% 根本不是模型层成绩。
  3. E4 旧口径只判"有没有报出"，把错误建议也算召回 → 奖励幻觉。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gwtool import paths
from gwtool.core import corrector, corrector_evidence
from gwtool.core.csc_gec import _MARK_CATEGORY as GEC_CAT
from gwtool.core.csc_neural import _MARK_CATEGORY as NEURAL_CAT
from gwtool.db import connection as dbconn

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "scripts" / "eval_corrector.py"


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    """带种子库的独立数据目录。

    证据闸门靠随包词典取拼音；测试会话默认的临时库没有 dictionary 表，
    读不到拼音就会走"未知不判死刑"的安全分支 —— 那时闸门等于没开，
    测出来的不是闸门行为。必须真给词典。
    """
    data = tmp_path / "data"
    data.mkdir()
    shutil.copy2(ROOT / "gwtool" / "resources" / "data" / "seed.db",
                 data / "gwtool.db")
    monkeypatch.setattr(paths, "app_data_dir", lambda: data)
    dbconn.configure(data / "gwtool.db")
    corrector_evidence.invalidate_cache()
    yield data
    corrector_evidence.invalidate_cache()
    dbconn.close_current_thread()


def test_model_categories_are_advisory_and_in_sync():
    """模型层类别必须在提示类里，且与两个模块的常量一致（防漂移）。"""
    assert NEURAL_CAT in corrector.ADVISORY_CATEGORIES, \
        f"{NEURAL_CAT} 未降为提示级 → 会被自动写回正文"
    assert GEC_CAT in corrector.ADVISORY_CATEGORIES, \
        f"{GEC_CAT} 未降为提示级 → 会被自动写回正文"


def test_semantic_drift_detected(seeded):
    """同长 + 零共享字 + 拼音不同 = 语义漂移伪影（实测全是错的）。"""
    assert corrector_evidence.is_semantic_drift("据绝", "严守")
    assert corrector_evidence.is_semantic_drift("经捡", "遵守")
    assert corrector_evidence.is_semantic_drift("贡任", "遵守")


def test_valid_candidates_are_kept(seeded):
    """正确候选与无法判定的形态一律保留：同音、共享字、单字、增删改序。"""
    assert not corrector_evidence.is_semantic_drift("落施", "落实")   # 同音
    assert not corrector_evidence.is_semantic_drift("贡任", "责任")   # 共享"任"
    assert not corrector_evidence.is_semantic_drift("施", "实")       # 单字
    assert not corrector_evidence.is_semantic_drift("落施", "落实到位")  # 长度不同


def test_filter_candidates_splits_correctly(seeded):
    from gwtool.core.corrector import Correction

    cands = [
        Correction(0, 2, "据绝", "严守", NEURAL_CAT, "模型", 0.67),
        Correction(3, 5, "落施", "落实", NEURAL_CAT, "模型", 0.9),
    ]
    keep, dropped = corrector_evidence.filter_candidates(cands)
    assert [c.suggestion for c in keep] == ["落实"]
    assert dropped == [("据绝", "严守")]


def test_eval_enables_layers_before_measuring_e4():
    """E4 测量前必须按 profile 打开增强层，测完恢复（否则门禁永远红）。"""
    src = EVAL.read_text(encoding="utf-8")
    assert "_e4_layers_on" in src, "E4 缺少层开关逻辑"
    assert "_force_settings(can_l4, can_l5)" in src
    # 必须有 finally 恢复，避免污染后续评测项
    assert "finally:" in src and "_force_settings(False, False)" in src


def test_eval_e4_uses_strict_criterion():
    """E4 必须判"是否真的改对"，而不是"有没有报出"。"""
    src = EVAL.read_text(encoding="utf-8")
    assert "_oov_fixed" in src, "E4 缺少严格口径实现"
    assert "want in out" in src, "严格口径应基于'应用建议后的文本'"
    assert "oov_any" in src, "旧口径应作为副指标保留，便于历史对比"
