"""Linux NVAPI 逐点 V/F 曲线后端（基于 libnvidia-api.so.1）。

参考 green-curve (MIT) 与 NVOC-AutoOptimizer 的接口分析实现：
1. 仅在 dGPU 处于 D0 活跃态时打开 libnvidia-api.so.1；绝不在常驻进程内持久持有关联句柄，
   提供子进程隔离调用入口以保证混合模式下不阻塞 RTD3 (D3cold) 休眠。
2. 对 Blackwell 等多时钟域拼接的状态表，按电压单调非减边界精确截断 Graphics 域，
   避免越界读取或写入尾部其它时钟域 / GDDR7 显存域点位。
3. 支持“低压 Max-Q 台阶保护 + 中段爬坡/甜点抬升 + 高压尾部拉平 (Flatten Tail)”
   曲线规划、写入前重置读取纯净基准、写后逐点回读校验与失败自动回滚。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import struct
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

from .core import clamp, read_text

PCI_POWER_STATE_PATH = "/sys/bus/pci/devices/0000:01:00.0/power_state"

# NVAPI QueryInterface IDs（Windows nvapi64.dll 与 Linux libnvidia-api.so.1 共用 ABI）
NVAPI_INIT_ID = 0x0150E828
NVAPI_ENUM_GPU_ID = 0xE5AC921F
NVAPI_GET_NAME_ID = 0xCEEE8E9F
NVAPI_GPU_GET_ARCH_INFO_ID = 0xD8265D24

NV_GPU_ARCHITECTURE_GP100 = 0x00000130

VF_NUM_POINTS = 128
VF_GET_INFO_ID = 0x507B4B59
VF_GET_STATUS_ID = 0x21537AD4
VF_GET_CONTROL_ID = 0x23F1B133
VF_SET_CONTROL_ID = 0x0733E009

INFO_SIZE = 0x182C
INFO_VER = 1
INFO_MASK_OFF = 0x04

STATUS_SIZE = 0x1C28
STATUS_VER = 1
STATUS_MASK_OFF = 0x04
STATUS_ENTRIES_OFF = 0x48
STATUS_STRIDE = 0x1C

CONTROL_SIZE = 0x2420
CONTROL_VER = 1
CONTROL_MASK_OFF = 0x04
CONTROL_ENTRIES_OFF = 0x44
CONTROL_STRIDE = 0x24
CONTROL_DELTA_OFF = 0x14

MASK_BYTES = 32
DEFAULT_STEP_KHZ = 7500
MAX_SAFE_DELTA_KHZ = 500000
MIN_SAFE_DELTA_KHZ = -1000000


@dataclass
class VfPoint:
    index: int
    freq_khz: int
    volt_uv: int
    delta_khz: int

    @property
    def volt_mv(self) -> float:
        return self.volt_uv / 1000.0

    @property
    def freq_mhz(self) -> float:
        return self.freq_khz / 1000.0

    @property
    def delta_mhz(self) -> float:
        return self.delta_khz / 1000.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "freq_khz": self.freq_khz,
            "volt_uv": self.volt_uv,
            "delta_khz": self.delta_khz,
        }


def dgpu_power_state(path: str = PCI_POWER_STATE_PATH) -> str:
    try:
        return read_text(path)
    except OSError:
        return "unknown"


def _snap_khz(value_khz: int, step_khz: int = DEFAULT_STEP_KHZ, mode: str = "nearest") -> int:
    if step_khz <= 1:
        return int(value_khz)
    if mode == "floor":
        return (int(value_khz) // step_khz) * step_khz
    return int(round(value_khz / step_khz)) * step_khz


def extract_graphics_domain(
    status_buf: bytes | bytearray,
    control_buf: bytes | bytearray,
    mask_bytes: bytes | bytearray,
    scale: int = 1,
) -> list[VfPoint]:
    """从 GetStatus + GetControl 缓冲区中解析核心 Graphics 域 V/F 点。

    Blackwell 状态表会把多个时钟域拼接在同一缓冲区中（如 0..126 为核心域，
    127 起跳回低电压进入其它域），因此遇到有效点电压回落时即刻截断。
    """
    scale = max(1, int(scale))
    points: list[VfPoint] = []
    prev_volt = 0
    for idx in range(VF_NUM_POINTS):
        if not (mask_bytes[idx // 8] & (1 << (idx % 8))):
            continue
        s_off = STATUS_ENTRIES_OFF + idx * STATUS_STRIDE
        c_off = CONTROL_ENTRIES_OFF + idx * CONTROL_STRIDE + CONTROL_DELTA_OFF
        if s_off + 8 > len(status_buf) or c_off + 4 > len(control_buf):
            break
        raw_freq, volt_uv = struct.unpack_from("<II", status_buf, s_off)
        raw_delta = struct.unpack_from("<i", control_buf, c_off)[0]
        if raw_freq == 0 or volt_uv == 0:
            continue
        if prev_volt and volt_uv < prev_volt:
            break
        prev_volt = volt_uv
        points.append(
            VfPoint(
                index=idx,
                freq_khz=int(raw_freq // scale),
                volt_uv=int(volt_uv),
                delta_khz=int(raw_delta // scale),
            )
        )
    return points


def _interp_knots_mhz(mv: float, knots: list[tuple[float, float]]) -> float:
    if mv <= knots[0][0]:
        return knots[0][1]
    if mv >= knots[-1][0]:
        return knots[-1][1]
    for (v0, o0), (v1, o1) in zip(knots, knots[1:]):
        if v0 <= mv <= v1:
            t = (mv - v0) / (v1 - v0) if v1 > v0 else 0.0
            return o0 + (o1 - o0) * t
    return knots[-1][1]


def plan_segmented_vf_offsets(
    stock_points: list[VfPoint],
    vf_cfg: dict[str, Any],
    fallback_cap_mhz: int | None = None,
) -> dict[int, int]:
    """根据纯净出厂曲线规划分段/逐点 V/F 偏移（kHz 映射 {index: target_delta_khz}）。

    配置字段：
      - protect_below_mv: 低于该电压的点保持 0 偏移（避开 Max-Q 低压跳变台阶，默认 650）
      - ramp_end_mv:      从 protect_below_mv 线性爬坡到满额偏移的结束电压（默认 750）
      - offset_mhz:       甜点区核心偏移（MHz，默认 0）
      - knots:            可选分段断点 [[volt_mv, offset_mhz], ...]，按电压线性插值
      - point_deltas:     可选逐点精调映射 {index: offset_mhz}，覆盖指定索引偏移
      - cap_mhz:          尾部拉平 (Flatten Tail) 封顶频率（MHz，缺省回退 dgpu_core_max）
      - step_khz:         硬件频率步进（默认 7500 kHz）
    """
    if not stock_points:
        return {}

    protect_below_mv = float(vf_cfg.get("protect_below_mv", 650))
    ramp_end_mv = float(vf_cfg.get("ramp_end_mv", 750))
    if ramp_end_mv < protect_below_mv:
        ramp_end_mv = protect_below_mv

    step_khz = max(1, int(vf_cfg.get("step_khz", DEFAULT_STEP_KHZ)))
    offset_mhz = float(vf_cfg.get("offset_mhz", 0))
    offset_khz = _snap_khz(int(round(offset_mhz * 1000)), step_khz)

    raw_knots = vf_cfg.get("knots")
    knots: list[tuple[float, float]] = []
    if isinstance(raw_knots, (list, tuple)):
        for item in raw_knots:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                knots.append((float(item[0]), float(item[1])))
        knots.sort(key=lambda x: x[0])

    raw_pdeltas = vf_cfg.get("point_deltas")
    point_deltas: dict[int, float] = {}
    if isinstance(raw_pdeltas, dict):
        for k, v in raw_pdeltas.items():
            point_deltas[int(k)] = float(v)

    cap_raw = vf_cfg.get("cap_mhz", fallback_cap_mhz)
    cap_khz = int(round(float(cap_raw) * 1000)) if cap_raw else 0

    targets: dict[int, int] = {}
    tail_started = False
    prev_target_freq = 0
    for pt in stock_points:
        mv = pt.volt_mv
        base = pt.freq_khz

        # 低压与 Max-Q 台阶保护区（包括 500MHz 以下占位点）：严禁抬升
        if mv < protect_below_mv or base <= 500000:
            targets[pt.index] = 0
            prev_target_freq = max(prev_target_freq, base)
            continue

        if pt.index in point_deltas:
            raw_delta = _snap_khz(int(round(point_deltas[pt.index] * 1000)), step_khz)
            raw_delta = clamp(raw_delta, MIN_SAFE_DELTA_KHZ, MAX_SAFE_DELTA_KHZ)
            if cap_khz > 0 and base + raw_delta >= cap_khz:
                raw_delta = clamp(_snap_khz(cap_khz - base, step_khz, mode="floor"),
                                  MIN_SAFE_DELTA_KHZ, MAX_SAFE_DELTA_KHZ)
            targets[pt.index] = raw_delta
            prev_target_freq = max(prev_target_freq, base + raw_delta)
            continue

        if tail_started and cap_khz > 0:
            desired_delta = _snap_khz(cap_khz - base, step_khz, mode="floor")
            targets[pt.index] = clamp(desired_delta, MIN_SAFE_DELTA_KHZ, MAX_SAFE_DELTA_KHZ)
            prev_target_freq = max(prev_target_freq, base + targets[pt.index])
            continue

        if knots:
            raw_delta = _snap_khz(int(round(_interp_knots_mhz(mv, knots) * 1000)), step_khz)
        elif ramp_end_mv > protect_below_mv and mv < ramp_end_mv:
            ratio = (mv - protect_below_mv) / (ramp_end_mv - protect_below_mv)
            raw_delta = _snap_khz(int(round(offset_khz * ratio)), step_khz)
        else:
            raw_delta = offset_khz

        raw_delta = clamp(raw_delta, MIN_SAFE_DELTA_KHZ, MAX_SAFE_DELTA_KHZ)
        if base + raw_delta < prev_target_freq:
            raw_delta = _snap_khz(prev_target_freq - base, step_khz, mode="nearest")
            if base + raw_delta < prev_target_freq:
                raw_delta += step_khz
            raw_delta = clamp(raw_delta, MIN_SAFE_DELTA_KHZ, MAX_SAFE_DELTA_KHZ)

        if cap_khz > 0 and base + raw_delta >= cap_khz:
            tail_started = True
            raw_delta = clamp(_snap_khz(cap_khz - base, step_khz, mode="floor"),
                              MIN_SAFE_DELTA_KHZ, MAX_SAFE_DELTA_KHZ)
        targets[pt.index] = raw_delta
        prev_target_freq = max(prev_target_freq, base + raw_delta)

    return targets


class NvApiSession:
    """短生命周期 libnvidia-api.so.1 会话。"""

    def __init__(self, lib_name: str = "libnvidia-api.so.1"):
        self.lib_name = lib_name
        self._lib: Any = None
        self._qi: Any = None
        self._gpu: ctypes.c_void_p | None = None
        self.scale: int = 1
        self.gpu_name: str = ""

    def __enter__(self) -> "NvApiSession":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _resolve(self, qid: int, argtypes: list[Any], restype: Any = ctypes.c_int32):
        ptr = self._qi(qid)
        if not ptr:
            raise RuntimeError(f"nvapi_QueryInterface(0x{qid:08X}) 不可用")
        return ctypes.CFUNCTYPE(restype, *argtypes)(ptr)

    def open(self) -> None:
        try:
            self._lib = ctypes.CDLL(self.lib_name)
        except OSError as exc:
            raise FileNotFoundError(f"无法加载 {self.lib_name}: {exc}") from exc

        self._qi = self._lib.nvapi_QueryInterface
        self._qi.argtypes = [ctypes.c_uint32]
        self._qi.restype = ctypes.c_void_p

        init_fn = self._resolve(NVAPI_INIT_ID, [])
        rc = init_fn()
        if rc != 0:
            raise RuntimeError(f"NvAPI_Initialize 返回 {rc}")

        enum_fn = self._resolve(
            NVAPI_ENUM_GPU_ID,
            [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int32)],
        )
        handles = (ctypes.c_void_p * 64)()
        cnt = ctypes.c_int32(0)
        rc = enum_fn(handles, ctypes.byref(cnt))
        if rc != 0 or cnt.value <= 0 or not handles[0]:
            raise RuntimeError(f"NvAPI_EnumPhysicalGPUs 失败 rc={rc} cnt={cnt.value}")
        self._gpu = ctypes.c_void_p(handles[0])

        try:
            name_fn = self._resolve(NVAPI_GET_NAME_ID, [ctypes.c_void_p, ctypes.c_char_p])
            nbuf = ctypes.create_string_buffer(64)
            if name_fn(self._gpu, nbuf) == 0:
                self.gpu_name = nbuf.value.decode("utf-8", errors="replace").strip()
        except Exception:
            pass

        self.scale = self._detect_scale()

    def _detect_scale(self) -> int:
        try:
            fn = self._resolve(NVAPI_GPU_GET_ARCH_INFO_ID, [ctypes.c_void_p, ctypes.c_void_p])
        except Exception:
            return 1
        # NV_GPU_ARCH_INFO_V2: version(4B), architecture(4B), implementation(4B), revision(4B)
        buf = (ctypes.c_uint8 * 16)()
        struct.pack_into("<I", buf, 0, (2 << 16) | 16)
        if fn(self._gpu, buf) == 0:
            arch = struct.unpack_from("<I", buf, 4)[0]
            if arch == NV_GPU_ARCHITECTURE_GP100:
                return 2
        return 1

    def close(self) -> None:
        lib = self._lib
        self._lib = None
        self._qi = None
        self._gpu = None
        if lib is not None:
            try:
                import _ctypes
                _ctypes.dlclose(lib._handle)
            except Exception:
                pass

    def _read_tables(self) -> tuple[bytes, bytes, bytes]:
        get_info = self._resolve(VF_GET_INFO_ID, [ctypes.c_void_p, ctypes.c_void_p])
        ibuf = (ctypes.c_uint8 * INFO_SIZE)()
        struct.pack_into("<I", ibuf, 0, (INFO_VER << 16) | INFO_SIZE)
        for i in range(MASK_BYTES):
            ibuf[INFO_MASK_OFF + i] = 0xFF
        rc = get_info(self._gpu, ibuf)
        if rc != 0:
            raise RuntimeError(f"VF GetInfo 失败 rc={rc}")
        mask = bytes(ibuf[INFO_MASK_OFF:INFO_MASK_OFF + MASK_BYTES])

        get_status = self._resolve(VF_GET_STATUS_ID, [ctypes.c_void_p, ctypes.c_void_p])
        sbuf = (ctypes.c_uint8 * STATUS_SIZE)()
        struct.pack_into("<I", sbuf, 0, (STATUS_VER << 16) | STATUS_SIZE)
        ctypes.memmove(ctypes.byref(sbuf, STATUS_MASK_OFF), mask, MASK_BYTES)
        rc = get_status(self._gpu, sbuf)
        if rc != 0:
            raise RuntimeError(f"VF GetStatus 失败 rc={rc}")

        get_ctrl = self._resolve(VF_GET_CONTROL_ID, [ctypes.c_void_p, ctypes.c_void_p])
        cbuf = (ctypes.c_uint8 * CONTROL_SIZE)()
        struct.pack_into("<I", cbuf, 0, (CONTROL_VER << 16) | CONTROL_SIZE)
        ctypes.memmove(ctypes.byref(cbuf, CONTROL_MASK_OFF), mask, MASK_BYTES)
        rc = get_ctrl(self._gpu, cbuf)
        if rc != 0:
            raise RuntimeError(f"VF GetControl 失败 rc={rc}")

        return mask, bytes(sbuf), bytes(cbuf)

    def read_points(self) -> list[VfPoint]:
        mask, sbuf, cbuf = self._read_tables()
        return extract_graphics_domain(sbuf, cbuf, mask, scale=self.scale)

    def write_offsets(self, targets: dict[int, int], max_passes: int = 8) -> tuple[bool, str]:
        """将 {point_index: delta_khz} 写入 GPU 并执行读回校验；失败则自动回滚。"""
        mask, sbuf, cbuf = self._read_tables()
        pts = extract_graphics_domain(sbuf, cbuf, mask, scale=self.scale)
        valid_indices = {p.index for p in pts}
        backup = {p.index: p.delta_khz for p in pts}

        desired = {idx: int(delta) for idx, delta in targets.items() if idx in valid_indices}
        if not desired:
            return True, "无可写入的目标点位"

        set_ctrl = self._resolve(VF_SET_CONTROL_ID, [ctypes.c_void_p, ctypes.c_void_p])

        def _apply_map(target_map: dict[int, int]) -> tuple[bool, int]:
            pending = set(target_map.keys())
            cur_cbuf = bytearray(cbuf)
            for _ in range(max_passes):
                # 刷新当前 CONTROL 表与差异列表
                _, _, latest_cbuf = self._read_tables()
                cur_cbuf = bytearray(latest_cbuf)
                write_mask = bytearray(MASK_BYTES)
                batch = bytearray(cur_cbuf)
                to_write: list[int] = []
                for idx in sorted(list(pending)):
                    c_off = CONTROL_ENTRIES_OFF + idx * CONTROL_STRIDE + CONTROL_DELTA_OFF
                    cur_raw = struct.unpack_from("<i", cur_cbuf, c_off)[0]
                    cur_khz = int(cur_raw // self.scale)
                    if cur_khz == target_map[idx]:
                        pending.discard(idx)
                        continue
                    raw_val = int(target_map[idx] * self.scale)
                    struct.pack_into("<i", batch, c_off, raw_val)
                    write_mask[idx // 8] |= 1 << (idx % 8)
                    to_write.append(idx)

                if not to_write:
                    return True, 0

                batch[CONTROL_MASK_OFF:CONTROL_MASK_OFF + MASK_BYTES] = write_mask
                wbuf = (ctypes.c_uint8 * CONTROL_SIZE).from_buffer_copy(batch)
                rc = set_ctrl(self._gpu, wbuf)
                if rc != 0:
                    # 某些驱动拒绝多 bit 掩码：退化为单点批次再试
                    if len(to_write) > 1:
                        single_ok = True
                        for idx in to_write:
                            s_batch = bytearray(cur_cbuf)
                            s_mask = bytearray(MASK_BYTES)
                            s_mask[idx // 8] |= 1 << (idx % 8)
                            c_off = CONTROL_ENTRIES_OFF + idx * CONTROL_STRIDE + CONTROL_DELTA_OFF
                            struct.pack_into("<i", s_batch, c_off, int(target_map[idx] * self.scale))
                            s_batch[CONTROL_MASK_OFF:CONTROL_MASK_OFF + MASK_BYTES] = s_mask
                            sw = (ctypes.c_uint8 * CONTROL_SIZE).from_buffer_copy(s_batch)
                            src = set_ctrl(self._gpu, sw)
                            if src != 0:
                                single_ok = False
                                rc = src
                                break
                        if not single_ok:
                            return False, rc
                    else:
                        return False, rc

                # 读回校验
                _, _, verify_cbuf = self._read_tables()
                still_pending = set()
                for idx in list(pending):
                    c_off = CONTROL_ENTRIES_OFF + idx * CONTROL_STRIDE + CONTROL_DELTA_OFF
                    actual_khz = int(struct.unpack_from("<i", verify_cbuf, c_off)[0] // self.scale)
                    if actual_khz != target_map[idx]:
                        still_pending.add(idx)
                pending = still_pending
                if not pending:
                    return True, 0
            return False, -1

        ok, err_rc = _apply_map(desired)
        if not ok:
            # 回滚至操作前备份（若全部是0则归零）
            _apply_map(backup)
            return False, f"NVAPI V/F 写入校验失败 rc={err_rc}，已触发自动回滚"

        non_zero = [v for v in desired.values() if v != 0]
        if not non_zero:
            return True, f"已清零 {len(desired)} 个核心点位"
        return True, (f"已写入 {len(desired)} 个核心点位 "
                      f"(delta {min(non_zero)//1000:+d}..{max(non_zero)//1000:+d} MHz)")


def apply_vf_profile_in_process(
    vf_cfg: dict[str, Any] | None,
    cap_mhz: int | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """在当前进程打开短生命周期 NVAPI 会话，执行 V/F 曲线应用或重置。"""
    ps = dgpu_power_state()
    if ps in ("D3hot", "D3cold"):
        return {"ok": True, "skipped": True, "detail": f"独显 {ps}，跳过 NVAPI V/F"}

    try:
        with NvApiSession() as sess:
            pts = sess.read_points()
            if not pts:
                return {"ok": False, "skipped": False, "detail": "未读取到有效 Graphics V/F 点位"}

            if reset or not vf_cfg:
                zeros = {p.index: 0 for p in pts}
                ok, msg = sess.write_offsets(zeros)
                return {"ok": ok, "skipped": False, "detail": msg, "points": len(pts)}

            # 若已有非零塑形偏移，先归零并读出未受neighbor crosstalk扭曲的纯净出厂曲线
            if any(p.delta_khz != 0 for p in pts):
                ok_z, msg_z = sess.write_offsets({p.index: 0 for p in pts})
                if not ok_z:
                    return {"ok": False, "skipped": False, "detail": f"预归零失败: {msg_z}"}
                pts = sess.read_points()

            targets = plan_segmented_vf_offsets(pts, vf_cfg, fallback_cap_mhz=cap_mhz)
            ok, msg = sess.write_offsets(targets)
            return {"ok": ok, "skipped": False, "detail": msg, "points": len(pts)}
    except FileNotFoundError as exc:
        return {"ok": True, "skipped": True, "detail": f"未找到 libnvidia-api.so.1，跳过 ({exc})"}
    except Exception as exc:
        return {"ok": False, "skipped": False, "detail": f"NVAPI V/F 异常: {exc}"}


def dump_vf_in_process() -> dict[str, Any]:
    """只读读取当前 V/F 曲线点位。"""
    ps = dgpu_power_state()
    if ps in ("D3hot", "D3cold"):
        return {"ok": True, "skipped": True, "power_state": ps, "points": []}
    try:
        with NvApiSession() as sess:
            pts = sess.read_points()
            return {
                "ok": True,
                "skipped": False,
                "power_state": ps,
                "gpu_name": sess.gpu_name,
                "scale": sess.scale,
                "points": [p.as_dict() for p in pts],
            }
    except FileNotFoundError as exc:
        return {"ok": False, "skipped": True, "power_state": ps, "detail": str(exc), "points": []}
    except Exception as exc:
        return {"ok": False, "skipped": False, "power_state": ps, "detail": str(exc), "points": []}


def run_isolated(action: str, payload: dict[str, Any] | None = None, timeout: int = 15) -> dict[str, Any]:
    """通过短生命周期子进程执行 NVAPI 调用，避免常驻进程保留 libnvidia-api 映射。"""
    ps = dgpu_power_state()
    if ps in ("D3hot", "D3cold"):
        return {"ok": True, "skipped": True, "power_state": ps, "detail": f"独显 {ps}，跳过 NVAPI V/F"}

    cmd = [sys.executable, "-m", "jlpower.nvapi_vf", action]
    if payload is not None:
        cmd.extend(["--payload", json.dumps(payload, ensure_ascii=False)])

    env = os.environ.copy()
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pkg_root}:{prev_pp}" if prev_pp else pkg_root

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "skipped": False, "detail": f"NVAPI 子进程失败: {exc}"}

    out = (proc.stdout or "").strip()
    if not out:
        err = (proc.stderr or "").strip()
        return {"ok": False, "skipped": False, "detail": err or f"NVAPI 子进程无输出 (rc={proc.returncode})"}
    try:
        return json.loads(out.splitlines()[-1])
    except json.JSONDecodeError:
        return {"ok": False, "skipped": False, "detail": out[:200]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="jlpower NVAPI V/F 隔离执行入口")
    ap.add_argument("action", choices=("dump", "apply", "reset"))
    ap.add_argument("--payload", default="{}")
    args = ap.parse_args(argv)

    if args.action == "dump":
        res = dump_vf_in_process()
    elif args.action == "reset":
        res = apply_vf_profile_in_process(None, reset=True)
    else:
        data = json.loads(args.payload or "{}")
        res = apply_vf_profile_in_process(data.get("vf_cfg"), cap_mhz=data.get("cap_mhz"))

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
