#!/usr/bin/env python3
"""Host bridge linking jlpowerd telemetry & thermals to external 25 kHz PWM MCU nodes.

Supports independent or cooperative Blower (dev_type=0x01) and Water (dev_type=0x02)
ESP-IDF nodes over USB-CDC serial and/or Wi-Fi UDP using CRC-8/MAXIM binary frames,
with optional legacy ASCII fallback (--protocol ascii).

Design invariants (following jiaolong-power AGENTS.md):
  - Never invokes nvidia-smi when /sys/bus/pci/devices/0000:01:00.0/power_state != 'D0'.
  - Throttles active nvidia-smi queries and avoids waking an idle dGPU in hybrid mode.
  - Reads /run/jlpower/hud_mode.txt and /run/jlpower/hud_fan.txt directly instead of /proc/acpi/call.
  - Caches k10temp hwmon path to avoid per-tick sysfs directory scans.
  - Pure Python stdlib (termios + socket + struct, zero pip dependencies).
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
from dataclasses import dataclass, field
from pathlib import Path

GPU_POWER_STATE_PATH = Path("/sys/bus/pci/devices/0000:01:00.0/power_state")
HUD_MODE_PATH = Path("/run/jlpower/hud_mode.txt")
HUD_FAN_PATH = Path("/run/jlpower/hud_fan.txt")

# Binary frame protocol constants (SOF + VER + SEQ + CMD + LEN + PAYLOAD + CRC8/MAXIM)
SOF = b"\xAA\x55"
PROTO_VER = 0x01
MAX_PAYLOAD_LEN = 32

CMD_PING_INFO = 0x01
CMD_SET_OUTPUT = 0x02
RSP_TELEMETRY = 0x82

DEV_TYPE_BLOWER = 0x01
DEV_TYPE_WATER = 0x02

MODE_HOST_AUTO = 0
MODE_LOCAL_FALLBACK = 1
MODE_MANUAL_TEST = 2

DUTY_KEEP = 0xFF
WATER_PUMP_MIN_DUTY = 45

FAULT_CH0_STALL = 0x01
FAULT_CH1_STALL = 0x02
FAULT_HEARTBEAT_TIMEOUT = 0x04
FAULT_WATER_TEMP = 0x08

RPM_UNAVAILABLE = 0xFFFF
TEMP_UNAVAILABLE = -32768

_SET_OUTPUT_STRUCT = struct.Struct("<BB4B")
_TELEMETRY_STRUCT = struct.Struct("<BBBB4B4Hh")

_HEAVY_PROFILES = ("game", "ai", "unlimited")

# (temp_c, pwm_pct) piecewise linear curves by jlpower profile (blower solo)
PROFILE_CURVES: dict[str, list[tuple[float, int]]] = {
    "silent": [(45.0, 15), (65.0, 22), (80.0, 32), (90.0, 45)],
    "battery": [(45.0, 0), (65.0, 20), (80.0, 30), (90.0, 40)],
    "present": [(45.0, 18), (65.0, 28), (78.0, 40), (88.0, 55)],
    "dorm": [(45.0, 18), (65.0, 28), (80.0, 40), (90.0, 55)],
    "dorm_game": [(45.0, 28), (62.0, 42), (75.0, 62), (85.0, 82)],
    "office": [(45.0, 22), (62.0, 32), (75.0, 48), (85.0, 65), (92.0, 80)],
    "ai": [(45.0, 32), (60.0, 48), (72.0, 68), (82.0, 88), (90.0, 100)],
    "game": [(45.0, 35), (58.0, 52), (70.0, 72), (80.0, 90), (88.0, 100)],
    "unlimited": [(45.0, 45), (58.0, 65), (70.0, 85), (78.0, 100)],
}

# (water_temp_c, rad_fan_pwm_pct) piecewise linear curves by jlpower profile
WATER_FAN_CURVES: dict[str, list[tuple[float, int]]] = {
    "silent": [(26.0, 20), (32.0, 28), (38.0, 42), (44.0, 58)],
    "battery": [(26.0, 15), (32.0, 24), (38.0, 36), (44.0, 50)],
    "present": [(26.0, 22), (32.0, 34), (38.0, 50), (44.0, 68)],
    "dorm": [(26.0, 22), (32.0, 32), (38.0, 46), (44.0, 62)],
    "dorm_game": [(26.0, 28), (32.0, 44), (37.0, 68), (42.0, 88), (45.0, 100)],
    "office": [(26.0, 25), (32.0, 38), (38.0, 58), (44.0, 80)],
    "ai": [(26.0, 30), (32.0, 48), (37.0, 72), (42.0, 95), (45.0, 100)],
    "game": [(26.0, 32), (32.0, 52), (37.0, 78), (42.0, 100)],
    "unlimited": [(26.0, 45), (32.0, 68), (36.0, 90), (40.0, 100)],
}

WATER_PUMP_BASE: dict[str, int] = {
    "silent": 50,
    "battery": 50,
    "present": 60,
    "dorm": 55,
    "dorm_game": 75,
    "office": 60,
    "ai": 85,
    "game": 85,
    "unlimited": 100,
}

_RE_MODE = re.compile(r"^\s*([a-zA-Z0-9_-]+)")
_RE_FANS = re.compile(r"CPU\s+(\d+|-)\s*/\s*GPU\s+(\d+|-)\s*RPM")


def crc8_maxim(data: bytes) -> int:
    """Compute CRC-8/MAXIM (poly 0x31 / reflected 0x8C, init 0x00, xorout 0x00)."""
    crc = 0x00
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 0x01:
                crc = (crc >> 1) ^ 0x8C
            else:
                crc >>= 1
    return crc & 0xFF


def encode_frame(cmd: int, payload: bytes, seq: int) -> bytes:
    """Encode a binary frame: SOF(2) + VER(1) + SEQ(1) + CMD(1) + LEN(1) + PAYLOAD + CRC8(1)."""
    if len(payload) > MAX_PAYLOAD_LEN:
        raise ValueError(f"payload too long: {len(payload)} > {MAX_PAYLOAD_LEN}")
    body = bytes((PROTO_VER, seq & 0xFF, cmd & 0xFF, len(payload))) + payload
    return SOF + body + bytes((crc8_maxim(body),))


def encode_ping(seq: int) -> bytes:
    return encode_frame(CMD_PING_INFO, b"", seq)


def encode_set_output(
    seq: int,
    duty: tuple[int, int, int, int],
    mode: int = MODE_HOST_AUTO,
    ttl_sec: int = 10,
) -> bytes:
    payload = _SET_OUTPUT_STRUCT.pack(
        mode & 0xFF,
        ttl_sec & 0xFF,
        *(int(d) & 0xFF for d in duty),
    )
    return encode_frame(CMD_SET_OUTPUT, payload, seq)


@dataclass
class Telemetry:
    dev_type: int
    dev_id: int
    run_state: int
    fault_bits: int
    duty: tuple[int, int, int, int]
    rpm: tuple[int, int, int, int]
    temp_x10: int

    @property
    def water_temp_c(self) -> float | None:
        if self.temp_x10 == TEMP_UNAVAILABLE:
            return None
        return self.temp_x10 / 10.0


def decode_telemetry(payload: bytes) -> Telemetry:
    if len(payload) != _TELEMETRY_STRUCT.size:
        raise ValueError(f"invalid telemetry len: {len(payload)} != {_TELEMETRY_STRUCT.size}")
    vals = _TELEMETRY_STRUCT.unpack(payload)
    return Telemetry(
        dev_type=vals[0],
        dev_id=vals[1],
        run_state=vals[2],
        fault_bits=vals[3],
        duty=(vals[4], vals[5], vals[6], vals[7]),
        rpm=(vals[8], vals[9], vals[10], vals[11]),
        temp_x10=vals[12],
    )


class FrameParser:
    """Stateful byte-stream parser for SOF(0xAA55) + VER + SEQ + CMD + LEN + PAYLOAD + CRC8."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[tuple[int, int, bytes]]:
        if chunk:
            self._buf.extend(chunk)
        frames: list[tuple[int, int, bytes]] = []
        while True:
            idx = self._buf.find(SOF)
            if idx < 0:
                if self._buf and self._buf[-1] == SOF[0]:
                    del self._buf[:-1]
                else:
                    self._buf.clear()
                break
            if idx > 0:
                del self._buf[:idx]
            if len(self._buf) < 7:
                break
            length = self._buf[5]
            if length > MAX_PAYLOAD_LEN:
                del self._buf[:2]
                continue
            total_len = 6 + length + 1
            if len(self._buf) < total_len:
                break
            body = bytes(self._buf[2 : 6 + length])
            crc = self._buf[6 + length]
            if crc8_maxim(body) == crc:
                seq = self._buf[3]
                cmd = self._buf[4]
                payload = bytes(self._buf[6 : 6 + length])
                frames.append((seq, cmd, payload))
                del self._buf[:total_len]
            else:
                del self._buf[:2]
        return frames


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def find_k10temp_input() -> Path | None:
    """Locate AMD k10temp Tctl temp1_input path once so the daemon can cache it."""
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read_text(Path(hw) / "name")
        if name == "k10temp":
            inp = Path(hw) / "temp1_input"
            if inp.exists():
                return inp
    return None


