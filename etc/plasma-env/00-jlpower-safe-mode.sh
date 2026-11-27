#!/bin/sh
# 在 KWin 启动前消毒输出配置。
#
# 背景（2026-11-18）：direct 模式下 KDE 可能保存 300Hz 的输出配置；切到
# hybrid 后内屏挂在核显（eDP-1/eDP-2）上，而核显没有 300Hz 模式，KWin 会拿着
# 这个模式无限 "Modeset failed: Invalid argument"，导致桌面卡死。
# 补充（2026-11-27）：混合模式下 AMD 核显（DCN 3.1.5）在用户会话首次 modeset 时，
# 若同时启用 abmLevel>0、HDR（highDynamicRange）、广色域（wideColorGamut）或
# VRR（vrrPolicy），易触发内核硬锁死；登录器无这些配置可正常亮屏。
#
# 做法：仅当内屏挂在核显上时，删掉 eDP 的 mode 字段，并将 abmLevel 置 0、
# highDynamicRange/wideColorGamut 置 false、vrrPolicy 置 "Never"。
# 缩放、旋转等其它设置保持不变。
_safe_mode() {
    _owner=""
    _drm_sysfs="${JLPOWER_DRM_SYSFS:-/sys/class/drm}"
    for _c in "$_drm_sysfs"/card*-eDP-*; do
        [ -r "$_c/status" ] || continue
        [ "$(cat "$_c/status" 2>/dev/null)" = "connected" ] || continue
        _dev=$(readlink -f "$_c/device" 2>/dev/null)
        case "$_dev" in
            *0000:06:00.0*) _owner="igpu" ;;
            *0000:01:00.0*) _owner="nvidia" ;;
        esac
    done
    [ "$_owner" = "igpu" ] || return 0
    [ -f "$HOME/.config/kwinoutputconfig.json" ] || return 0

    /usr/bin/python3 - "$HOME/.config/kwinoutputconfig.json" <<'PY'
import json, pathlib, shutil, sys
p = pathlib.Path(sys.argv[1])
try:
    d = json.loads(p.read_text())
except Exception:
    sys.exit(0)
changed = False
for grp in d:
    for item in grp.get("data", []) or []:
        conn = item.get("connectorName") or ""
        if not conn.startswith("eDP"):
            continue
        if "mode" in item:
            item.pop("mode", None)
            changed = True
        if "abmLevel" in item and item["abmLevel"] != 0:
            item["abmLevel"] = 0
            changed = True
        if item.get("highDynamicRange"):
            item["highDynamicRange"] = False
            changed = True
        if item.get("wideColorGamut"):
            item["wideColorGamut"] = False
            changed = True
        if "vrrPolicy" in item and item["vrrPolicy"] != "Never":
            item["vrrPolicy"] = "Never"
            changed = True
if changed:
    bak = p.with_suffix(".json.bak")
    if not bak.exists():
        shutil.copy2(p, bak)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=4))
    tmp.replace(p)
    print("jlpower: 已消毒 eDP 显示配置（mode/HDR/WCG/VRR/ABM，混合模式安全启动）", file=sys.stderr)
PY
}
_safe_mode
