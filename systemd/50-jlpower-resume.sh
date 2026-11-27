#!/bin/sh
# 睡前/唤醒钩子：
#   pre : 休眠前把 PCIe ASPM 切回 performance，保证 s2idle 处于已验证的稳态策略。
#   post: 唤醒后重放当前档位（SMU 的 CO/PPT 写入不持久，休眠前后可能丢失）。
ASPM_PATH="/sys/module/pcie_aspm/parameters/policy"

case "$1" in
  pre)
    [ -w "$ASPM_PATH" ] && printf 'performance\n' > "$ASPM_PATH" 2>/dev/null || true
    ;;
  post)
    sleep 2
    gdbus call --system --dest org.jlpower --object-path /org/jlpower \
        --method org.jlpower.Control.Reapply >/dev/null 2>&1 || true
    ;;
esac