def read_cpu_temp(cached_path: Path | None) -> tuple[float | None, Path | None]:
    """Read CPU Tctl in deg C, caching the resolved sysfs hwmon path."""
    path = cached_path if cached_path is not None else find_k10temp_input()
    if path is None:
        return None, None
    raw = read_text(path)
    if raw is None:
        # Invalidate cache if hwmon index shifted after suspend/driver reload
        path = find_k10temp_input()
        raw = read_text(path) if path is not None else None
    if raw is None:
        return None, path
    try:
        return float(raw) / 1000.0, path
    except ValueError:
        return None, path


def read_hud_state() -> tuple[str, int | None, int | None]:
    """Read current jlpower profile and chassis CPU/GPU fan RPM from daemon HUD cache."""
    profile = "office"
    mode_txt = read_text(HUD_MODE_PATH)
    if mode_txt:
        m = _RE_MODE.match(mode_txt)
        if m:
            profile = m.group(1).lower()

    cpu_rpm: int | None = None
    gpu_rpm: int | None = None
    fan_txt = read_text(HUD_FAN_PATH)
    if fan_txt:
        m = _RE_FANS.search(fan_txt)
        if m:
            cpu_rpm = int(m.group(1)) if m.group(1) != "-" else None
            gpu_rpm = int(m.group(2)) if m.group(2) != "-" else None
    return profile, cpu_rpm, gpu_rpm


