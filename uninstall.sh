#!/usr/bin/env bash
# jlpower 一键恢复原样
#
#   sudo ./uninstall.sh             恢复硬件默认 + 彻底卸载（含配置/状态/日志）
#   sudo ./uninstall.sh --keep-config   保留 /etc/jlpower 配置
#   sudo ./uninstall.sh --with-tlp      顺带重新启用 TLP
#   sudo ./uninstall.sh --dry-run       只看要做什么
#
# 会做的事：
#   1. 把 CPU / GPU / EC 恢复到出厂默认（jlpower restore）
#   2. 停止并删除守护进程、命令、库、systemd 单元、唤醒 hook
#   3. 删除 udev 规则、sysctl 配置、Plasma 会话脚本
#   4. 删除 KWin 快捷键脚本、托盘自启项、shell 补全
#   5. 默认连配置、状态、日志一起删（--keep-config 可保留配置）
#
# 不会做的事：
#   * 不碰 EFI 变量（MUX 的变更请用 jlpower mux restore 单独处理）
#   * 不碰 /etc/cmdline.d（那是你自己放的内核参数）
#   * 物理性能键可随时重新接管 EC 性能档（卸载前会先执行 jlpower restore 复位静音位并恢复均衡档）

set -u
cd "$(dirname "${BASH_SOURCE[0]}")"

C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_DIM=$'\033[2m'; C_OFF=$'\033[0m'
say()  { printf '%s==>%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[!]%s %s\n' "$C_WARN" "$C_OFF" "$*"; }

DRY=0; KEEP=0; TLP=0
for a in "$@"; do
  case "$a" in
    --dry-run)     DRY=1 ;;
    --keep-config) KEEP=1 ;;
    --with-tlp)    TLP=1 ;;
    -h|--help)     sed -n '2,24p' "$0"; exit 0 ;;
    *) echo "未知参数: $a" >&2; exit 2 ;;
  esac
done

run() { if [ "$DRY" = 1 ]; then printf '   %s%s%s\n' "$C_DIM" "$*" "$C_OFF"; else "$@"; fi; }

if [ "$(id -u)" != 0 ]; then
  echo "请用 sudo 运行：sudo ./uninstall.sh" >&2
  exit 1
fi

# ---- 1. 硬件恢复默认 ----
if command -v jlpower >/dev/null 2>&1; then
  say "恢复硬件默认（CPU / GPU / EC）"
  if [ "$DRY" = 1 ]; then
    echo "   ${C_DIM}jlpower restore --yes${C_OFF}"
  else
    jlpower restore --yes 2>&1 | sed 's/^/   /' || warn "restore 失败，继续卸载"
  fi
else
  warn "未找到 jlpower，跳过硬件恢复"
fi

# ---- 2. 卸载文件与服务 ----
say "卸载 jlpower"
ARGS=(--uninstall)
[ "$KEEP" = 1 ] || ARGS+=(--purge)
[ "$DRY" = 1 ] && ARGS+=(--dry-run)
bash ./install.sh "${ARGS[@]}"

# ---- 3. 可选：恢复 TLP ----
if [ "$TLP" = 1 ]; then
  say "重新启用 TLP"
  run systemctl unmask tlp 2>/dev/null || true
  run systemctl enable --now tlp 2>/dev/null || warn "TLP 启用失败，请手动检查"
fi

echo
say "完成"
cat <<'TIP'
   还需要手动处理的（如果有）：
     * 内核参数      /etc/cmdline.d/ 里你自己放的文件
     * 显卡模式      EFI 变量未改动；要回退用 jlpower mux restore（卸载前执行）
     * 显示配置守卫  已删除；若混合模式黑屏，重装后可用 jlpower-kwin-reset
     * KDE 输出配置  ~/.config/kwinoutputconfig.json 未改动
TIP
