"""jlpower-gui 遥测离线单元测试（不触碰真实 EC / NVML / 显卡）。

重点覆盖：独显 D3cold / D3hot / power_state 读取失败时绝不加载或初始化 NVML；
混合模式空闲时立刻 nvmlShutdown 并退避 10 秒；zenergy 跳过 Esocket 且不截断 32 位。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(ROOT / "lib"))
if str(ROOT / "gui") not in sys.path:
    sys.path.insert(0, str(ROOT / "gui"))

from jlpower_gui import telemetry as telemetry_mod  # noqa: E402
from jlpower_gui.telemetry import (  # noqa: E402
    NvmlReader,
    TelemetryCollector,
    TelemetryPaths,
)


def _make_paths(tmp: Path, power_state: str | None = "D3cold") -> TelemetryPaths:
    root = tmp / "telemetry"
    hwmon = root / "hwmon"
    hwmon.mkdir(parents=True, exist_ok=True)
    paths = TelemetryPaths(
        rapl_package=root / "rapl_pkg",
        rapl_max_range=root / "rapl_max",
        rapl_core=root / "rapl_core",
        hwmon_root=hwmon,
        cpu_freq=root / "freq",
        hud_mode=root / "hud_mode",
        hud_fan=root / "hud_fan",
        power_state=root / "power_state",
        nvme_root=root / "nvme",
        battery_status=root / "bat_status",
        battery_current=root / "bat_current",
        battery_voltage=root / "bat_voltage",
        jlpower_toml=root / "jlpower.toml",
        drm_root=root / "drm",
    )
    if power_state is not None:
        paths.power_state.write_text(power_state + "\n", encoding="utf-8")
    return paths


class _FakeNvmlLib:
    """模拟 libnvidia-ml 的最小接口（仅测试 idle 退避与句柄生命周期）。"""

    def __init__(self) -> None:
        self.init_calls = 0
        self.shutdown_calls = 0
        self.query_calls = 0
        self.power_mw = 8000
        self.temp = 45
        self.util = 0
        self.enc = 0
        self.dec = 0
        self.clock = 2100
        self.mem = 14000

    def nvmlInit_v2(self) -> int:
        self.init_calls += 1
        return 0

    def nvmlShutdown(self) -> int:
        self.shutdown_calls += 1
        return 0

    def nvmlDeviceGetHandleByIndex_v2(self, index, out) -> int:  # noqa: ANN001
        out._obj.value = 0x1234
        return 0

    def nvmlDeviceGetPowerUsage(self, dev, out) -> int:  # noqa: ANN001
        self.query_calls += 1
        out._obj.value = self.power_mw
        return 0

    def nvmlDeviceGetTemperature(self, dev, sensor, out) -> int:  # noqa: ANN001
        out._obj.value = self.temp
        return 0

    def nvmlDeviceGetClockInfo(self, dev, which, out) -> int:  # noqa: ANN001
        out._obj.value = self.clock if which.value == 1 else self.mem
        return 0

    def nvmlDeviceGetUtilizationRates(self, dev, out) -> int:  # noqa: ANN001
        out._obj.gpu = self.util
        out._obj.memory = 0
        return 0

    def nvmlDeviceGetEncoderUtilization(self, dev, out_u, out_s) -> int:  # noqa: ANN001
        out_u._obj.value = self.enc
        out_s._obj.value = 0
        return 0

    def nvmlDeviceGetDecoderUtilization(self, dev, out_u, out_s) -> int:  # noqa: ANN001
        out_u._obj.value = self.dec
        out_s._obj.value = 0
        return 0


class TestNvmlD3coldProtection(unittest.TestCase):
    def test_d3cold_never_loads_or_initializes_nvml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")
            loaded = []

            def bomb_loader():
                loaded.append("nvml-lib")
                raise AssertionError("D3cold 状态下禁止加载 NVML")

            nvml = NvmlReader(lib_loader=bomb_loader)
            collector = TelemetryCollector(paths, nvml=nvml, mux="hybrid")
            snapshot = collector.collect(now_mono=10.0, now_wall=10.0)

            self.assertEqual(snapshot["dgpu"], {"state": "D3cold", "sleeping": True})
            self.assertEqual(loaded, [])
            self.assertFalse(nvml.initialized)
            # 所有缺失的其他传感器都必须返回 None，而不是抛异常
            self.assertIsNone(snapshot["cpu"]["pkg_w"])
            self.assertEqual(snapshot["temps"], {"tctl": None, "tccd1": None, "tccd2": None})
            collector.close()

    def test_d3cold_never_calls_ctypes_cdll(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")
            with patch.object(telemetry_mod.ctypes, "CDLL") as mock_cdll:
                collector = TelemetryCollector(paths, mux="hybrid")
                snapshot = collector.collect(now_mono=10.0, now_wall=10.0)
                mock_cdll.assert_not_called()
            self.assertTrue(snapshot["dgpu"]["sleeping"])
            self.assertEqual(snapshot["dgpu"]["state"], "D3cold")

    def test_d3hot_and_missing_power_state_also_skip_nvml(self) -> None:
        for state in ("D3hot", "D3cold"):
            with tempfile.TemporaryDirectory() as td:
                paths = _make_paths(Path(td), state)
                loaded = []
                nvml = NvmlReader(
                    lib_loader=lambda: loaded.append("nvml-lib")  # noqa: E731
                )
                collector = TelemetryCollector(paths, nvml=nvml, mux="hybrid")
                snapshot = collector.collect(now_mono=10.0, now_wall=10.0)
                self.assertEqual(snapshot["dgpu"]["state"], state)
                self.assertTrue(snapshot["dgpu"]["sleeping"])
                self.assertEqual(loaded, [])

        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), None)  # power_state 文件缺失
            with patch.object(telemetry_mod.ctypes, "CDLL") as mock_cdll:
                collector = TelemetryCollector(paths, mux="hybrid")
                snapshot = collector.collect(now_mono=10.0, now_wall=10.0)
                mock_cdll.assert_not_called()
            self.assertIsNone(snapshot["dgpu"]["state"])
            self.assertTrue(snapshot["dgpu"]["sleeping"])

    def test_d0_then_d3cold_shuts_down_handle(self) -> None:
        fake = _FakeNvmlLib()
        clock = {"t": 100.0}
        nvml = NvmlReader(lib_loader=lambda: fake, clock=lambda: clock["t"])
        first = nvml.read("D0", "direct")
        self.assertFalse(first["sleeping"])
        self.assertEqual(first["state"], "D0")
        self.assertTrue(nvml.initialized)
        self.assertEqual(fake.init_calls, 1)

        cold = nvml.read("D3cold", "direct")
        self.assertEqual(cold, {"state": "D3cold", "sleeping": True})
        self.assertFalse(nvml.initialized)
        self.assertEqual(fake.shutdown_calls, 1)
        # 休眠后继续采样不会再触碰 NVML
        clock["t"] += 1.0
        again = nvml.read("D3cold", "direct")
        self.assertTrue(again["sleeping"])
        self.assertEqual(fake.init_calls, 1)
        self.assertEqual(fake.shutdown_calls, 1)


class TestNvmlHybridIdle(unittest.TestCase):
    def test_hybrid_idle_shuts_down_immediately_and_cools_down_10s(self) -> None:
        fake = _FakeNvmlLib()  # 8 W + util/enc/dec=0 → 空闲
        clock = {"t": 100.0}
        nvml = NvmlReader(lib_loader=lambda: fake, clock=lambda: clock["t"])

        first = nvml.read("D0", "hybrid")
        self.assertEqual(first["power_w"], 8.0)
        self.assertFalse(first["sleeping"])
        self.assertEqual(fake.init_calls, 1)
        self.assertEqual(fake.shutdown_calls, 1)  # 立即 nvmlShutdown
        self.assertAlmostEqual(nvml.cooldown_until, 110.0, places=3)

        # 冷却期内完全不调用 NVML，只复用上次读数
        clock["t"] = 105.0
        cached = nvml.read("D0", "hybrid")
        self.assertTrue(cached.get("cooldown"))
        self.assertEqual(cached["power_w"], 8.0)
        self.assertEqual(fake.init_calls, 1)
        self.assertEqual(fake.query_calls, 1)

        # 10 秒退避结束后才允许重新初始化
        clock["t"] = 110.5
        nvml.read("D0", "hybrid")
        self.assertEqual(fake.init_calls, 2)
        self.assertEqual(fake.query_calls, 2)

    def test_hybrid_busy_keeps_handle(self) -> None:
        fake = _FakeNvmlLib()
        fake.util = 65
        fake.power_mw = 45000
        clock = {"t": 100.0}
        nvml = NvmlReader(lib_loader=lambda: fake, clock=lambda: clock["t"])

        nvml.read("D0", "hybrid")
        self.assertEqual(fake.shutdown_calls, 0)
        self.assertTrue(nvml.initialized)
        clock["t"] += 1.0
        nvml.read("D0", "hybrid")
        self.assertEqual(fake.init_calls, 1)  # 复用同一句柄
        self.assertEqual(fake.query_calls, 2)

    def test_direct_mode_does_not_trigger_idle_shutdown(self) -> None:
        fake = _FakeNvmlLib()
        clock = {"t": 100.0}
        nvml = NvmlReader(lib_loader=lambda: fake, clock=lambda: clock["t"])
        nvml.read("D0", "direct")
        clock["t"] += 1.0
        nvml.read("D0", "direct")
        self.assertEqual(fake.init_calls, 1)
        self.assertEqual(fake.query_calls, 2)
        self.assertEqual(fake.shutdown_calls, 0)


class TestSensors(unittest.TestCase):
    @staticmethod
    def _write_zenergy(hwmon_root: Path, ecore: list[int], esocket: int) -> None:
        hw = hwmon_root / "hwmon0"
        hw.mkdir(parents=True, exist_ok=True)
        (hw / "name").write_text("zenergy", encoding="utf-8")
        for index, value in enumerate(ecore, start=1):
            (hw / f"energy{index}_label").write_text(f"Ecore{index - 1:03d}", encoding="utf-8")
            (hw / f"energy{index}_input").write_text(str(value), encoding="utf-8")
        (hw / "energy99_label").write_text("Esocket0", encoding="utf-8")
        (hw / "energy99_input").write_text(str(esocket), encoding="utf-8")

    def test_zenergy_skips_esocket_and_uses_full_64bit_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")
            paths.rapl_max_range.write_text(str(65532610987), encoding="utf-8")
            base = 5_000_000_000  # > 2**32，验证不做 32 位截断
            self._write_zenergy(paths.hwmon_root, [base, base - 100], esocket=100_000_000_000)
            paths.rapl_package.write_text("1000000", encoding="utf-8")
            collector = TelemetryCollector(paths, mux="hybrid")

            first = collector.collect(now_mono=100.0, now_wall=100.0)
            self.assertIsNone(first["cpu"]["pkg_w"])
            self.assertIsNone(first["cpu"]["core_w"])
            self.assertIsNone(first["cpu"]["soc_w"])

            # 1s 后：封装 +2_000_000uJ → 2.0W；Ecore 合计 +1_000_000uJ → 1.0W；
            # Esocket 变化 50_000_000_000uJ 必须被忽略。
            self._write_zenergy(
                paths.hwmon_root,
                [base + 750_000, base - 100 + 250_000],
                esocket=150_000_000_000,
            )
            paths.rapl_package.write_text(str(1_000_000 + 2_000_000), encoding="utf-8")
            second = collector.collect(now_mono=101.0, now_wall=101.0)
            self.assertEqual(second["cpu"]["pkg_w"], 2.0)
            self.assertEqual(second["cpu"]["core_w"], 1.0)
            self.assertEqual(second["cpu"]["soc_w"], 1.0)

            # SoC 下限钳制为 0：核心功耗大于封装功耗
            self._write_zenergy(
                paths.hwmon_root,
                [base + 750_000 + 2_000_000, base - 100 + 250_000],
                esocket=150_000_000_000,
            )
            paths.rapl_package.write_text(str(1_000_000 + 2_000_000 + 500_000), encoding="utf-8")
            third = collector.collect(now_mono=102.0, now_wall=102.0)
            self.assertEqual(third["cpu"]["pkg_w"], 0.5)
            self.assertEqual(third["cpu"]["core_w"], 2.0)
            self.assertEqual(third["cpu"]["soc_w"], 0.0)

    def test_hud_preferred_and_uniwill_fan_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")
            now = 1_700_000_000.0
            paths.hud_mode.write_text("dorm [Beast] KSM:on\n", encoding="utf-8")
            paths.hud_fan.write_text("CPU 2414 / GPU 2449 RPM\n", encoding="utf-8")
            os.utime(paths.hud_mode, (now, now))
            os.utime(paths.hud_fan, (now, now))

            hw = paths.hwmon_root / "hwmon1"
            hw.mkdir(parents=True, exist_ok=True)
            (hw / "name").write_text("uniwill", encoding="utf-8")
            (hw / "fan1_input").write_text("1800", encoding="utf-8")
            (hw / "fan2_input").write_text("1900", encoding="utf-8")

            collector = TelemetryCollector(paths, mux="hybrid", hud_max_age=15.0)
            fresh = collector.collect(now_mono=10.0, now_wall=now)
            self.assertEqual(fresh["ec_mode"], "狂暴")
            self.assertEqual(fresh["fans"], {"cpu_rpm": 2414, "gpu_rpm": 2449})

            # hud_fan 过期 → 风扇回落 uniwill hwmon；hud_mode 仍新鲜 → 模式保留
            os.utime(paths.hud_fan, (now - 3600, now - 3600))
            fallback = collector.collect(now_mono=11.0, now_wall=now)
            self.assertEqual(fallback["ec_mode"], "狂暴")
            self.assertEqual(fallback["fans"], {"cpu_rpm": 1800, "gpu_rpm": 1900})

            # HUD 只给出一侧 RPM 时，仅缺失的一侧回落 hwmon
            paths.hud_fan.write_text("CPU 1000 / GPU - RPM\n", encoding="utf-8")
            os.utime(paths.hud_fan, (now, now))
            partial = collector.collect(now_mono=12.0, now_wall=now)
            self.assertEqual(partial["fans"], {"cpu_rpm": 1000, "gpu_rpm": 1900})

    def test_k10temp_igpu_nvme_tolerance_and_5s_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")

            kt = paths.hwmon_root / "hwmon2"
            kt.mkdir(parents=True, exist_ok=True)
            (kt / "name").write_text("k10temp", encoding="utf-8")
            (kt / "temp1_label").write_text("Tctl", encoding="utf-8")
            (kt / "temp1_input").write_text("57000", encoding="utf-8")
            (kt / "temp3_label").write_text("Tccd1", encoding="utf-8")
            (kt / "temp3_input").write_text("47600", encoding="utf-8")
            # 故意不提供 Tccd2

            amd = paths.hwmon_root / "hwmon3"
            amd.mkdir(parents=True, exist_ok=True)
            (amd / "name").write_text("amdgpu", encoding="utf-8")
            (amd / "power1_input").write_text("27000", encoding="utf-8")
            (amd / "temp1_input").write_text("56000", encoding="utf-8")

            nvme0 = paths.nvme_root / "nvme0"
            (nvme0 / "hwmon4").mkdir(parents=True)
            (nvme0 / "model").write_text("Disk A\n", encoding="utf-8")
            (nvme0 / "hwmon4" / "temp1_input").write_text("33800", encoding="utf-8")
            nvme1 = paths.nvme_root / "nvme1"
            (nvme1 / "hwmon5").mkdir(parents=True)
            (nvme1 / "model").write_text("Disk B\n", encoding="utf-8")
            (nvme1 / "hwmon5" / "temp1_input").write_text("40800", encoding="utf-8")

            paths.cpu_freq.write_text("3831126", encoding="utf-8")

            collector = TelemetryCollector(paths, mux="hybrid")
            first = collector.collect(now_mono=10.0, now_wall=10.0)
            self.assertEqual(first["temps"], {"tctl": 57.0, "tccd1": 47.6, "tccd2": None})
            self.assertEqual(first["igpu"], {"power_w": 0.027, "temp_c": 56.0})
            self.assertEqual(first["cpu"]["freq_mhz"], 3831.1)
            self.assertEqual([item["temp_c"] for item in first["nvme"]], [33.8, 40.8])
            self.assertEqual(first["nvme"][0]["name"], "Disk A")

            # 5 秒降频缓存：13s 内修改 NVMe 温度不立即生效
            (nvme0 / "hwmon4" / "temp1_input").write_text("45000", encoding="utf-8")
            second = collector.collect(now_mono=13.0, now_wall=13.0)
            self.assertEqual(second["nvme"][0]["temp_c"], 33.8)
            third = collector.collect(now_mono=15.5, now_wall=15.5)
            self.assertEqual(third["nvme"][0]["temp_c"], 45.0)

    def test_ryzen_pmtable_hwmon_and_syscheck(self) -> None:
        from jlpower_gui.syscheck import check_ryzen_pmtable

        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")
            hw = paths.hwmon_root / "hwmon8"
            hw.mkdir(parents=True, exist_ok=True)
            (hw / "name").write_text("ryzen_pmtable", encoding="utf-8")
            (hw / "power1_input").write_text("25400000", encoding="utf-8")
            (hw / "power2_input").write_text("11200000", encoding="utf-8")
            (hw / "power3_input").write_text("5300000", encoding="utf-8")
            (hw / "power4_input").write_text("6100000", encoding="utf-8")
            (hw / "power5_input").write_text("1800000", encoding="utf-8")
            (hw / "in0_input").write_text("1350", encoding="utf-8")
            (hw / "in1_input").write_text("980", encoding="utf-8")

            collector = TelemetryCollector(paths, mux="hybrid")
            snap = collector.collect(now_mono=10.0, now_wall=10.0)
            self.assertEqual(
                snap["pmtable"],
                {
                    "pkg_w": 25.4,
                    "vddcr_vdd_w": 11.2,
                    "vddcr_soc_w": 5.3,
                    "vdd_misc_w": 6.1,
                    "vddio_mem_w": 1.8,
                    "vcore_peak_v": 1.35,
                    "vcore_avg_v": 0.98,
                },
            )

            # syscheck 在 hwmon8 存在时应报告 hwmon8
            sysfs_dir = Path(td) / "ryzen_pmtable"
            self.assertEqual(check_ryzen_pmtable(sysfs_dir, paths.hwmon_root).status, "info")
            sysfs_dir.mkdir()
            (sysfs_dir / "pm_table_version").write_text("0x00621202\n", encoding="utf-8")
            (sysfs_dir / "pm_table_size").write_text("2452\n", encoding="utf-8")
            (sysfs_dir / "pm_table").write_bytes(b"\x00" * 16)
            ok_item = check_ryzen_pmtable(sysfs_dir, paths.hwmon_root)
            self.assertEqual(ok_item.status, "ok")
            self.assertIn("hwmon8", ok_item.detail)

            # inf 过滤 & 热卸载后缓存失效重扫校验
            (hw / "power3_input").write_text("inf", encoding="utf-8")
            snap_inf = collector.collect(now_mono=11.0, now_wall=11.0)
            self.assertNotIn("vddcr_soc_w", snap_inf["pmtable"])
            for item in hw.iterdir():
                item.unlink()
            hw.rmdir()
            snap_gone = collector.collect(now_mono=12.0, now_wall=12.0)
            self.assertEqual(snap_gone["pmtable"], {})

    def test_wall_w_accounts_for_efficiency_overhead_and_charging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            paths = _make_paths(Path(td), "D3cold")
            paths.battery_status.write_text("Full\n", encoding="utf-8")
            paths.battery_current.write_text("0\n", encoding="utf-8")
            paths.battery_voltage.write_text("16724000\n", encoding="utf-8")
            collector = TelemetryCollector(paths, mux="direct")

            # 默认标定参数 (28.0 W / 0.842)：90 W 芯片 -> ~140.1 W；250 W 芯片 -> ~330.2 W
            w_light = collector._compute_wall_w({"pkg_w": 45.0}, {"sleeping": False, "power_w": 45.0}, {"power_w": 0.0})
            self.assertAlmostEqual(w_light, 140.14, delta=0.5)
            w_heavy = collector._compute_wall_w({"pkg_w": 50.0}, {"sleeping": False, "power_w": 200.0}, {"power_w": 0.0})
            self.assertAlmostEqual(w_heavy, 330.17, delta=0.5)

            # 充电状态叠加电池充电功率 (2.0 A * 15.0 V = 30.0 W)
            paths.battery_status.write_text("Charging\n", encoding="utf-8")
            paths.battery_current.write_text("2000000\n", encoding="utf-8")
            paths.battery_voltage.write_text("15000000\n", encoding="utf-8")
            w_chg = collector._compute_wall_w({"pkg_w": 45.0}, {"sleeping": False, "power_w": 45.0}, {"power_w": 0.0})
            self.assertAlmostEqual(w_chg, 175.77, delta=0.5)

            # 放电状态直接采用电池实测直流功耗
            paths.battery_status.write_text("Discharging\n", encoding="utf-8")
            w_dis = collector._compute_wall_w({"pkg_w": 15.0}, {"sleeping": True}, {"power_w": 0.5})
            self.assertEqual(w_dis, 30.0)


class TestDashboardProfiles(unittest.TestCase):
    def test_repo_profiles_include_all_eight_and_tags(self) -> None:
        from jlpower_gui.pages.dashboard import (
            PROFILE_ORDER,
            load_profile_defs,
            profile_tags,
        )

        target = ROOT / "etc" / "profiles.toml"
        with patch.dict(os.environ, {"JLPOWER_PROFILES": str(target)}):
            profiles, source, error = load_profile_defs()
        names = [name for name, _ in profiles]
        self.assertIsNone(error)
        self.assertIsNotNone(source)
        self.assertEqual(len([n for n in names if n in PROFILE_ORDER]), 9)
        self.assertIn("dorm", names)
        self.assertIn("dorm_game", names)
        self.assertIn("unlimited", names)
        by_name = dict(profiles)
        game_tags = profile_tags(by_name["game"])
        self.assertIn("300Hz", game_tags)
        self.assertIn("CPU 52W", game_tags)
        self.assertIn("GPU 3200MHz", game_tags)
        self.assertIn("cTGP +60W", game_tags)
        dorm_tags = profile_tags(by_name["dorm"])
        self.assertIn("240Hz", dorm_tags)
        self.assertIn("CPU 25W", dorm_tags)

    def test_hud_power_reads_fresh_and_ignores_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hud_power.txt"
            paths = TelemetryPaths(
                rapl_package=Path(td) / "no_rapl",
                rapl_max_range=Path(td) / "no_max",
                rapl_core=Path(td) / "no_core",
                hwmon_root=Path(td) / "no_hwmon",
                cpu_freq=Path(td) / "no_freq",
                hud_mode=Path(td) / "no_mode",
                hud_fan=Path(td) / "no_fan",
                hud_power=hp,
                power_state=Path(td) / "no_ps",
                nvme_root=Path(td) / "no_nvme",
                battery_status=Path(td) / "no_bat",
                battery_current=Path(td) / "no_cur",
                battery_voltage=Path(td) / "no_v",
                jlpower_toml=Path(td) / "no_toml",
                drm_root=Path(td) / "no_drm",
            )
            col = TelemetryCollector(paths=paths)
            s_missing = col.collect()
            self.assertIsNone(s_missing["ec_power"])

            hp.write_text("DC_IN=104 SYS=93 V=20.0 A=5.2\n", encoding="utf-8")
            s_fresh = col.collect()
            self.assertEqual(
                s_fresh["ec_power"],
                {"dc_in_w": 104, "sys_w": 93, "adapter_v": 20.0, "adapter_a": 5.2},
            )


if __name__ == "__main__":
    unittest.main()
