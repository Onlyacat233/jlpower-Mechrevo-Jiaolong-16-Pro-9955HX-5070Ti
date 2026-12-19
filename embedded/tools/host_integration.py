#!/usr/bin/env python3
"""主机侧无硬件联调：node_sim（pty 假节点） <-> jlpower_cooler_bridge.py。

注意：这验证的是 **上位机桥 + 协议实现**（node_sim 复用 cooler_proto/cooler_control），
不覆盖 cooler_link_usb.c / main.c 的队列与 USB 驱动层；后者需要上板验证。

断言：
  1. 桥打开端口并发 PING；
  2. 节点回 TELEMETRY，桥能解码出 dev_type=WATER 并进入 HOST_AUTO（ha_count>=1）；
  3. 桥下发的 HOST_AUTO 水泵命令 >=45%%（节点应用值单独断言）；
  4. 节点按 1Hz 持续上报（telem>=2）；
  5. 桥退出时下发 LOCAL_FALLBACK(70,50)，节点切到 mode=1 并采用 70/50。

用法：python3 tools/host_integration.py
"""
from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import sys
import time
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE = os.path.join(ROOT, "..", "tools", "cooler-pwm-bridge", "jlpower_cooler_bridge.py")
NODE_SIM = os.path.join(ROOT, "test", "node_sim")


def fail(msg: str) -> None:
    print(f"INTEGRATION FAIL: {msg}", file=sys.stderr)
    raise SystemExit(1)


def read_line(pipe, timeout: float = 10.0) -> str:
    if pipe is None:
        fail("node_sim stdout unavailable")
    ready, _, _ = select.select([pipe], [], [], timeout)
    if not ready:
        fail("timeout waiting for node_sim pty path")
    return pipe.readline().strip()


def terminate(proc: Optional[subprocess.Popen], name: str) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    if not os.path.exists(BRIDGE):
        fail(f"bridge not found: {BRIDGE}")

    subprocess.check_call(["make", "-C", os.path.join(ROOT, "test"), "node_sim"],
                          stdout=subprocess.DEVNULL)

    sim = None
    bridge = None
    try:
        sim = subprocess.Popen([NODE_SIM], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        slave_path = read_line(sim.stdout)
        if not slave_path.startswith("/dev/pts/"):
            fail(f"unexpected pty path: {slave_path!r}")

        bridge = subprocess.Popen(
            [sys.executable, BRIDGE, "-p", slave_path, "--interval", "0.2", "--gpu-interval", "999"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        time.sleep(6.0)
        terminate(bridge, "bridge")
        time.sleep(1.0)  # 让节点读完 LOCAL_FALLBACK 兜底帧
        terminate(sim, "node_sim")
        sim_err = sim.stderr.read() if sim.stderr else ""
        bridge_err = bridge.stderr.read() if bridge.stderr else ""
    finally:
        terminate(bridge, "bridge")
        terminate(sim, "node_sim")

    print("--- bridge stderr ---")
    print(bridge_err.strip())
    print("--- node_sim stderr ---")
    print(sim_err.strip())

    if "connected" not in bridge_err:
        fail("bridge did not report connected node")

    match = re.search(
        r"stats: ping=(\d+) set_output=(\d+) telem=(\d+) mode=(\d+) duty=(\d+)/(\d+) "
        r"ha_count=(\d+) ha_duty=(\d+)/(\d+) exit_duty=(\d+)/(\d+)",
        sim_err,
    )
    if match is None:
        fail("node_sim stats line missing")
    (ping, set_output, telem, mode, duty0, duty1, ha_count, ha_d0, ha_d1, exit_d0,
     exit_d1) = (int(x) for x in match.groups())

    if ping < 1:
        fail("node did not receive PING")
    if ha_count < 1:
        fail("bridge never sent HOST_AUTO（telemetry 解码/dev_type 可能损坏）")
    if ha_d0 < 45:
        fail(f"HOST_AUTO water pump duty below 45% clamp: {ha_d0}")
    if telem < 2:
        fail(f"node sent too few telemetry frames: {telem}")
    if mode != 1:
        fail(f"node did not switch to LOCAL_FALLBACK on bridge exit: mode={mode}")
    if (exit_d0, exit_d1) != (70, 50):
        fail(f"exit fallback duty mismatch: {exit_d0}/{exit_d1} != 70/50")
    if (duty0, duty1) != (70, 50):
        fail(f"node applied duty mismatch after exit fallback: {duty0}/{duty1} != 70/50")

    print(f"INTEGRATION OK: ping={ping} ha_count={ha_count} ha_duty={ha_d0}/{ha_d1} "
          f"telem={telem} mode={mode} exit_duty={exit_d0}/{exit_d1} "
          f"(set_output_total={set_output} out_duty={duty0}/{duty1})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