def read_gpu_temp_safe(profile: str, gpu_rpm: int | None) -> float | None:
    """Safely read NVIDIA dGPU temperature ONLY when PCI power_state == 'D0' and active.
    Strictly skips D3hot / D3cold and avoids resetting RTD3 idle timer in quiet profiles."""
    pstate = read_text(GPU_POWER_STATE_PATH)
    if pstate != "D0":
        return None
    # If not in heavy mode and GPU fan is 0 RPM, let NVIDIA RTD3 idle cleanly without querying
    if profile not in _HEAVY_PROFILES and (gpu_rpm is None or gpu_rpm <= 0):
        return None
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=temperature.gpu,utilization.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.DEVNULL,
            timeout=1.5,
            text=True,
        ).strip()
        first = out.splitlines()[0].split(",")
        temp_c = float(first[0].strip())
        util = float(first[1].strip()) if len(first) > 1 else 0.0
        pwr = float(first[2].strip()) if len(first) > 2 else 0.0
        # If idle in D0, do not treat stale wake reading as hot driver
        if util == 0.0 and pwr < 15.0 and profile not in _HEAVY_PROFILES:
            return None
        return temp_c
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def interpolate_curve(curve: list[tuple[float, int]], temp_c: float) -> int:
    """Piecewise-linear interpolation clamped at endpoints."""
    if temp_c <= curve[0][0]:
        return curve[0][1]
    if temp_c >= curve[-1][0]:
        return curve[-1][1]
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if t0 <= temp_c <= t1:
            frac = (temp_c - t0) / max(t1 - t0, 1e-6)
            return int(round(p0 + frac * (p1 - p0)))
    return curve[-1][1]


