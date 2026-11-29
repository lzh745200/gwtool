#!/bin/sh
# 麒麟 V10 / Debian 系一键安装（.deb）——纯 POSIX shell，不依赖 Python。
#
# 为什么要单独有这个脚本：
#   1. 图形界面双击 .deb 时，安装器（UKUI 软件中心 / gdebi 一类）的 Python 报错
#      只显示一句 `local variable 'deb' referenced before assignment`，没有堆栈、
#      没有日志 —— 用户除了"装不上"什么也拿不到。本脚本走 dpkg 官方路径，
#      把每一步的判定与失败原因都打到屏幕和日志里。
#   2. shell 里所有变量在这里**显式初始化**（见下方默认值区），不存在"某条分支
#      没赋值就使用"的形态；`set -u` 会让任何漏赋值立刻报出来，而不是带着空值
#      往下跑。
#   3. 离线可用：不联网也能装，只提示缺哪些运行库、去哪台机器下载。
#
# 用法：
#   sudo ./install_kylin.sh                 # 自动找当前目录（或脚本目录）里的 .deb
#   sudo ./install_kylin.sh --deb /path/x.deb
#   ./install_kylin.sh --check              # 只体检不安装（可不用 root）
#   sudo ./install_kylin.sh --yes           # 不询问，直接装（自动化用）
#
# 退出码：0 成功；1 前置条件不满足；2 依赖缺失装不上；3 安装后自检失败

set -u

# ---------------------------------------------------------------- 默认值区
# 每个变量都先给默认值：`set -u` 下任何未赋值引用都会立即暴露，
# 而不是悄悄传一个空串给 dpkg。
DEB_PATH=""
DEB_DIR=""
MODE="install"          # install | check
ASSUME_YES="0"
LOG_FILE=""
PKG_NAME="gwtool"
INSTALL_ROOT="/opt/gwtool"
NEED_SPACE_MB="600"
LOCK_WAIT_SEC="60"
GLIBC_MIN="2.31"
CHOSEN_DEB=""
RC="0"

for arg in "$@"; do
    case "$arg" in
        --check) MODE="check" ;;
        --yes|-y) ASSUME_YES="1" ;;
        --deb) DEB_PATH="__next__" ;;
        -h|--help)
            sed -n '1,30p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *)
            if [ "$DEB_PATH" = "__next__" ]; then
                DEB_PATH="$arg"
            else
                DEB_DIR="$arg"
            fi ;;
    esac
done
if [ "$DEB_PATH" = "__next__" ]; then
    printf '错误：--deb 后面要跟 .deb 文件路径\n' >&2
    exit 1
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

# ---------------------------------------------------------------- 输出与日志
log() {
    printf '%s\n' "$*"
    if [ -n "$LOG_FILE" ] && [ -w "$LOG_FILE" ]; then
        printf '%s\n' "$*" >> "$LOG_FILE"
    fi
}
warn() { log "⚠ $*"; }
die() {
    log "✗ $*"
    log ""
    log "完整日志：${LOG_FILE:-（未创建）}"
    exit "${2:-1}"
}

init_log() {
    # 日志写 /tmp：无 root 也能写，装坏了还能取出来给支持看
    LOG_FILE="/tmp/gwtool-install-$(date '+%Y%m%d-%H%M%S').log"
    : > "$LOG_FILE" 2>/dev/null || LOG_FILE=""
    log "== 公文汇编助手 · 麒麟安装 =="
    log "时间：$(date '+%F %T')"
    log "内核：$(uname -srm)"
    log "发行版：$(sed -n 's/^PRETTY_NAME=//p' /etc/os-release 2>/dev/null | tr -d '\"')"
}

# ---------------------------------------------------------------- 前置检查
need_root() {
    if [ "$(id -u)" -eq 0 ]; then
        return 0
    fi
    if [ "$MODE" = "check" ]; then
        warn "当前不是 root，--check 只做只读体检，部分项会跳过"
        return 0
    fi
    if command -v sudo >/dev/null 2>&1; then
        log "需要 root 权限，正在用 sudo 重新执行……"
        exec sudo -- "$0" "$@"
    fi
    die "需要 root 权限。请用 root 执行：su -c '$0'"
}

check_arch() {
    arch=$(uname -m)
    case "$arch" in
        aarch64|arm64) log "✓ 架构：$arch" ;;
        *) die "架构不符：当前 $arch，本安装包只支持 ARM64（aarch64）。x86 机器请下载 x64 版本。" 1 ;;
    esac
}

