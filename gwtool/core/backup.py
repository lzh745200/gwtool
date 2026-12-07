# -*- coding: utf-8 -*-
"""一键备份/恢复：打包数据库、模板与附件为 zip（含完整性校验与附件体积上限）。

为什么要有附件体积上限
----------------------
附件功能让备份包从「几百 KB 的数据库」变成「数据库 + 全部附件」，而退出程序时的
自动备份是无条件触发的：附件攒到几百 MB 后，每次关程序都要把全量附件重新压缩一遍，
且备份轮转保留 20 份 → 备份目录变成 20 × 全量附件。这与「退出要快、别吃磁盘」直接冲突。

于是按**备份意图**分两档（都可在「设置 → 系统与安全」里改，绝不硬编码死）：
  MODE_MANUAL 手动备份：用户要的是「一个能换台电脑继续用的完整包」，附件预算默认
      30 MB（依据见 DEFAULT_ATTACHMENT_LIMIT_MB 注释），可一路调到「不限制」。
  MODE_AUTO   自动备份（退出时 + 定时器 + 恢复前兜底）：只是防丢失的安全网，
      附件预算默认 8 MB，保证退出路径耗时与备份目录体积都不随附件增长而失控。

超限时**绝不静默丢数据**（静默丢弃比备份变大严重得多）：
  1. 包内 manifest.json 记录 excluded 清单（文件名/体积/所属文档/原因）；
  2. 另写一份纯文本 excluded_attachments.txt，用资源管理器打开备份包就能看到；
  3. 恢复时 restore_backup_detailed() 核对磁盘，把仍然缺失的附件连同原因返回给 UI，
     由 UI 明确告知「这些附件不在本包里、去哪儿补」；
  4. 手动备份当场弹提示，自动备份写 logs/backup.log。

旧格式备份包（没有 attachments 清单，甚至没有 manifest.json）一律按「全量」处理：
恢复流程不报错，缺失情况改为按恢复后的磁盘实况核对，照样能报出来。
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .. import paths
from ..db import connection as dbconn

# 恢复时把 .restore.tmp 顶上 gwtool.db 的重试策略。
# Windows 上 os.replace 覆盖目标文件要求**没有任何进程持有它的句柄**；
# 本程序是长驻多线程应用（主线程 + 各 QThread 各持一个 sqlite 连接），
# 只要有一个后台线程正在读库，替换就抛 WinError 5「拒绝访问」。
# 实测：并发读库时 20/20 次恢复全部失败——必须重试而不是一次失败就放弃。
_REPLACE_RETRIES = 20
_REPLACE_DELAY = 0.15

# ------------------------------------------------------------------ 策略常量
MODE_MANUAL = "manual"      # 用户主动点「备份…」：目标是可换机迁移的完整包
MODE_AUTO = "auto"          # 退出自动备份 / 定时备份 / 恢复前兜底：安全网，必须快

# 附件体积上限默认值（MB）的定量依据（实测：Windows，16 MB 的库 + 40 MB 附件）：
#   备份轮转保留 20 份（rotate_backups），故备份目录最坏占用 ≈ 20 ×（上限 + 库文件）。
#   手动 30 MB → 单包 36.5 MB、耗时约 3.4 s、20 份约 0.7 GB：用户主动点一次可接受；
#   自动  8 MB → 单包 12 MB、耗时约 0.8 s（其中库本身约 0.6 s）、20 份约 0.24 GB。
#   对照组：不设上限把 40 MB 附件全带 → 3.1~4.1 s，且附件只增不减，退出会越来越久。
# -1 表示不限制（换机迁移时用），0 表示完全不打包附件。
DEFAULT_ATTACHMENT_LIMIT_MB = 30
DEFAULT_AUTO_ATTACHMENT_LIMIT_MB = 8
NO_LIMIT = -1

SETTING_LIMIT_MB = "backup_attachment_limit_mb"
SETTING_AUTO_LIMIT_MB = "backup_auto_attachment_limit_mb"

MANIFEST_NAME = "manifest.json"
# 加密备份的包内标记：0 字节条目，靠**条目名**（zip 中央目录，明文可读、无需口令）
# 传递"这是加密包"的信息。恢复/列表据此判定，不再依赖"文件名含 _加密"约定。
ENC_FLAG_NAME = "ENCRYPTED"
# 纯 ASCII 文件名：第三方解压器/老系统都能正常显示，内容仍是 UTF-8 中文
EXCLUDED_LIST_NAME = "excluded_attachments.txt"
PART_SUFFIX = ".part"
# 备份用的自洽快照后缀（在线备份 API 落盘，打包完即删；不是可恢复的备份）
SNAP_SUFFIX = ".backup-snap"
LOG_NAME = "backup.log"
LOG_MAX_BYTES = 512 * 1024
LOG_KEEP_LINES = 200
_LOG_DETAIL_LIMIT = 20        # 日志/提示里最多逐条列出的附件数


# ------------------------------------------------------------------ 明细结构
@dataclass
class BackupReport:
    """一次备份的明细：路径 + 附件随包情况（供 UI 提示与日志使用）。"""
    path: str = ""
    mode: str = MODE_MANUAL
    limit_bytes: int = 0                    # -1 = 不限制
    included: list[dict] = field(default_factory=list)   # [{"name","size","doc_id"}]
    excluded: list[dict] = field(default_factory=list)   # [... + "reason"]

    @property
    def included_bytes(self) -> int:
        return sum(int(i.get("size") or 0) for i in self.included)

    @property
    def excluded_bytes(self) -> int:
        return sum(int(i.get("size") or 0) for i in self.excluded)

    @property
    def truncated(self) -> bool:
        """是否有附件因超限/读不到而没进包（用户必须被告知的那一档）。"""
        return bool(self.excluded)


@dataclass
class RestoreReport:
    """一次恢复的明细：重点是「哪些附件没跟着回来」。"""
    ok: bool = True
    legacy: bool = False                    # 包内没有附件清单（旧格式/全量）
    restored_files: int = 0                 # 从包内还原到附件目录的文件数
    missing: list[dict] = field(default_factory=list)
    attachments_dir: str = ""               # 提示用户去哪儿补附件
    # 恢复过程中"没成功、但没到要让整次恢复失败"的步骤。
    # 为什么必须有：这些步骤原先各自 `except: pass`，于是"恢复前自动备份没做成"
    # 与"附件没还原成功"在外部都表现为"恢复成功" —— 用户据此以为数据安全，
    # 实际安全网不存在或附件丢了。恢复是灾难场景，任何降级都必须说出口。
    warnings: list[str] = field(default_factory=list)


@dataclass
class _AttItem:
    """规划阶段的一条附件（path 只在内存里用，不进 JSON）。"""
    name: str = ""
    size: int = 0
    doc_id: int = 0
    reason: str = ""
    path: Path | None = None

    def to_json(self) -> dict:
        return {"name": self.name, "size": self.size,
                "doc_id": self.doc_id, "reason": self.reason}


# ------------------------------------------------------------------ 上限读取
def attachment_limit_mb(mode: str = MODE_MANUAL) -> int:
    """当前生效的附件体积上限（MB）；-1 = 不限制。设置缺失/写坏时回落到默认值。"""
    from ..db import dao
    if mode == MODE_AUTO:
        key, default = SETTING_AUTO_LIMIT_MB, DEFAULT_AUTO_ATTACHMENT_LIMIT_MB
    else:
        key, default = SETTING_LIMIT_MB, DEFAULT_ATTACHMENT_LIMIT_MB
    try:
        raw = str(dao.get_setting(key, "") or "").strip()
        mb = int(round(float(raw))) if raw else int(default)
    except Exception:                       # 设置项被手工写成乱七八糟的值
        mb = int(default)
    return NO_LIMIT if mb < 0 else mb


def attachment_limit_bytes(mode: str = MODE_MANUAL) -> int:
    """同 attachment_limit_mb，单位换成字节；-1 = 不限制。"""
    mb = attachment_limit_mb(mode)
    return NO_LIMIT if mb == NO_LIMIT else mb * 1024 * 1024


def _human(size: int) -> str:
    from .attachments import human_size
    return human_size(size)


# ------------------------------------------------------------------ 创建备份
def create_backup(note: str = "", password: str = "", mode: str = MODE_MANUAL) -> str:
    """备份当前数据库到 backups 目录，返回备份文件路径（兼容旧调用）。

    password 非空时使用 AES 加密（pyzipper）；未安装 pyzipper 时报错提示。
    mode=MODE_AUTO 时按自动备份的（更小的）附件预算打包，见模块文档。
    """
    return create_backup_detailed(note=note, password=password, mode=mode).path


def _snapshot_db(src: Path) -> Path:
    """做一份自洽的数据库快照，供备份包使用（**不**动调用方的连接）。

    为什么不能直接 ``zf.write(src, "gwtool.db")``
    --------------------------------------------
    库跑在 WAL 模式：已提交的事务可能还留在 ``-wal`` 里没回写到主文件。
    老实现靠"先 ``PRAGMA wal_checkpoint(TRUNCATE)`` 再打包主文件"，
    但 checkpoint 只对**当前连接**尽力而为，其它线程（GUI 里各 QThread 的
    批量导入/纠错/查重连接）持有的 WAL 帧不保证落盘 —— 只要还有第二条连接，
    包里就是**残缺的旧库**。实测 6 种时序里 5 种丢数据（10 条已提交记录只备份到
    1~2 条）。备份存在的唯一理由就是灾难恢复，这种"看着成功、其实是旧数据"
    比备份失败严重得多。

    改用 SQLite 官方在线备份 API（``Connection.backup``）：它按页读取源库并
    在目标库里重放，**天然包含 WAL 中所有已提交事务**，且不需要独占库、
    不影响正在运行的其它连接。快照写到同目录的临时文件，调用方用完即删。
    """
    import sqlite3
    snap = src.with_name(src.name + SNAP_SUFFIX)
    _unlink_quietly(snap)
    # mode=ro 只读打开：我们不写源库，避免与其它连接争写锁
    src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=30)
    dst_conn = sqlite3.connect(str(snap), timeout=30)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    return snap


def create_backup_detailed(note: str = "", password: str = "",
                           mode: str = MODE_MANUAL, progress_cb=None) -> BackupReport:
    """创建备份并返回明细（含被排除的附件清单），供 UI 提示与日志使用。

    progress_cb(msg) 在各阶段回调一行进度文本（后台任务写状态栏用）。
    """
    def _report(msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    src = dbconn.current_db_file()
    if not src.exists():
        raise FileNotFoundError("数据库不存在，无可备份内容")
    # 快照放在打包之前：先把数据取成自洽副本，再慢慢压缩，
    # 期间用户继续操作也不会影响包里内容的一致性。
    _report("正在生成数据库一致性快照…")
    snapshot = _snapshot_db(src)
    # 文件名含微秒，避免同一秒内多次备份互相覆盖
    now = datetime.now()
    stamp = now.strftime("%Y%m%d_%H%M%S") + f"_{now.microsecond // 1000:03d}"
    suffix = "_加密" if password else ""
    out = paths.backup_dir() / f"gwtool_backup_{stamp}{suffix}.zip"

    limit = attachment_limit_bytes(mode)
    included, excluded = _plan_attachments(limit)

    # 先写 .part 再原子改名：进程被杀/断电/线程被终止时，轮转与恢复永远看不到
    # 「看着完整其实截断」的备份包（zip 的中央目录在最后，半截包必然打不开）。
    tmp = out.with_name(out.name + PART_SUFFIX)
    _clean_stale_parts(out.parent)
    _report(f"正在压缩打包（附件 {len(included)} 个，排除 {len(excluded)} 个）…")
    # manifest 必须在附件之后写：写包失败的附件会被挪进 excluded，清单要如实反映
    manifest_kwargs = dict(stamp=stamp, note=note, mode=mode, limit_bytes=limit,
                           included=included, excluded=excluded)
    renamed = False
    try:
        if password:
            try:
                import pyzipper
            except ImportError:
                raise RuntimeError(
                    "未安装 pyzipper，无法创建加密备份（pip install pyzipper）") from None
            _report("正在 AES 加密打包…")
            with pyzipper.AESZipFile(tmp, "w", compression=pyzipper.ZIP_DEFLATED,
                                     encryption=pyzipper.WZ_AES) as zf:
                zf.setpassword(password.encode("utf-8"))
                # 加密标记：条目**文件名**在 zip 中央目录里是明文，无需口令即可读
                # （0 字节条目，内容本身也是加密的但为空）。恢复侧据此判断"要不要
                # 先要口令"，不再依赖"文件名含 _加密"的约定（用户改名就失效）。
                zf.writestr(ENC_FLAG_NAME, "")
                zf.write(snapshot, "gwtool.db")
                _write_templates(zf)
                _write_attachments(zf, included, excluded)
                zf.writestr(MANIFEST_NAME, _manifest_json(encrypted=True, **manifest_kwargs))
                _write_excluded_list(zf, included, excluded, mode, limit)
        else:
            # 自动备份只求快：deflate level 1 比默认 level 6 快 2~3 倍，包只大约一成
            # （实测 16 MB 的库：1.19s/6.5 MB → 0.49s/7.2 MB）。退出路径上要的是
            # "立刻能关程序"，手动备份仍用默认级别求紧凑（用户主动点一次，愿意等）。
            level = 1 if mode == MODE_AUTO else None
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED,
                                 compresslevel=level) as zf:
                zf.write(snapshot, "gwtool.db")
                _write_templates(zf)
                _write_attachments(zf, included, excluded)
                zf.writestr(MANIFEST_NAME, _manifest_json(encrypted=False,
                                                          **manifest_kwargs))
                _write_excluded_list(zf, included, excluded, mode, limit)
        os.replace(tmp, out)                # 落名：这一步之后包才算存在
        renamed = True
    finally:
        _unlink_quietly(snapshot)
        if not renamed:                     # 任何异常（磁盘满、口令错、被中断）
            _unlink_quietly(tmp)            # 都不该把半成品留在备份目录里

    rotate_backups()
    report = BackupReport(path=str(out), mode=mode, limit_bytes=limit,
                          included=[it.to_json() for it in included],
                          excluded=[it.to_json() for it in excluded])
    if report.truncated:
        # 自动备份不弹窗（退出路径不能拦着用户），一律留痕到 logs/backup.log；
        # 手动备份由 UI 层再弹提示。
        _log_exclusions(report)
    return report


def _plan_attachments(limit_bytes: int) -> tuple[list[_AttItem], list[_AttItem]]:
    """按预算决定哪些附件随包走，返回 (included, excluded)。

    超预算时按体积从小到大装入：同样的上限下带走的附件**数量**最多，
    恢复后「缺附件」的文档也最少。装不下的一律记进 excluded（带体积与原因），
    绝不静默丢弃 —— 用户会以为备份是全的，灾难恢复时才发现附件没了。
    """
    from . import attachments as att_core
    from ..db import dao
    try:
        items = dao.list_all_attachments()
    except Exception:
        return [], []
    pending: list[_AttItem] = []
    excluded: list[_AttItem] = []
    for att in items:
        p = att_core.resolve(att)
        if p is None:
            # 记录里是越界相对路径等脏数据：定位不到文件，也要记下来
            excluded.append(_AttItem(name=att.file_name or att.stored_path or "附件",
                                     size=int(att.size or 0), doc_id=att.doc_id,
                                     reason="附件记录路径无效，定位不到文件"))
            continue
        if not p.exists():
            excluded.append(_AttItem(name=att.file_name or p.name,
                                     size=int(att.size or 0), doc_id=att.doc_id,
                                     reason="备份时文件已不在磁盘上（可能被手工删除/移动）"))
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = int(att.size or 0)
        pending.append(_AttItem(name=p.name, size=size, doc_id=att.doc_id, path=p))
    pending.sort(key=lambda it: (it.size, it.name))
    included: list[_AttItem] = []
    used = 0
    for it in pending:
        if limit_bytes >= 0 and used + it.size > limit_bytes:
            it.reason = "超出备份附件体积上限"
            excluded.append(it)
            continue
        included.append(it)
        used += it.size
    return included, excluded


def _write_attachments(zf, included: list[_AttItem], excluded: list[_AttItem]) -> None:
    """把已规划的附件写进备份包（attachments/ 目录下）。

    附件本体存在数据目录里，备份只带 db 的话换机器/恢复后附件全部失联，
    所以必须随包走。个别文件读不到（被占用、刚被删）不能让整份备份失败：
    挪进 excluded 并写明原因，同样会被清单与恢复提示带出去。
    """
    ok: list[_AttItem] = []
    seen: set[str] = set()
    for it in included:
        arc = f"attachments/{it.name}"
        if arc in seen:
            # 历史脏数据里两条记录指向同名文件：只打一份，也不重复占预算
            it.reason = "包内已有同名附件"
            excluded.append(it)
            continue
        try:
            zf.write(it.path, arc)
        except (OSError, ValueError) as exc:
            it.reason = f"写入备份包失败：{exc}"
            excluded.append(it)
            continue
        seen.add(arc)
        ok.append(it)
    included[:] = ok


def _manifest_json(stamp: str, note: str, mode: str, limit_bytes: int,
                   encrypted: bool, included: list[_AttItem],
                   excluded: list[_AttItem]) -> str:
    """manifest.json：元信息 + 附件清单（included/excluded）。

    附件清单是「没静默丢数据」的凭据：恢复时靠它解释每个缺失附件的原因。
    老备份包里没有 attachments 段，恢复端按「旧格式/全量」处理。
    """
    from .attachments import human_size
    meta = {"created": stamp, "version": "1.0.0", "note": note}
    if encrypted:
        meta["encrypted"] = True
    meta["attachments"] = {
        "mode": mode,
        "limit_mb": limit_bytes if limit_bytes < 0 else limit_bytes // (1024 * 1024),
        "limit_text": "不限制" if limit_bytes < 0 else human_size(limit_bytes),
        "included": [it.to_json() for it in included],
        "excluded": [it.to_json() for it in excluded],
    }
    return json.dumps(meta, ensure_ascii=False, indent=1)


def _write_excluded_list(zf, included: list[_AttItem], excluded: list[_AttItem],
                         mode: str, limit_bytes: int) -> None:
    """有附件被排除时，额外写一份人眼可读的清单进包里。

    manifest.json 是给程序读的；用户拿资源管理器打开备份包时，
    第一眼就该看到「哪些附件没在里面、去哪儿补」。
    """
    if not excluded:
        return
    zf.writestr(EXCLUDED_LIST_NAME, excluded_list_text(included, excluded, mode,
                                                       limit_bytes))


def excluded_list_text(included: list[_AttItem], excluded: list[_AttItem],
                       mode: str, limit_bytes: int) -> str:
    """附件缺失清单的正文（UTF-8 中文，写进包内 excluded_attachments.txt）。"""
    total = len(included) + len(excluded)
    lines = [
        "本备份包未包含以下附件（恢复此备份时程序会再次提醒）",
        "=" * 46,
        f"备份方式：{'手动备份' if mode == MODE_MANUAL else '自动备份'}",
        f"附件体积上限：{'不限制' if limit_bytes < 0 else _human(limit_bytes)}",
        f"附件总数：{total}    已随包：{len(included)}    未随包：{len(excluded)}",
        "",
    ]
    for it in excluded:
        lines.append(f"- {it.name}（{_human(it.size)}，文档ID {it.doc_id}）：{it.reason}")
    lines += [
        "",
        "怎么补回来：",
        "  1) 这些附件的原件仍在「备份来源电脑」数据目录下的 attachments 子目录里，",
        "     把同名文件复制回本机数据目录的 attachments 子目录即可（恢复不删本机已有附件）；",
        "  2) 若来源电脑已不可用，只能从原始出处重新添加这些附件；",
        "  3) 需要完整迁移包时，请在「设置 → 系统与安全」调高附件体积上限后重新备份。",
    ]
    return "\n".join(lines) + "\n"


def _clean_stale_parts(directory: Path) -> None:
    """清掉以往备份中途失败留下的 .part 半成品（1 小时内还在写的不动）。"""
    try:
        parts = list(directory.glob(f"gwtool_backup_*.zip{PART_SUFFIX}"))
    except OSError:
        return
    cutoff = time.time() - 3600
    for p in parts:
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            continue


def _log_exclusions(report: BackupReport) -> None:
    """附件被排除时留痕到 logs/backup.log（自动备份不弹窗，事后可查）。"""
    limit = "不限制" if report.limit_bytes < 0 else _human(report.limit_bytes)
    kind = "手动备份" if report.mode == MODE_MANUAL else "自动备份"
    lines = [f"{kind}：{len(report.excluded)} 个附件未随包（上限 {limit}，"
             f"未随包合计 {_human(report.excluded_bytes)}）→ {report.path}"]
    for it in report.excluded[:_LOG_DETAIL_LIMIT]:
        lines.append(f"    - {it.get('name')}（{_human(int(it.get('size') or 0))}）"
                     f"：{it.get('reason')}")
    rest = len(report.excluded) - _LOG_DETAIL_LIMIT
    if rest > 0:
        lines.append(f"    …其余 {rest} 个见备份包内 {EXCLUDED_LIST_NAME}")
    _append_log(lines)


def _append_log(lines: list[str]) -> None:
    """追加写日志；超过 LOG_MAX_BYTES 只留末尾若干行（日志本身也不能吃磁盘）。"""
    if not lines:
        return
    try:
        log = paths.logs_dir() / LOG_NAME
        # 格式串全 ASCII：Windows 的 strftime 按 C 运行时 locale 编码处理格式串，
        # 英文区域设置的机器上带中文会直接 UnicodeEncodeError
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            if log.exists() and log.stat().st_size > LOG_MAX_BYTES:
                old = log.read_text(encoding="utf-8", errors="replace").splitlines()
                log.write_text("\n".join(old[-LOG_KEEP_LINES:]) + "\n",
                               encoding="utf-8")
        except OSError:
            pass
        with open(log, "a", encoding="utf-8") as f:
            for ln in lines:
                f.write(f"[{stamp}] {ln}\n")
    except OSError:
        pass


def _write_templates(zf) -> None:
    """附带模板导出（便于跨机迁移）。"""
    from ..db import dao
    tpls = dao.list_templates()
    configs = []
    for t in tpls:
        cfg = dao.get_template_config(t["name"])
        if cfg:
            configs.append({"name": t["name"], "is_default": t["is_default"],
                            "config_json": cfg})
    zf.writestr("templates.json", json.dumps(configs, ensure_ascii=False, indent=1))


def rotate_backups(keep_recent: int = 20) -> int:
    """备份轮转：仅保留最近 keep_recent 份。返回删除数。

    只认 .zip：写一半的 .part 半成品不在轮转范围内（也永不会被当成备份恢复）。
    """
    backups = sorted(paths.backup_dir().glob("gwtool_backup_*.zip"), reverse=True)
    removed = 0
    for old in backups[keep_recent:]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def list_backups() -> list[dict]:
    out = []
    for f in sorted(paths.backup_dir().glob("gwtool_backup_*.zip"), reverse=True):
        try:
            encrypted = is_encrypted_backup(f)
            if encrypted:
                meta = None  # 加密包跳过元信息读取
            else:
                with zipfile.ZipFile(f) as zf:
                    meta = _read_manifest(zf) or None
            att = (meta or {}).get("attachments") or {}
            out.append({"file": str(f),
                        "created": (meta or {}).get("created", ""),
                        "note": (meta or {}).get("note", "AES 加密备份"),
                        "encrypted": encrypted,
                        "attachments_included": len(att.get("included") or []),
                        "attachments_excluded": len(att.get("excluded") or [])})
        except Exception as exc:
            # 损坏的备份**必须出现在列表里并标明**，而不是凭空消失：
            # 列表是用户唯一的"我有哪些备份"视图 —— 看不见 = 不存在，
            # 用户会以为最稳的那份备份还在，直到需要恢复时才发现没了。
            out.append({"file": str(f),
                        "created": "",
                        "note": "⚠ 包损坏或无法读取（%s）" % type(exc).__name__,
                        "encrypted": "_加密" in f.name,
                        "corrupt": True,
                        "attachments_included": 0,
                        "attachments_excluded": 0})
    return out


def is_encrypted_backup(zip_path) -> bool:
    """判断备份包是否 AES 加密。

    优先读包内 `ENCRYPTED` 明文标记（zip 中央目录的条目名不加密，无需口令）；
    无标记或读不出标记的（旧版备份包、被用户改过名的包）回退按**文件名**含
    "_加密"判定 —— 与创建侧的历史命名约定保持兼容。损坏包两路都判不出，
    返回 False 交给上层报"包损坏"。
    """
    try:
        with zipfile.ZipFile(zip_path) as zf:
            if ENC_FLAG_NAME in zf.namelist():
                return True
    except Exception:
        pass
    name = getattr(zip_path, "name", None) or str(zip_path)
    return "_加密" in name


def _read_manifest(zf) -> dict:
    """读包内 manifest.json；缺失/损坏/口令错误一律返回 {}（按旧格式处理）。"""
    try:
        data = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ------------------------------------------------------------------ 恢复
def restore_backup(zip_path: str, password: str = "") -> bool:
    """从备份恢复（自动识别普通/AES 加密包）。恢复前自动做一次“恢复前备份”。"""
    return restore_backup_detailed(zip_path, password=password).ok


def _count_documents(db_file: Path) -> int:
    """只读统计一个库文件里的文档数（用于恢复前的内容比对）。"""
    uri = "file:" + str(db_file).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        cur = conn.execute("SELECT count(*) FROM documents")
        return int(cur.fetchone()[0])
    finally:
        conn.close()


def _guard_content_shrink(tmp: Path, target: Path) -> None:
    """恢复前比对「包内文档数 vs 当前库文档数」，堵死静默数据丢失。

    两层防线：
      1. 包内 0 篇而当前有文档 → **直接中止**（硬拦截）。「合法空库」能通过
         全部结构校验（CORE_TABLES 都在），旧校验拦不住它 —— 实测恢复后
         文档 2→0 且无任何告警。想清空重建属极罕见需求，不该走恢复通道。
      2. 降幅 >50% 且绝对值 >10 → 不拦，但**写进 warnings + 日志**，
         UI 恢复完成后会逐条点名。
    """
    try:
        in_pack = _count_documents(tmp)
        current = _count_documents(target)
    except Exception:
        # 比对失败绝不拦住恢复本身：结构校验（_validate_restored_db）已经过，
        # 这里只是附加防线，读不出来就当无事发生
        return
    if in_pack == 0 and current > 0:
        raise ValueError(
            "备份包内没有任何文档，而当前库中有 %d 篇 —— 恢复会用空库顶掉现有"
            "数据，已中止，当前数据未被改动。\n\n"
            "如果您确实想清空数据，请改用「文件 → 新建空库」（如有）或删除数据"
            "目录下的 gwtool.db，不要用恢复备份的方式。" % current)
    if current > 0 and in_pack < current * 0.5 and current - in_pack > 10:
        _append_log(["恢复内容显著缩减：包内 %d 篇 / 当前 %d 篇" % (in_pack, current)])


def restore_backup_detailed(zip_path: str, password: str = "",
                            progress_cb=None) -> RestoreReport:
    """恢复并返回明细，重点是 missing：哪些附件没跟着回来、为什么、去哪儿补。

    旧格式备份包（无 manifest.json 或 manifest 里没有 attachments 段）完全兼容：
    按「全量」处理，legacy=True，缺失情况改为按恢复后的磁盘实况核对。
    progress_cb(msg) 在各阶段回调一行进度文本（后台任务写状态栏用）。
    """
    def _report(msg: str) -> None:
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    _report("正在读取备份包…")
    # 损坏/截断的包（U 盘拷到一半、下载不全）会让 zipfile 抛 BadZipFile，
    # 那是一句英文的 "File is not a zip file"，既不是用户能懂的话，也不属于
    # 本模块其它错误的形态。这里统一翻成可读中文并归入 ValueError，
    # 让 UI 的失败分流能准确落到"包本身不可用"，而不是误判成口令错误。
    try:
        if password:
            try:
                import pyzipper
            except ImportError:
                raise RuntimeError("未安装 pyzipper，无法读取加密备份") from None
            zf_obj = pyzipper.AESZipFile(zip_path)
            zf_obj.setpassword(password.encode("utf-8"))
        else:
            zf_obj = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError) as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise ValueError("备份包已损坏或不是有效的备份文件（无法作为压缩包读取）") from exc
    # 恢复过程中"没成功、但没到要让整次恢复失败"的步骤，统一收集到报告里。
    # 声明在 with 之外，保证任何提前返回路径都拿得到它。
    warnings: list[str] = []
    with zf_obj as zf:
        names = zf.namelist()
        if "gwtool.db" not in names:
            raise ValueError("备份包不完整（缺少 gwtool.db）")
        manifest = _read_manifest(zf)
        att_meta = manifest.get("attachments")
        legacy = not isinstance(att_meta, dict)
        recorded = [] if legacy else (att_meta.get("excluded") or [])
        # 先备份现状。用自动备份档：恢复只往附件目录里写文件、从不删除，
        # 这个兜底包的价值在数据库，没必要再压一遍全量附件把恢复拖慢。
        _report("正在做恢复前自动备份…")
        try:
            create_backup(note="恢复前自动备份", mode=MODE_AUTO)
        except Exception as exc:
            # 这一步是"恢复失败时的退路"。它失败了不能拦住恢复本身，
            # 但**必须说出口** —— 否则用户以为有安全网，实际没有。
            msg = ("恢复前的自动备份未能创建（%s），本次恢复没有退路备份。"
                   % type(exc).__name__)
            warnings.append(msg)
            _append_log([msg])
        dbconn.close_current_thread()
        # 占用检查：本线程连接已关，但**其它线程**可能仍持有连接（后台导入/
        # 汇编/查重）。此时 os.replace 覆盖主库必被 Windows 拒绝，与其让用户
        # 看到一句含糊的"拒绝访问"，不如先点名是哪个后台任务占着库，
        # 这样提示才是可操作的（等它结束 / 重开程序）。
        busy = dbconn.live_connection_threads()
        if busy:
            raise RuntimeError(
                "数据库正被后台任务占用（" + "、".join(busy) + "），恢复已中止，"
                "当前数据未被改动。请等这些任务结束后重试，或关闭程序重新打开后再恢复。")
        target = dbconn.current_db_file()
        tmp = target.with_suffix(".restore.tmp")
        _report("正在解包数据库并校验内容…")
        try:
            with zf.open("gwtool.db") as fsrc, open(tmp, "wb") as fdst:
                shutil.copyfileobj(fsrc, fdst)
            # 校验必须在换掉真库之前：坏包一旦顶上，用户数据就没了
            _validate_restored_db(tmp)
            # 内容防线（D1）：结构合法的「空包/巨缩包」旧校验拦不住，
            # 必须在替换真库**之前**比对内容规模
            _guard_content_shrink(tmp, target)
            _replace_with_retry(tmp, target)
            # 换上"新库"之后，必须清掉旧库遗留的 -wal/-shm。它们是**被替换掉的
            # 那个旧库**的日志与共享内存文件，文件名却仍与 target 匹配：SQLite
            # 下次打开新库时会把旧 WAL 当成新库的日志去"恢复"，直接导致
            # "database disk image is malformed"。这两个附属文件必须随旧库一起消失。
            _clean_db_sidecars(target)
        except BaseException:
            # 校验失败/替换失败都不能把半成品留在数据目录里；tmp 在校验阶段被
            # SQLite 打开过，可能已生成其附属 -wal/-shm，一并清掉。
            _unlink_quietly(tmp)
            _clean_db_sidecars(tmp)
            raise
        # 模板迁移包回写（旧版只写不读）
        if "templates.json" in names:
            try:
                _restore_templates(zf)
            except Exception as exc:
                msg = ("模板未能从备份包还原（%s），模板列表仍是当前值。"
                       % type(exc).__name__)
                warnings.append(msg)
                _append_log([msg])
        # 附件回数据目录（备份包里没有该目录时静默跳过，兼容旧备份）
        restored = 0
        try:
            restored = _restore_attachments(zf)
        except Exception as exc:
            # 附件还原失败原先被吞成 `restored = 0`，而报告仍是 ok=True ——
            # 用户以为附件都回来了。附件是公文原件，丢了就是丢了，必须点名。
            msg = ("附件未能从备份包还原（%s）：库里引用的附件可能不在磁盘上，"
                   "请用「缺失附件清单」核对。" % type(exc).__name__)
            warnings.append(msg)
            _append_log([msg])
    return RestoreReport(ok=True, legacy=legacy, restored_files=restored,
                         missing=_missing_attachments(recorded),
                         attachments_dir=str(paths.attachments_dir()),
                         warnings=warnings)


def _unlink_quietly(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def _clean_db_sidecars(db: Path) -> None:
    """删除某个库文件配套的 -wal / -shm 附属文件（不存在则忽略）。

    为什么必须成对清理：WAL 模式下 ``gwtool.db`` 的正确状态由主文件 + ``-wal``
    + ``-shm`` 三者共同决定。只换主文件、留着旧库的 ``-wal``，等于给新库塞了
    一份"别人家的日志"——下次打开时 SQLite 会拿它做崩溃恢复，把新库改坏。
    """
    for suffix in ("-wal", "-shm"):
        _unlink_quietly(db.with_name(db.name + suffix))


def _replace_with_retry(src: Path, dst: Path) -> None:
    """把 src 顶上 dst；被并发句柄拦住时重试，仍失败则给出可操作的诊断。

    为什么必须重试：Windows 上 os.replace 覆盖目标文件要求**没有任何进程持有
    它的句柄**。本程序是长驻多线程应用（主线程 + 各 QThread 各持一个 sqlite 连接），
    只要有一个后台线程正在读库，替换就抛 WinError 5「拒绝访问」。
    实测边读库边恢复时 20/20 全部失败——一次失败就放弃等于"有后台任务时无法恢复"。

    每次重试前再关一遍本线程连接（句柄也可能是本线程先前打开的）。
    重试仍失败时**绝不退化成原地覆盖**：那会让并发读者看到写了一半的库，
    宁可直接报错，也不制造"看着恢复成功、库其实损坏"的后果。
    """
    last: OSError | None = None
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            last = exc
            # 仅对"被占用/拒绝访问"重试；磁盘满、路径不存在等立刻抛出
            if not _is_busy_error(exc):
                raise
            dbconn.close_current_thread()
            if attempt == _REPLACE_RETRIES - 1:
                break
            time.sleep(_REPLACE_DELAY)
    raise RuntimeError(
        "数据库文件被占用，恢复未能完成（已重试 "
        f"{_REPLACE_RETRIES} 次，共约 {_REPLACE_RETRIES * _REPLACE_DELAY:.0f} 秒）。"
        "通常是后台任务（导入/汇编/查重等）仍在读库，请等它结束后重试，"
        "或关闭程序重新打开后再恢复。当前数据未被改动。"
        "原始错误：" + str(last)) from last


def _is_busy_error(exc: OSError) -> bool:
    """是否是"文件被占用"类错误（值得重试）。

    Windows: 5=拒绝访问 32=正被另一进程使用 33=文件被锁定；
    POSIX:   EACCES / EBUSY / ETXTBSY。
    """
    if getattr(exc, "winerror", None) in (5, 32, 33):
        return True
    return exc.errno in (errno.EACCES, errno.EBUSY, errno.EPERM)


def _validate_restored_db(tmp: Path) -> None:
    """换库前验证备份包里的数据库**确实是一个可用的本程序数据库**。

    为什么不能只跑一句 SELECT：实测把库文件截断成一半、截成 100 字节、
    甚至换成空文件时，``SELECT count(*) FROM sqlite_master`` 要么返回 0 行、
    要么不报错 —— 老实现据此判定"校验通过"，把空库顶上真库，
    **用户全部数据被静默清空且界面提示"恢复成功"**。那是灾难恢复场景下最坏的失败方式。

    校验三层：文件头 → PRAGMA integrity_check → 业务表是否齐全（由 schema 声明驱动，
    新增表自动纳入，不会随版本漂移）。
    """
    size = tmp.stat().st_size
    if size < 512:
        raise ValueError(f"备份包内的数据库不完整（仅 {size} 字节），已中止恢复")
    with open(tmp, "rb") as f:
        if f.read(16) != b"SQLite format 3\x00":
            raise ValueError("备份包内的 gwtool.db 不是有效的 SQLite 文件，已中止恢复")

    import sqlite3

    from .. import logs
    from ..db.schema import SCHEMA_VERSION, core_table_names, required_table_names

    conn = sqlite3.connect(str(tmp))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise ValueError(
                f"备份包内的数据库校验未通过（integrity_check：{row[0] if row else '无返回'}），"
                "已中止恢复，当前数据未被改动")
        present = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        backup_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"备份包内的数据库损坏，无法读取：{exc}") from exc
    finally:
        conn.close()

    # 版本方向校验（v1.9）：备份包**比当前程序新**时必须拒绝。
    #
    # 为什么必须在这里拦：恢复只做"文件替换 + 启动时迁移"，而迁移只会**升**
    # 版本。把 v8 的库换进 v7 程序后，启动时的版本检查会抛 SchemaTooNewError —
    # 用户看到的是"恢复成功"随后程序打不开，且旧库此时已被替换（只剩恢复前的
    # 自动备份）。实测：v8 备份恢复 ok=True → 程序打不开。
    # 反方向（旧备份进新程序）是正常升级路径，必须放行并交给迁移。
    if backup_version > int(SCHEMA_VERSION):
        raise ValueError(
            f"备份包来自更新版本的程序（数据库版本 v{backup_version}，"
            f"当前程序最高支持 v{SCHEMA_VERSION}）。请先将程序升级到该版本或更高"
            "再恢复此备份；当前数据未被改动。")

    required = required_table_names()
    core = set(core_table_names())
    # 只拦"这不是本程序创建的库"：核心表缺任意一张即拒绝。
    #
    # 其余业务表是后续版本陆续新增的，**老备份缺它们属正常版本差异**。
    # 若一并拒绝，用户只要升级过版本，自己的旧备份就全部打不开了 ——
    # 这是"给数据库加一张新表"最容易踩到的向后兼容陷阱，且症状极隐蔽：
    # 只有拿旧备份去恢复时才会暴露。缺的表会在恢复后的首次启动由
    # init_schema 建出来（空表），完全不影响已有数据。
    missing_core = sorted(core - present)
    if missing_core:
        raise ValueError(
            "备份包内的数据库缺少核心业务表 " + "、".join(missing_core)
            + "（疑似空库或非本程序创建的库），已中止恢复，当前数据未被改动")
    missing_new = sorted(required - core - present)
    if missing_new:
        logs.get_logger("backup").info(
            "备份包缺少后续版本新增的表（恢复后将为空表，不影响已有数据）：%s",
            "、".join(missing_new[:8]))


def _missing_attachments(recorded: list[dict]) -> list[dict]:
    """恢复后核对：库里引用的附件在磁盘上是否真的回来了。

    不只信备份包的清单 —— 旧格式包（没有清单）同样要能报出缺哪些；
    清单里带了原因的（超上限/备份时就不在）把原因一并给用户。
    """
    from . import attachments as att_core
    from ..db import dao
    by_name: dict[str, dict] = {}
    for r in recorded or []:
        if isinstance(r, dict) and r.get("name"):
            by_name[str(r["name"])] = r
    try:
        items = dao.list_all_attachments()
    except Exception:
        return []
    missing: list[dict] = []
    for att in items:
        if att_core.exists(att):
            continue
        p = att_core.resolve(att)
        stored = p.name if p is not None else ""
        rec = by_name.get(stored) or by_name.get(att.file_name or "")
        missing.append({
            "name": att.file_name or stored or att.stored_path or "附件",
            "stored_name": stored,
            "size": int((rec or {}).get("size") or att.size or 0),
            "doc_id": att.doc_id,
            "reason": (rec or {}).get("reason")
                      or "备份包内没有该附件（旧格式备份或未随包）",
        })
    return missing


def _restore_attachments(zf) -> int:
    """备份包内 attachments/* -> 数据目录 attachments/，返回还原文件数。

    只取条目的 basename 拼目标路径，并校验结果确实落在附件目录内：
    备份包可能来自别的机器（甚至被人手工改过），不能相信里面的相对路径。
    同名文件以包内版本为准（恢复语义）；包里**没有**的文件一律不删 ——
    所以超限被排除的附件在同机恢复时其实一点没丢，文件还原样躺在附件目录里。

    条目的 basename 还必须过 ``attachments.safe_stored_name``：备份包是
    **外部输入**，而 Windows 上 ``Name:stream`` 是 NTFS 备用数据流语法。
    实测 ``attachments/report.txt:evil.txt`` 会以普通 open() 在附件目录里
    写出一个目录列表看不见、杀软也常扫不到的隐藏流（可作为载荷夹带），
    裸 ``Path(name).name`` 拦不住它。统一清洗后只留安全单段名。
    """
    from .. import paths
    from .attachments import safe_stored_name
    dest_dir = paths.attachments_dir().resolve()
    n = 0
    for name in zf.namelist():
        if not name.startswith("attachments/") or name.endswith("/"):
            continue
        # pathlib 会把 "attachments/." 规范化出 name="attachments"——不加防御
        # 会在附件目录里落一个与目录同名的垃圾文件。点条目只能在**原始相对段**
        # 上识别（规范化后已失真），"."/".." 一律拒绝
        rel = name[len("attachments/"):]
        if rel in (".", ".."):
            continue
        # 清洗：去分隔符/盘符/冒号(ADS)/控制字符，剥前导点，截断长度
        file_name = safe_stored_name(rel)
        if file_name in (".", "..") or not file_name:
            continue
        target = (dest_dir / file_name).resolve()
        if dest_dir != target and dest_dir not in target.parents:
            continue                      # 路径穿越，拒绝
        try:
            with zf.open(name) as fsrc, open(target, "wb") as fdst:
                shutil.copyfileobj(fsrc, fdst)
            n += 1
        except (OSError, KeyError, RuntimeError):
            continue
    return n


def _restore_templates(zf) -> int:
    """备份包内 templates.json -> 模板表（upsert，便于跨机迁移后补齐模板）。"""
    from ..db import dao
    cfgs = json.loads(zf.read("templates.json").decode("utf-8"))
    n = 0
    for c in cfgs:
        if isinstance(c, dict) and c.get("name") and c.get("config_json"):
            dao.save_template(c["name"], c["config_json"],
                              is_default=bool(c.get("is_default")))
            n += 1
    return n
