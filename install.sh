#!/usr/bin/env bash
# jlpower 安装脚本
#
#   sudo ./install.sh            安装（幂等，可重复跑）
#   sudo ./install.sh --no-start  装完不启动 daemon（先跑 probe 更安全）
#   sudo ./install.sh --dry-run  只看要做什么
#   sudo ./install.sh --with-gui  同时安装 jlpower-gui 控制面板与 .desktop 快捷方式
#   sudo ./install.sh --uninstall 卸载（保留 /etc/jlpower 配置）
#   sudo ./install.sh --uninstall --purge  彻底卸载（连配置/状态/日志一起删）
#
# 想一键恢复原样，用 uninstall.sh（它会先恢复硬件默认再卸载）
#
# 设计原则：不覆盖你已改过的配置，不擅自装 AUR 包，不碰 Windows 分区。

set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX_LIB=/usr/lib/jlpower
PREFIX_BIN=/usr/local/bin
ETC=/etc/jlpower
DOC=/usr/share/doc/jlpower
KWIN=/usr/share/kwin/scripts/jlpower-shortcuts
DBUS=/usr/share/dbus-1/system.d/org.jlpower.conf
UNIT=/etc/systemd/system/jlpowerd.service
PCIEHP_UNIT=/etc/systemd/system/jlpower-pciehp.service
DRY=0
PURGE=0
UNINSTALL=0
NOSTART=0
WITH_GUI=0
MODE=""

for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    --with-gui|--gui) WITH_GUI=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --purge) PURGE=1 ;;
    --no-start) NOSTART=1 ;;
    --disable) MODE=disable ;;
    --enable)  MODE=enable ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "未知参数 $a" >&2; exit 2 ;;
  esac
done

C_OK=$'\e[32m'; C_WARN=$'\e[33m'; C_ERR=$'\e[31m'; C_DIM=$'\e[2m'; C_OFF=$'\e[0m'
say()  { printf '%s==>%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[!]%s %s\n' "$C_WARN" "$C_OFF" "$*"; }
die()  { printf '%s[x]%s %s\n' "$C_ERR" "$C_OFF" "$*" >&2; exit 1; }
run()  { if [ "$DRY" = 1 ]; then printf '   %s%s%s\n' "$C_DIM" "$*" "$C_OFF"; else "$@"; fi; }

[ "$(id -u)" = 0 ] || die "需要 root：sudo $0"

TARGET_USER="${SUDO_USER:-}"
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = root ]; then
  TARGET_USER="$(loginctl list-sessions --no-legend 2>/dev/null | awk '$2 >= 1000 {print $3; exit}' || true)"
fi
TARGET_HOME=""
TARGET_UID=""
if [ -n "$TARGET_USER" ]; then
  TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6 || true)"
  TARGET_UID="$(id -u "$TARGET_USER" 2>/dev/null || true)"
fi

run_user_bus() {
  local env_args=()
  if [ -n "$TARGET_UID" ]; then
    env_args+=(env "XDG_RUNTIME_DIR=/run/user/$TARGET_UID")
    [ -S "/run/user/$TARGET_UID/bus" ] && env_args+=("DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$TARGET_UID/bus")
  fi
  run sudo -u "$TARGET_USER" "${env_args[@]}" "$@"
}

write_autostart() {
  [ -n "$TARGET_USER" ] && [ -n "$TARGET_HOME" ] && [ -d "$TARGET_HOME" ] || return 0
  run install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.config/autostart"
  if [ "$DRY" = 0 ]; then
    cat > "$TARGET_HOME/.config/autostart/jlpower-tray.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=jlpower 托盘
Comment=场景化功耗控制
Exec=python3 $PREFIX_LIB/tray/jlpower-tray
Icon=preferences-system-power-management
X-KDE-autostart-after=panel
OnlyShowIn=KDE;
EOF
    chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.config/autostart/jlpower-tray.desktop"

    cat > "$TARGET_HOME/.config/autostart/jlpower-user.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=jlpower 会话总线转发器
Comment=让 KWin 全局快捷键能调到系统总线上的 jlpowerd
Exec=python3 $PREFIX_BIN/jlpower-user
X-KDE-autostart-after=panel
OnlyShowIn=KDE;
NoDisplay=true
EOF
    chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.config/autostart/jlpower-user.desktop"
  fi
}