check_glibc() {
    if ! command -v getconf >/dev/null 2>&1; then
        warn "无 getconf，跳过 glibc 版本检查"
        return 0
    fi
    ver=$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}')
    if [ -z "$ver" ]; then
        warn "读不到 glibc 版本，跳过检查"
        return 0
    fi
    # 只比较主次版本号：2.31 < 2.36 这类判断用 sort -V，避免浮点比较
    lowest=$(printf '%s\n%s\n' "$GLIBC_MIN" "$ver" | sort -V | head -1)
    if [ "$lowest" = "$GLIBC_MIN" ]; then
        log "✓ glibc：$ver（≥ $GLIBC_MIN）"
    else
        die "glibc 过低：当前 $ver，程序要求 ≥ $GLIBC_MIN。请升级系统或换用匹配的安装包。" 1
    fi
}

check_space() {
    avail=$(df -Pk "$INSTALL_ROOT" 2>/dev/null | awk 'NR==2{print $4}')
    if [ -z "$avail" ]; then
        avail=$(df -Pk / 2>/dev/null | awk 'NR==2{print $4}')
    fi
    if [ -z "$avail" ]; then
        warn "读不到磁盘剩余空间，跳过检查"
        return 0
    fi
    need_kb=$((NEED_SPACE_MB * 1024))
    if [ "$avail" -lt "$need_kb" ]; then
        die "磁盘空间不足：剩余 $((avail / 1024)) MB，需要 ${NEED_SPACE_MB} MB。" 1
    fi
    log "✓ 磁盘剩余：$((avail / 1024)) MB"
}

pick_deb() {
    # 显式分支：给了路径就用路径并校验；没给才去目录里找。找不到就明确报错，
    # 绝不把空值传给 dpkg（这正是 `deb` 未赋值那类报错的成因）。
    if [ -n "$DEB_PATH" ]; then
        CHOSEN_DEB="$DEB_PATH"
    else
        search_dir="$DEB_DIR"
        if [ -z "$search_dir" ]; then
            search_dir="$SCRIPT_DIR"
            if ! ls "$search_dir"/gwtool_*_linux_arm64.deb >/dev/null 2>&1; then
                search_dir=$(pwd)
            fi
        fi
        # 取版本号最大的那个（sort -V），多版本混放时不会装错
        CHOSEN_DEB=$(ls -1 "$search_dir"/gwtool_*_linux_arm64.deb 2>/dev/null | sort -V | tail -1)
        if [ -z "$CHOSEN_DEB" ]; then
            die "没找到安装包。请把 gwtool_<版本>_linux_arm64.deb 放到 $search_dir，或显式指定：--deb /路径/xxx.deb" 1
        fi
    fi
    if [ ! -f "$CHOSEN_DEB" ]; then
        die "安装包不存在：$CHOSEN_DEB" 1
    fi
    # 完整性：能被 dpkg-deb 读出控制信息才算有效包（半截下载是最常见的坑）
    if command -v dpkg-deb >/dev/null 2>&1; then
        if ! dpkg-deb -I "$CHOSEN_DEB" >/dev/null 2>&1; then
            die "安装包损坏或不完整（dpkg-deb 读不出控制信息）：$CHOSEN_DEB。请重新下载。" 1
        fi
    fi
    log "✓ 安装包：$CHOSEN_DEB（$(du -h "$CHOSEN_DEB" | awk '{print $1}')）"
}

wait_dpkg_lock() {
    # 图形软件中心正在装别的包时，dpkg 会被锁住 —— 直接装会得到
    # "dpkg frontend lock was locked by another process" 这种让人一脸懵的报错。
    waited="0"
    while [ "$waited" -lt "$LOCK_WAIT_SEC" ]; do
        busy="0"
        for f in /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock; do
            if [ -e "$f" ] && command -v fuser >/dev/null 2>&1 && fuser "$f" >/dev/null 2>&1; then
                busy="1"
            fi
        done
        if [ "$busy" -eq 0 ]; then
            [ "$waited" -gt 0 ] && log "✓ 包管理器已空闲（等待 ${waited}s）"
            return 0
        fi
        if [ "$waited" -eq 0 ]; then
            log "… 包管理器被占用（软件中心可能正在安装），最多等 ${LOCK_WAIT_SEC}s"
        fi
        sleep 2
        waited=$((waited + 2))
    done
    die "包管理器长时间被占用。请先关闭软件更新/软件中心，再重试。" 2
}