def _smooth_duty(target: int, prev_pwm: int | None, low_clamp: int = 0) -> int:
    target = max(low_clamp, min(100, target))
    if prev_pwm is None:
        return target
    delta = target - prev_pwm
    if abs(delta) <= 2 and target not in (low_clamp, 100):
        return prev_pwm
    if delta > 15:
        return min(100, prev_pwm + 15)
    if delta < -5:
        return max(low_clamp, prev_pwm - 5)
    return target


def _effective_chip_temp(cpu_temp: float | None, gpu_temp: float | None) -> float:
    candidates = []
    if cpu_temp is not None:
        candidates.append(cpu_temp)
    if gpu_temp is not None:
        candidates.append(gpu_temp + 5.0)
    return max(candidates) if candidates else 50.0


def compute_target_pwm(
    profile: str,
    cpu_temp: float | None,
    gpu_temp: float | None,
    cpu_rpm: int | None,
    gpu_rpm: int | None,
    prev_pwm: int | None,
) -> int:
    """Compute target external blower duty (0..100) with chassis-fan boost & ramp smoothing."""
    curve = PROFILE_CURVES.get(profile, PROFILE_CURVES["office"])
    eff_temp = _effective_chip_temp(cpu_temp, gpu_temp)
    target = interpolate_curve(curve, eff_temp)

    # Chassis fan boost: if internal fans spin fast (>= 3600 RPM), assist with positive pressure
    max_rpm = max((r for r in (cpu_rpm, gpu_rpm) if r is not None), default=0)
    if max_rpm >= 4500:
        target = max(target, 80 if profile in _HEAVY_PROFILES else 60)
    elif max_rpm >= 3600:
        target = max(target, 60 if profile in _HEAVY_PROFILES else 45)

    return _smooth_duty(target, prev_pwm, low_clamp=0)


def compute_water_targets(
    profile: str,
    cpu_temp: float | None,
    gpu_temp: float | None,
    water_temp_c: float | None,
    prev_pump: int | None,
    prev_fan: int | None,
) -> tuple[int, int]:
    """Compute (pump_duty, rad_fan_duty) for a water-cooling node."""
    eff_temp = _effective_chip_temp(cpu_temp, gpu_temp)
    pump_target = WATER_PUMP_BASE.get(profile, 60)
    if (water_temp_c is not None and water_temp_c >= 38.0) or eff_temp >= 85.0:
        pump_target = max(pump_target, 95)
    pump_duty = _smooth_duty(pump_target, prev_pump, low_clamp=WATER_PUMP_MIN_DUTY)

    if water_temp_c is not None:
        fan_curve = WATER_FAN_CURVES.get(profile, WATER_FAN_CURVES["office"])
        fan_target = interpolate_curve(fan_curve, water_temp_c)
        if eff_temp >= 88.0:
            fan_target = max(fan_target, 85)
    else:
        # No NTC probe: fall back to chip temp curve
        fan_target = interpolate_curve(PROFILE_CURVES.get(profile, PROFILE_CURVES["office"]), eff_temp)

    fan_duty = _smooth_duty(fan_target, prev_fan, low_clamp=0)
    return pump_duty, fan_duty


def compute_blower_coop_pwm(
    profile: str,
    cpu_temp: float | None,
    gpu_temp: float | None,
    cpu_rpm: int | None,
    gpu_rpm: int | None,
    water_temp_c: float | None,
    prev_pwm: int | None,
) -> int:
    """Compute cooperative blower duty when running alongside an active water node."""
    eff_temp = _effective_chip_temp(cpu_temp, gpu_temp)
    water_hot = water_temp_c is not None and water_temp_c >= 38.0
    if eff_temp < 78.0 and not water_hot:
        # Water handles core heat; keep blower gentle for VRM/SSD/RAM airflow
        base = 20 if profile in ("silent", "battery") else 32
        return _smooth_duty(base, prev_pwm, low_clamp=0)
    # High load or warm loop: blend up toward full solo blower curve
    solo = compute_target_pwm(profile, cpu_temp, gpu_temp, cpu_rpm, gpu_rpm, None)
    return _smooth_duty(max(40, solo), prev_pwm, low_clamp=0)