# ---------------------------------------------------------------- 卸载 ----
if [ "$UNINSTALL" = 1 ]; then
  say "停止并移除服务"
  run systemctl disable --now jlpowerd.service 2>/dev/null || true
  run systemctl disable --now jlpower-pciehp.service 2>/dev/null || true
  # 托盘与转发器是用户会话里的普通进程，systemctl 管不到，要单独杀
  run pkill -f '/usr/local/bin/jlpower-user' 2>/dev/null || true
  run pkill -f 'jlpower-tray' 2>/dev/null || true
  run pkill -f '/usr/local/bin/jlpower-gui' 2>/dev/null || true
  run rm -f "$UNIT" "$PCIEHP_UNIT" "$DBUS"
  run rm -rf "$PREFIX_LIB" "$KWIN"
  run rm -f /usr/share/applications/jlpower-gui.desktop
  run sh -c "rm -f /usr/share/fish/vendor_completions.d/jlpower*.fish"
  run sh -c "rm -f /usr/share/bash-completion/completions/jlpower*"
  run sh -c "rm -f /usr/share/zsh/site-functions/_jlpower*"
  run rm -f "$PREFIX_BIN/jlpower" "$PREFIX_BIN/jlpowerd" "$PREFIX_BIN/jlpower-probe" \
    "$PREFIX_BIN/jlpower-tune" "$PREFIX_BIN/jlpower-user" "$PREFIX_BIN/jlpower-powerstat" \
    "$PREFIX_BIN/jlpower-top" "$PREFIX_BIN/jlpower-rescue" "$PREFIX_BIN/jlpower-kwin-reset" \
    "$PREFIX_BIN/jlpower-pciehp" "$PREFIX_BIN/jlpower-acpi-patch" "$PREFIX_BIN/jlpower-vf" \
    "$PREFIX_BIN/jlpower-gui"
  run rm -f /usr/lib/systemd/system-sleep/50-jlpower-resume.sh
  run rm -f /etc/udev/rules.d/61-jlpower-autosuspend.rules /etc/udev/rules.d/80-nvidia-pm.rules
  run rm -f /etc/sysctl.d/99-jlpower-power.conf
  run udevadm control --reload-rules 2>/dev/null || true
  run sysctl --system 2>/dev/null || true
  [ -n "$TARGET_HOME" ] && run sudo -u "$TARGET_USER" rm -f \
      "$TARGET_HOME/.config/plasma-workspace/env/kwin-drm.sh" \
      "$TARGET_HOME/.config/plasma-workspace/env/00-jlpower-safe-mode.sh" || true
  run systemctl daemon-reload
  [ -n "$TARGET_HOME" ] && run sudo -u "$TARGET_USER" rm -f \
      "$TARGET_HOME/.config/autostart/jlpower-tray.desktop" \
      "$TARGET_HOME/.config/autostart/jlpower-user.desktop" || true
  [ -n "$TARGET_USER" ] && run_user_bus kpackagetool6 --type KWin/Script --remove jlpower-shortcuts || true
  run rm -f /etc/modules-load.d/jlpower.conf
  if [ "$PURGE" = 1 ]; then
    say "清理配置、状态与日志"
    run rm -rf "$ETC" /var/lib/jlpower /var/log/jlpower /run/jlpower
    run rm -rf "$DOC"
  fi
  echo
  if [ "$PURGE" = 1 ]; then
    say "已彻底移除（含配置/状态/日志）"
  else
    warn "已卸载。配置保留在 $ETC，加 --purge 可一并删除。"
  fi
  warn "TLP 仍是关闭状态，需要的话手动：sudo systemctl enable --now tlp"
  exit 0
