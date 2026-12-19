# 仅在「内屏确实由核显驱动」时，才限制 KWin 只用核显并关闭硬件叠加层。
# 背景：MUX 写入可能被 BIOS 静默回退；若面板实际在独显上而 KWin 被
# 强制只用核显，会找不到输出 → 登录后黑屏卡死（2026-11-18 踩过）。
# 补充（2026-11-27）：
#   1. KWIN_DRM_DEVICES 以冒号 ":" 分隔多 GPU 路径，绝不能直接传含冒号的
#      /dev/dri/by-path/pci-0000:06:00.0-card（会被拆成三个不存在的路径导致无输出卡死），
#      必须先解析为无冒号的真实节点 /dev/dri/cardN。
#   2. 混合模式下同步导出 KWIN_USE_OVERLAYS=0（与 plasmalogin 登录器一致）。
_drm_sysfs="${JLPOWER_DRM_SYSFS:-/sys/class/drm}"
for c in "$_drm_sysfs"/card*-eDP-*; do
    [ -r "$c/status" ] || continue
    [ "$(cat "$c/status" 2>/dev/null)" = "connected" ] || continue
    if readlink -f "$c/device" 2>/dev/null | grep -q '0000:06:00.0'; then
        _card=$(readlink -f "${JLPOWER_DRI_BY_PATH:-/dev/dri/by-path}/pci-0000:06:00.0-card" 2>/dev/null)
        if [ -z "$_card" ] || [ ! -e "$_card" ]; then
            _base=$(basename "$c")
            _card="/dev/dri/${_base%%-*}"
        fi
        case "$_card" in
            *:*) ;;
            /dev/dri/card*) export KWIN_DRM_DEVICES="$_card" ;;
        esac
        export KWIN_USE_OVERLAYS=0
        if [ -r /usr/share/glvnd/egl_vendor.d/50_mesa.json ]; then
            export __EGL_VENDOR_LIBRARY_FILENAMES=/usr/share/glvnd/egl_vendor.d/50_mesa.json
        fi
        if [ -r /usr/share/vulkan/icd.d/radeon_icd.json ]; then
            export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json
        fi
        break
    fi
done
unset _drm_sysfs _card _base