class RawSerialPort:
    """Minimal pure-stdlib non-blocking USB-CDC serial transport at 115200 8N1."""

    def __init__(self, device: str, baud: int = 115200) -> None:
        self.device = device
        self.baud = baud
        self.fd: int | None = None

    def open(self) -> None:
        fd = os.open(self.device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(fd)
            attrs[0] = 0  # iflag
            attrs[1] = 0  # oflag
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0  # lflag (raw)
            speed = getattr(termios, f"B{self.baud}", termios.B115200)
            attrs[4] = speed
            attrs[5] = speed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except Exception:
            os.close(fd)
            raise
        self.fd = fd

    def send_bytes(self, data: bytes) -> None:
        if self.fd is None:
            raise OSError("serial port not open")
        os.write(self.fd, data)

    def send_line(self, line: str) -> None:
        self.send_bytes((line.rstrip("\r\n") + "\n").encode("ascii"))

    def read_available(self) -> bytes:
        if self.fd is None:
            return b""
        try:
            return os.read(self.fd, 512)
        except BlockingIOError:
            return b""

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class UdpNodeTransport:
    """Non-blocking UDP transport for Wi-Fi ESP-IDF nodes using the same binary frames."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.sock: socket.socket | None = None

    def open(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        self.sock = sock

    def send_bytes(self, data: bytes) -> None:
        if self.sock is None:
            raise OSError("udp socket not open")
        self.sock.sendto(data, (self.host, self.port))

    def read_available(self) -> bytes:
        if self.sock is None:
            return b""
        chunks = bytearray()
        while True:
            try:
                data, _addr = self.sock.recvfrom(512)
                if not data:
                    break
                chunks.extend(data)
            except BlockingIOError:
                break
        return bytes(chunks)

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


@dataclass
class NodeState:
    name: str
    transport: RawSerialPort | UdpNodeTransport
    parser: FrameParser = field(default_factory=FrameParser)
    dev_type: int | None = None
    telemetry: Telemetry | None = None
    seq: int = 0
    prev_duty: tuple[int, int] = (0, 0)
    last_sent_duty: tuple[int, int] | None = None
    last_sent_time: float = 0.0
    stall_notified: bool = False

    def next_seq(self) -> int:
        s = self.seq
        self.seq = (self.seq + 1) & 0xFF
        return s


def discover_serial_ports() -> list[str]:
    """Return deduplicated /dev/ttyACM* and /dev/ttyUSB* device paths."""
    seen: set[str] = set()
    ports: list[str] = []
    for pat in ("/dev/ttyACM*", "/dev/ttyUSB*"):
        for p in sorted(glob.glob(pat)):
            rp = os.path.realpath(p)
            if rp not in seen:
                seen.add(rp)
                ports.append(p)
    return ports


def autodetect_port() -> str | None:
    """Find first likely USB MCU serial device (/dev/ttyACM* or /dev/ttyUSB*)."""
    for pat in ("/dev/serial/by-id/*", "/dev/ttyACM*", "/dev/ttyUSB*"):
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[0]
    return None


def handle_water_fault(node: NodeState, auto_fallback: bool) -> None:
    """Notify user and optionally switch jlpower to silent on water-pump stall."""
    if node.stall_notified:
        return
    node.stall_notified = True
    print(f"[cooler-bridge] ALERT: water pump stall detected on {node.name}!", file=sys.stderr)
    try:
        subprocess.Popen(
            ["notify-send", "-u", "critical", "jlpower 水冷告警", f"{node.name} 检测到水泵停转 (0 RPM)，请注意散热！"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass
    if auto_fallback:
        try:
            subprocess.run(["jlpower", "silent"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            pass


def _parse_udp_target(spec: str) -> tuple[str, int]:
    host, port_s = spec.rsplit(":", 1)
    return host, int(port_s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="jlpower -> MCU external PWM cooler bridge (blower + water)")
    ap.add_argument("-p", "--port", action="append", help="Serial device path (repeatable; auto-discovers if omitted)")
    ap.add_argument("--udp", action="append", default=[], help="UDP node HOST:PORT (repeatable)")
    ap.add_argument("-b", "--baud", type=int, default=115200, help="Serial baud rate (default 115200)")
    ap.add_argument("-v", "--verbose", action="store_true", help="Print live node telemetry and sent PWM targets")
    ap.add_argument("--protocol", choices=("binary", "ascii"), default="binary", help="MCU protocol (default binary)")
    ap.add_argument("--no-auto-fallback", action="store_true", help="Disable automatic 'jlpower silent' on pump stall")
    ap.add_argument("--interval", type=float, default=1.5, help="Control loop interval in seconds")
    ap.add_argument("--gpu-interval", type=float, default=10.0, help="Min seconds between nvidia-smi reads in D0")
    ap.add_argument("--dry-run", action="store_true", help="Print computed targets instead of opening devices")
    ap.add_argument("--once", action="store_true", help="Sample once and exit")
    args = ap.parse_args(argv)

    stop = False

    def _on_sig(_sig: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    cached_k10: Path | None = None
    last_gpu_poll = -args.gpu_interval
    gpu_temp: float | None = None
    nodes: dict[str, NodeState] = {}
    dry_blower_prev: int | None = None
    dry_pump_prev: int | None = None
    dry_rad_prev: int | None = None

    try:
        while not stop:
            now = time.monotonic()
            profile, cpu_rpm, gpu_rpm = read_hud_state()
            cpu_temp, cached_k10 = read_cpu_temp(cached_k10)

            if now - last_gpu_poll >= args.gpu_interval:
                last_gpu_poll = now
                gpu_temp = read_gpu_temp_safe(profile, gpu_rpm)

            if args.dry_run:
                b_pwm = compute_target_pwm(profile, cpu_temp, gpu_temp, cpu_rpm, gpu_rpm, dry_blower_prev)
                p_pwm, r_pwm = compute_water_targets(profile, cpu_temp, gpu_temp, None, dry_pump_prev, dry_rad_prev)
                dry_blower_prev, dry_pump_prev, dry_rad_prev = b_pwm, p_pwm, r_pwm
                print(
                    f"profile={profile} cpu={cpu_temp if cpu_temp is not None else '-'}C "
                    f"gpu={gpu_temp if gpu_temp is not None else '-'}C fans=({cpu_rpm}/{gpu_rpm}) "
                    f"-> blower={b_pwm}% water=(pump={p_pwm}%, rad={r_pwm}%)"
                )
            else:
                # Attach configured or auto-discovered serial & UDP nodes
                targets: list[tuple[str, RawSerialPort | UdpNodeTransport]] = []
                serial_devs = args.port if args.port else discover_serial_ports()
                for dev in serial_devs:
                    if dev not in nodes:
                        targets.append((dev, RawSerialPort(dev, args.baud)))
                for spec in args.udp:
                    key = f"udp://{spec}"
                    if key not in nodes:
                        host, uport = _parse_udp_target(spec)
                        targets.append((key, UdpNodeTransport(host, uport)))
                for key, tr in targets:
                    try:
                        tr.open()
                        nodes[key] = NodeState(name=key, transport=tr)
                        if args.protocol == "binary":
                            tr.send_bytes(encode_ping(nodes[key].next_seq()))
                        print(f"[cooler-bridge] connected {key}", file=sys.stderr)
                    except OSError as exc:
                        print(f"[cooler-bridge] waiting for {key}: {exc}", file=sys.stderr)

                # Poll telemetry from all connected nodes
                for key in list(nodes.keys()):
                    node = nodes[key]
                    try:
                        chunk = node.transport.read_available()
                    except OSError as exc:
                        print(f"[cooler-bridge] lost {key} ({exc})", file=sys.stderr)
                        node.transport.close()
                        del nodes[key]
                        continue
                    if args.protocol == "binary" and chunk:
                        for _seq, cmd, payload in node.parser.feed(chunk):
                            if cmd == RSP_TELEMETRY:
                                try:
                                    tel = decode_telemetry(payload)
                                    node.telemetry = tel
                                    node.dev_type = tel.dev_type
                                    if tel.dev_type == DEV_TYPE_WATER and (tel.fault_bits & FAULT_CH0_STALL):
                                        handle_water_fault(node, not args.no_auto_fallback)
                                    elif not (tel.fault_bits & FAULT_CH0_STALL):
                                        node.stall_notified = False
                                except ValueError:
                                    pass

                water_nodes = [n for n in nodes.values() if n.dev_type == DEV_TYPE_WATER]
                water_online = bool(water_nodes)
                water_temp_c = next((n.telemetry.water_temp_c for n in water_nodes if n.telemetry and n.telemetry.water_temp_c is not None), None)

                for key in list(nodes.keys()):
                    node = nodes[key]
                    if args.protocol == "ascii":
                        pwm = compute_target_pwm(profile, cpu_temp, gpu_temp, cpu_rpm, gpu_rpm, node.prev_duty[0] if node.last_sent_duty else None)
                        duty_pair = (pwm, pwm)
                        if duty_pair != node.last_sent_duty or now - node.last_sent_time >= 3.0:
                            try:
                                node.transport.send_line(f"PWM {pwm}")  # type: ignore[union-attr]
                                node.prev_duty = duty_pair
                                node.last_sent_duty = duty_pair
                                node.last_sent_time = now
                            except OSError as exc:
                                print(f"[cooler-bridge] lost {key} ({exc})", file=sys.stderr)
                                node.transport.close()
                                del nodes[key]
                        continue

                    if node.dev_type is None:
                        if now - node.last_sent_time >= 2.0:
                            try:
                                node.transport.send_bytes(encode_ping(node.next_seq()))
                                node.last_sent_time = now
                            except OSError:
                                node.transport.close()
                                del nodes[key]
                        continue

                    prev0 = node.prev_duty[0] if node.last_sent_duty else None
                    prev1 = node.prev_duty[1] if node.last_sent_duty else None
                    if node.dev_type == DEV_TYPE_WATER:
                        w_temp = node.telemetry.water_temp_c if node.telemetry else None
                        d0, d1 = compute_water_targets(profile, cpu_temp, gpu_temp, w_temp, prev0, prev1)
                    else:
                        if water_online:
                            b = compute_blower_coop_pwm(profile, cpu_temp, gpu_temp, cpu_rpm, gpu_rpm, water_temp_c, prev0)
                        else:
                            b = compute_target_pwm(profile, cpu_temp, gpu_temp, cpu_rpm, gpu_rpm, prev0)
                        d0, d1 = b, b

                    duty_pair = (d0, d1)
                    if duty_pair != node.last_sent_duty or now - node.last_sent_time >= 3.0:
                        try:
                            pkt = encode_set_output(node.next_seq(), (d0, d1, DUTY_KEEP, DUTY_KEEP))
                            node.transport.send_bytes(pkt)
                            node.prev_duty = duty_pair
                            node.last_sent_duty = duty_pair
                            node.last_sent_time = now
                            if args.verbose:
                                role = "WATER" if node.dev_type == DEV_TYPE_WATER else "BLOWER"
                                tel = node.telemetry
                                dev_id = tel.dev_id if tel else 0
                                tel_s = (
                                    f"st={tel.run_state} flt=0x{tel.fault_bits:02x} "
                                    f"cur={tel.duty[:2]} rpm={tel.rpm[:2]} wtemp={tel.water_temp_c}"
                                    if tel else "no-tel"
                                )
                                print(
                                    f"[cooler-bridge] {key} ({role} id=0x{dev_id:02x}) "
                                    f"profile={profile} -> tx={duty_pair} | {tel_s}"
                                )
                        except OSError as exc:
                            print(f"[cooler-bridge] lost {key} ({exc})", file=sys.stderr)
                            node.transport.close()
                            del nodes[key]

            if args.once:
                break
            time.sleep(args.interval)
    finally:
        for node in nodes.values():
            try:
                if args.protocol == "ascii":
                    node.transport.send_line("PWM 30")  # type: ignore[union-attr]
                elif node.dev_type == DEV_TYPE_WATER:
                    node.transport.send_bytes(encode_set_output(node.next_seq(), (70, 50, DUTY_KEEP, DUTY_KEEP), mode=MODE_LOCAL_FALLBACK))
                else:
                    node.transport.send_bytes(encode_set_output(node.next_seq(), (30, 30, DUTY_KEEP, DUTY_KEEP), mode=MODE_LOCAL_FALLBACK))
            except OSError:
                pass
            node.transport.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