# ---------------------------------------------------------------- 安装
install_deb() {
    if [ "$ASSUME_YES" != "1" ]; then
        # 先给默认值再 read：`read` 在非交互环境（管道、无 tty、Ctrl-D）会
        # 返回非零且不赋值，set -u 下一引用就炸 —— 与本脚本要根除的那类
        # "变量未赋值"缺陷同源，这里显式兜住。
        answer=""
        printf '即将安装 %s，继续？[y/N] ' "$CHOSEN_DEB"
        read -r answer || answer=""
        case "$answer" in
            y|Y|yes|YES) ;;
            *) die "已取消（未做任何改动）" 0 ;;
        esac
    fi
    log "→ dpkg -i（第一步，可能报依赖缺失，属正常）"
    dpkg -i "$CHOSEN_DEB" >>"${LOG_FILE:-/dev/null}" 2>&1
    RC=$?
    if [ "$RC" -eq 0 ]; then
        log "✓ dpkg 安装完成"
        return 0
    fi
    warn "dpkg 返回 $RC，多为依赖未满足。尝试自动补依赖……"
    if ! command -v apt-get >/dev/null 2>&1; then
        die "系统没有 apt-get，无法自动补依赖。请手动安装：dpkg -i $CHOSEN_DEB 并按其提示补齐依赖。" 2
    fi
    # -f install 修依赖；离线环境下 --no-download 避免卡在网络上
    if apt-get -f install -y --no-download >>"${LOG_FILE:-/dev/null}" 2>&1 \
       || apt-get -f install -y >>"${LOG_FILE:-/dev/null}" 2>&1; then
        log "→ 依赖修复完成，重试 dpkg"
        dpkg -i "$CHOSEN_DEB" >>"${LOG_FILE:-/dev/null}" 2>&1
        RC=$?
    else
        RC=1
    fi
    if [ "$RC" -ne 0 ]; then
        log ""
        log "✗ 依赖仍然缺失。请在**同版本联网机器**上执行下面这条，把输出里的 .deb 拷过来装："
        log "    apt-get install -y --print-uris libxcb-cursor0 libxkbcommon-x11-0 libgl1 libegl1"
        log "  或者在能联网的麒麟上直接：sudo apt-get -f install"
        die "安装未完成（退出码 $RC）" 2
    fi
    log "✓ 安装完成（依赖修复后重试成功）"
}

# ---------------------------------------------------------------- 自检
verify() {
    if [ ! -x "$INSTALL_ROOT/gwtool" ]; then
        die "安装后找不到可执行文件：$INSTALL_ROOT/gwtool" 3
    fi
    log "✓ 主程序已就位：$INSTALL_ROOT/gwtool"
    if [ -f "$INSTALL_ROOT/ocr/bin/tesseract" ]; then
        log "✓ 内置 OCR 已就位"
    else
        warn "未发现内置 OCR（扫描件识别会不可用）"
    fi
    # 运行库自检：缺库时程序会"点了没反应"，这里是唯一能提前说清楚的地方
    if command -v ldd >/dev/null 2>&1; then
        missing=$(ldd "$INSTALL_ROOT/gwtool" 2>/dev/null | awk '/not found/{print $1}' | sort -u)
        if [ -n "$missing" ]; then
            warn "缺少运行库："
            printf '%s\n' "$missing" | sed 's/^/    /' | tee -a "${LOG_FILE:-/dev/null}"
            log "  修复：sudo apt-get install -y $(printf '%s ' $missing)"
        else
            log "✓ 运行库齐全（ldd 无 not found）"
        fi
    fi
    # 无界面自检：不弹窗，验证 Qt 能起、OCR 能发现、种子库能读
    if command -v timeout >/dev/null 2>&1; then
        if QT_QPA_PLATFORM=offscreen timeout 60 "$INSTALL_ROOT/gwtool/gwtool.sh" --runtime-report \
                >>"${LOG_FILE:-/dev/null}" 2>&1; then
            log "✓ 无界面自检通过（--runtime-report）"
        else
            warn "无界面自检未通过，请执行：$INSTALL_ROOT/gwtool/gwtool.sh --startup-report"
        fi
    fi
}

summary() {
    log ""
    log "================ 安装成功 ================"
    log "启动方式："
    log "  1) 应用菜单搜索「公文汇编助手」"
    log "  2) 终端：$INSTALL_ROOT/gwtool/gwtool.sh"
    log "数据目录：~/.local/share/gwtool（首次启动自动建库，约 30 秒）"
    log "卸载：sudo dpkg -r $PKG_NAME"
    log "日志：${LOG_FILE:-（未创建）}"
    log "=========================================="
}

main() {
    init_log
    need_root "$@"
    check_arch
    check_glibc
    check_space
    pick_deb
    if [ "$MODE" = "check" ]; then
        log ""
        log "✓ 体检通过：环境满足安装条件（未安装任何东西）"
        exit 0
    fi
    wait_dpkg_lock
    install_deb
    verify
    summary
}

main "$@"
