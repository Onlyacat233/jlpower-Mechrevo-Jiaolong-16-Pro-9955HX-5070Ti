#!/bin/sh
# 唤醒后重放当前档位：SMU 的 CO/PPT 写入不持久，休眠前后可能丢失。
# systemd 会在 pre/post 两个阶段调用本脚本，参数 $1 = pre|post，$2 = suspend|hibernate|...
[ "$1" = "post" ] || exit 0
sleep 2
gdbus call --system --dest org.jlpower --object-path /org/jlpower \
    --method org.jlpower.Control.Reapply >/dev/null 2>&1 || true
