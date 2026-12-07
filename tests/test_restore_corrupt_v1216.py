# -*- coding: utf-8 -*-
"""v1.21.6：损坏备份包的恢复路径（审计发现的两处缺陷）。

缺陷 1：`restore_backup_detailed` 直接 `zipfile.ZipFile(path)`，截断/损坏的包
        抛 `BadZipFile: File is not a zip file` —— 英文、且不属于本模块其它
        错误的形态，调用方无法按类型分流。
缺陷 2：`_restore_failure_text` 把 "not a zip" 并进了**口令错误**分支，而
        "包本身不可用"分支排在它后面 → 永远走不到。用户拿一份只是拷贝不全的
        备份来恢复，会被告知"口令不正确"，可能因此丢弃一份可挽回的备份。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gwtool import paths
from gwtool.core import backup
from gwtool.db import connection as dbconn


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    src = Path(__file__).resolve().parents[1] / "gwtool" / "resources" / "data" / "seed.db"
    shutil.copy2(src, data / "gwtool.db")
    monkeypatch.setattr(paths, "app_data_dir", lambda: data)
    dbconn.configure(data / "gwtool.db")
    yield data
    dbconn.close_current_thread()


def test_corrupt_zip_raises_readable_value_error(seeded, tmp_path):
    """截断的包必须翻成中文可读错误，而不是漏出 BadZipFile。"""
    bad = tmp_path / "half.zip"
    bad.write_bytes(b"PK\x03\x04" + b"\x00" * 512)      # 半截包
    with pytest.raises(ValueError) as exc:
        backup.restore_backup_detailed(str(bad))
    msg = str(exc.value)
    assert "备份包" in msg, msg
    assert "not a zip" not in msg.lower(), "不应把底层英文原样漏给用户"


def test_missing_file_still_raises_filenotfound(seeded, tmp_path):
    """不存在的路径保持 FileNotFoundError（调用方按类型分流，不要被吞成 ValueError）。"""
    with pytest.raises(FileNotFoundError):
        backup.restore_backup_detailed(str(tmp_path / "根本没有.zip"))


def test_failure_text_does_not_blame_password_for_corrupt_file():
    from gwtool.ui.main_window import MainWindow

    # 损坏包的两种可能文案（修复前是英文原样 / 修复后是中文翻写）都要落到"包不可用"
    for err in ("File is not a zip file",
                "备份包已损坏或不是有效的备份文件（无法作为压缩包读取）"):
        text = MainWindow._restore_failure_text(err)
        assert "口令" not in text, f"损坏包被误判为口令问题：{text}"
        assert "不可用" in text or "损坏" in text, text


def test_failure_text_still_detects_password_error():
    from gwtool.ui.main_window import MainWindow

    text = MainWindow._restore_failure_text("Bad password for file gwtool.db")
    assert "口令" in text