fi

# ------------------------------------------------- 临时关停 / 恢复 ----
if [ "$MODE" = disable ]; then
  say "关停 jlpower（不改动任何配置文件）"
  run systemctl disable --now jlpowerd 2>/dev/null || true
  run systemctl disable --now jlpower-pciehp.service 2>/dev/null || true
  if [ -f "$UNIT" ]; then
    run mv "$UNIT" "$UNIT.disabled"
  fi
  if [ -f "$PCIEHP_UNIT" ]; then
    run mv "$PCIEHP_UNIT" "$PCIEHP_UNIT.disabled"
  fi
  run systemctl daemon-reload
  run rm -f /etc/modules-load.d/jlpower.conf
  if [ -n "$TARGET_USER" ] && [ -n "$TARGET_HOME" ]; then
    run sudo -u "$TARGET_USER" rm -f \
        "$TARGET_HOME/.config/autostart/jlpower-tray.desktop" \
        "$TARGET_HOME/.config/autostart/jlpower-user.desktop"
    run pkill -f 'jlpower[-]tray$' || true
    run pkill -f 'jlpower[-]user$' || true
    run_user_bus kwriteconfig6 --file kwinrc --group Plugins \
        --key jlpower-shortcutsEnabled false || true
  fi
  echo
  say "已关停。状态："
  echo "  服务:      $(systemctl is-active jlpowerd 2>/dev/null || echo inactive)"
  echo "  自启动:    $(ls "$TARGET_HOME/.config/autostart" 2>/dev/null | grep -c jlpower || echo 0) 个"
  echo "  配置文件:  保留在 $ETC（未改动）"
  echo "  恢复命令:  sudo $0 --enable"
  exit 0
fi

if [ "$MODE" = enable ]; then
  say "恢复 jlpower"
  if [ -f "$UNIT.disabled" ]; then
    run mv "$UNIT.disabled" "$UNIT"
  fi
  if [ -f "$PCIEHP_UNIT.disabled" ]; then
    run mv "$PCIEHP_UNIT.disabled" "$PCIEHP_UNIT"
  fi
  run systemctl daemon-reload
  run systemctl enable jlpowerd.service
  run systemctl enable --now jlpower-pciehp.service 2>/dev/null || true
  run systemctl restart jlpowerd.service || warn "jlpowerd 重启失败，看 journalctl -u jlpowerd -n 30"
  run sh -c 'echo acpi_call > /etc/modules-load.d/jlpower.conf'
  run modprobe acpi_call 2>/dev/null || true
  write_autostart
  if [ -n "$TARGET_USER" ]; then
    run_user_bus kwriteconfig6 --file kwinrc --group Plugins \
        --key jlpower-shortcutsEnabled true || true
    run_user_bus qdbus6 org.kde.KWin /KWin reconfigure 2>/dev/null || true
  fi
  echo
  say "已恢复。托盘/转发器会在下次登录时自动启动"
  exit 0
fi

# ---------------------------------------------------------------- 前置 ----
say "检查依赖"
miss=()
for c in python3 iasl acpidump systemctl; do
  command -v "$c" >/dev/null || miss+=("$c")
done
[ ${#miss[@]} -eq 0 ] || warn "缺少命令：${miss[*]}（python3 必需，iasl/acpidump 只影响 EC 自动探测）"
python3 -c 'import gi.repository.GLib, gi.repository.Gio' 2>/dev/null || die "缺 python-gobject（跟 KDE 一起来的，不该缺）"

# EC 通道：acpi_call 必须是「内核版本匹配」或 DKMS 版
if ! lsmod | grep -q '^acpi_call'; then
  if pacman -Qq acpi_call >/dev/null 2>&1 || pacman -Qq acpi_call-dkms >/dev/null 2>&1; then
    say "加载 acpi_call"
    run modprobe acpi_call || warn "acpi_call 加载失败：试 sudo dkms autoinstall 后重试"
  else
    warn "未安装 acpi_call —— EC 性能档/风扇/TGP 全部不可用"
    warn "  推荐 DKMS 版（内核升级不用重装）：sudo pacman -S acpi_call-dkms"
    warn "  或精确版：sudo pacman -S acpi_call"
  fi
fi
# 开机自动加载
if [ -d /etc/modules-load.d ]; then
  run sh -c 'echo acpi_call > /etc/modules-load.d/jlpower.conf'
fi
command -v ryzenadj >/dev/null || warn "未安装 ryzenadj（CPU PPT/降压需要）：yay -S ryzenadj"
command -v stress-ng >/dev/null || warn "未安装 stress-ng（调优验证需要）：sudo pacman -S stress-ng"

# ---------------------------------------------------------------- 文件 ----
say "安装文件"
run install -d "$PREFIX_LIB" "$ETC" "$DOC" "$(dirname "$DBUS")" "$(dirname "$KWIN")"
run rm -rf "$PREFIX_LIB/jlpower"
run cp -r "$SRC/lib/jlpower" "$PREFIX_LIB/"
run find "$PREFIX_LIB" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
run install -m 755 "$SRC/bin/jlpower" "$SRC/bin/jlpowerd" "$SRC/bin/jlpower-probe" \
    "$SRC/bin/jlpower-tune" "$SRC/bin/jlpower-user" "$SRC/bin/jlpower-powerstat" \
    "$SRC/bin/jlpower-top" "$SRC/bin/jlpower-rescue" \
    "$SRC/bin/jlpower-kwin-reset" "$SRC/bin/jlpower-pciehp" "$SRC/bin/jlpower-acpi-patch" "$SRC/bin/jlpower-vf" "$PREFIX_BIN/"
# cp -r 会保留源文件模式；仓库里可能是 600，会让普通用户读不到库
run chmod -R a+rX "$PREFIX_LIB"
run rm -rf "$PREFIX_LIB/tray"
run cp -r "$SRC/tray" "$PREFIX_LIB/"
run chmod 755 "$PREFIX_LIB/tray/jlpower-tray"
if [ "$WITH_GUI" = 1 ]; then
  say "安装 jlpower-gui 控制面板"
  if [ -d "$SRC/gui/jlpower_gui" ] && [ -f "$SRC/bin/jlpower-gui" ]; then
    run install -d "$PREFIX_LIB/gui" /usr/share/applications
    run rm -rf "$PREFIX_LIB/gui/jlpower_gui"
    run cp -r "$SRC/gui/jlpower_gui" "$PREFIX_LIB/gui/"
    run find "$PREFIX_LIB/gui" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
    run chmod -R a+rX "$PREFIX_LIB/gui"
    run install -m 755 "$SRC/bin/jlpower-gui" "$PREFIX_BIN/"
    if python3 -c 'import PySide6, pyqtgraph' >/dev/null 2>&1; then
      echo "   依赖检查通过（PySide6 + PyQtGraph）"
    else
      warn "未检测到 PySide6 / PyQtGraph，jlpower-gui 暂时无法启动"
      warn "  安装：sudo pacman -S --needed pyside6 python-pyqtgraph"
    fi
    if [ "$DRY" = 0 ]; then
      cat > /usr/share/applications/jlpower-gui.desktop <<EOF
[Desktop Entry]
Type=Application
Name=jlpower 控制面板
Comment=蛟龙 16 Pro 性能调优与散热控制中心
Exec=$PREFIX_BIN/jlpower-gui
Icon=preferences-system-power-management
Terminal=false
Categories=System;Settings;Utility;
Keywords=jlpower;power;profile;fan;gpu;cpu;
StartupNotify=true
EOF
      chmod 644 /usr/share/applications/jlpower-gui.desktop
    else
      printf '   %s写入 /usr/share/applications/jlpower-gui.desktop%s\n' "$C_DIM" "$C_OFF"
    fi
  else
    warn "未找到 gui/jlpower_gui 或 bin/jlpower-gui，跳过 GUI 安装"
  fi
fi
run cp -r "$SRC/docs/." "$DOC/" 2>/dev/null || true
run install -m 644 "$SRC/README.md" "$DOC/README.md"
run chmod -R a+rX "$DOC"
run install -m 644 "$SRC/dbus/org.jlpower.conf" "$DBUS"
run install -m 644 "$SRC/systemd/jlpowerd.service" "$UNIT"
run install -m 644 "$SRC/systemd/jlpower-pciehp.service" "$PCIEHP_UNIT"
# 唤醒后重放 SMU 设置（CO/PPT 不持久）
run install -m 755 "$SRC/systemd/50-jlpower-resume.sh" /usr/lib/systemd/system-sleep/50-jlpower-resume.sh
# KWin 脚本必须用 kpackagetool6 装到用户级，否则 KPackageStructure 不认；
# 旧的 /usr/share 副本要清掉，避免同一个 Id 出现两份
run rm -rf "$KWIN"
if [ -n "$TARGET_USER" ] && [ -n "$TARGET_HOME" ]; then
  run_user_bus kpackagetool6 --type KWin/Script --remove jlpower-shortcuts >/dev/null 2>&1 || true
  run sudo -u "$TARGET_USER" rm -rf "$TARGET_HOME/.local/share/kwin/scripts/jlpower-shortcuts"
  run_user_bus kpackagetool6 --type KWin/Script --install "$SRC/kwin/jlpower-shortcuts" \
      || warn "KWin 脚本安装失败（快捷键将不可用）"
fi

say "安装系统级节能配置（udev / sysctl）"
if [ -f "$SRC/etc/udev/61-jlpower-autosuspend.rules" ]; then
  run install -m 644 "$SRC/etc/udev/61-jlpower-autosuspend.rules" /etc/udev/rules.d/
  run udevadm control --reload-rules 2>/dev/null || true
fi
if [ -f "$SRC/etc/udev/80-nvidia-pm.rules" ]; then
  run install -m 644 "$SRC/etc/udev/80-nvidia-pm.rules" /etc/udev/rules.d/
  run udevadm control --reload-rules 2>/dev/null || true
fi
if [ -f "$SRC/etc/sysctl/99-jlpower-power.conf" ]; then
  run install -m 644 "$SRC/etc/sysctl/99-jlpower-power.conf" /etc/sysctl.d/
  run sysctl --system 2>/dev/null || true
fi

say "安装会话级脚本（显示配置守卫）"
if [ -n "$TARGET_USER" ] && [ -n "$TARGET_HOME" ] && [ -d "$SRC/etc/plasma-env" ]; then
  _envdir="$TARGET_HOME/.config/plasma-workspace/env"
  run install -d -o "$TARGET_USER" -g "$TARGET_USER" "$_envdir"
  for f in "$SRC"/etc/plasma-env/*.sh; do
    [ -f "$f" ] || continue
    _dst="$_envdir/$(basename "$f")"
    run install -m 644 -o "$TARGET_USER" -g "$TARGET_USER" "$f" "$_dst"
  done
fi

say "安装 shell 补全（fish / bash / zsh）"
if [ -d "$SRC/completions" ]; then
  run install -d /usr/share/fish/vendor_completions.d \
                 /usr/share/bash-completion/completions \
                 /usr/share/zsh/site-functions
  run install -m 644 "$SRC"/completions/fish/*.fish /usr/share/fish/vendor_completions.d/
  run install -m 644 "$SRC"/completions/bash/* /usr/share/bash-completion/completions/
  run install -m 644 "$SRC"/completions/zsh/* /usr/share/zsh/site-functions/
fi

say "安装配置（已存在则不覆盖）"
# 旧版的日志路径是单文件，和 systemd 的 LogsDirectory 冲突，自动迁移
if [ -f "$ETC/jlpower.toml" ] && grep -q '/var/log/jlpower.log' "$ETC/jlpower.toml"; then
  run sed -i 's|/var/log/jlpower.log|/var/log/jlpower/jlpower.log|' "$ETC/jlpower.toml"
  echo "   已把日志路径迁移到 /var/log/jlpower/jlpower.log"
fi
for f in jlpower.toml profiles.toml; do
  if [ -f "$ETC/$f" ]; then
    echo "   保留现有 $ETC/$f"
  else
    run install -m 644 "$SRC/etc/$f" "$ETC/$f"
  fi
done

# ---------------------------------------------------------------- TLP ------
say "让 TLP 让位（它和 jlpower 抢同一批 sysfs 旋钮）"
if systemctl is-active --quiet tlp 2>/dev/null; then
  run systemctl disable --now tlp.service
  warn "TLP 已关闭。想恢复：sudo systemctl enable --now tlp.service jlpowerd 二选一"
fi
systemctl is-active --quiet tlp-pd 2>/dev/null && run systemctl disable --now tlp-pd.service || true

# ---------------------------------------------------------------- 服务 ----
say "启用 jlpowerd"
run systemctl daemon-reload
run dbus-send --system --type=method_call --dest=org.freedesktop.DBus / \
    org.freedesktop.DBus.ReloadConfig 2>/dev/null || true
if [ "$NOSTART" = 1 ]; then
  run systemctl enable jlpowerd.service
  run systemctl enable jlpower-pciehp.service
  warn "按 --no-start 装好了但没启动。先跑只读探测：sudo jlpower-probe"
  warn "确认 EC 通道正常后再启动：sudo systemctl start jlpowerd"
else
  run systemctl enable jlpowerd.service
  run systemctl enable --now jlpower-pciehp.service || warn "jlpower-pciehp 启动失败"
  run systemctl restart jlpowerd.service || warn "jlpowerd 重启失败"
  sleep 1
  if [ "$DRY" = 0 ]; then
    if systemctl is-active --quiet jlpowerd; then
      say "jlpowerd 运行中（已应用一次 on_ac 档位）"
    else
      warn "jlpowerd 没起来，看日志：journalctl -u jlpowerd -n 50"
    fi
  fi
fi

# ---------------------------------------------------------------- 用户态 ---
if [ -n "$TARGET_USER" ] && [ -n "$TARGET_HOME" ] && [ -d "$TARGET_HOME" ]; then
  say "为用户 $TARGET_USER 配置托盘与快捷键"
  write_autostart
  if [ "$DRY" = 0 ]; then
    # 立刻拉起转发器，不用等重登
    if ! pgrep -u "$TARGET_USER" -f "jlpower-user" >/dev/null 2>&1; then
      sudo -u "$TARGET_USER" env "XDG_RUNTIME_DIR=/run/user/$TARGET_UID" \
          nohup python3 "$PREFIX_BIN/jlpower-user" >/dev/null 2>&1 &
    fi
  fi
  run_user_bus kwriteconfig6 --file kwinrc --group Plugins \
      --key jlpower-shortcutsEnabled true || warn "KWin 脚本启用失败，可在 系统设置→窗口管理→KWin 脚本 手动勾选"
  run_user_bus qdbus6 org.kde.KWin /KWin reconfigure 2>/dev/null || true
fi

echo
say "完成"
cat <<EOF

下一步（按顺序）：
  1) sudo jlpower-probe           # 确认 EC/MUX/CPU/GPU 四条通道都通
  2) jlpower status               # 看当前档位
  3) jlpower game | silent | ...  # 手动切档
  4) 键位：系统设置 → 键盘 → 快捷键，搜 jlpower 可改 Meta+Shift+F1..F7
  5) 降压调优：sudo jlpower-tune status 然后 sudo jlpower-tune sweep

MUX 切换记得重启才生效：jlpower mux hybrid
配置文件：$ETC（改完 jlpower reload）
日志：journalctl -u jlpowerd -f
EOF
if [ "$WITH_GUI" = 1 ]; then
  echo "图形界面：jlpower-gui（或应用菜单中的「jlpower 控制面板」）"
fi
