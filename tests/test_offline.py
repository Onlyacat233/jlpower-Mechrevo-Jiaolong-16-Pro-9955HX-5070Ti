"""离线单元测试：不触碰真实 EC / EFI / sysfs。"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("JLPOWER_ETC", str(ROOT / "etc"))

from jlpower.backends import ECBackend, MuxBackend  # noqa: E402
from jlpower.core import Config, Step, load_config, parse_hex_response  # noqa: E402
from jlpower.daemon import Daemon  # noqa: E402
from jlpower.engine import Engine  # noqa: E402


class TestCore(unittest.TestCase):
    def test_parse_hex_response(self) -> None:
        self.assertEqual(parse_hex_response("0xa0\x00"), 0xA0)
        self.assertEqual(parse_hex_response("0x0\x00"), 0)
        self.assertEqual(parse_hex_response("42"), 42)
        self.assertIsNone(parse_hex_response("  \x00 "))
        with self.assertRaises(RuntimeError):
            parse_hex_response("Error: AE_NOT_FOUND\x00")

    def test_load_config_and_profiles(self) -> None:
        cfg = load_config(ROOT / "etc")
        for name in ("game", "ai", "office", "battery", "silent", "present"):
            prof = cfg.profile(name)
            self.assertEqual(prof["name"], name)
        with self.assertRaises(KeyError):
            cfg.profile("nonexistent")


class TestBackends(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {
            "JLPOWER_RUN": str(Path(self._tmp.name) / "run"),
            "JLPOWER_STATE": str(Path(self._tmp.name) / "state"),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)
        self.cfg = load_config(ROOT / "etc")

    def test_ec_set_perf_mode_none_value(self) -> None:
        ec = ECBackend(self.cfg)
        with patch.object(ec, "current_mode", return_value={"value": None, "label": "读失败"}):
            st = ec.set_perf_mode("office")
        self.assertTrue(st.ok)
        self.assertTrue(st.skipped)
        self.assertIn("N/A", st.detail)

    def test_mux_unverified_returns_unknown(self) -> None:
        mux = MuxBackend(self.cfg)
        mux.verified = False
        with patch.object(mux, "snapshots", return_value={}), \
             patch.object(mux, "read_raw", return_value=b"\x00" * 184):
            self.assertEqual(mux.current(), "unknown")

    def test_mux_restore_length_mismatch(self) -> None:
        bdir = Path(os.environ["JLPOWER_STATE"]) / "mux-backups"
        bdir.mkdir(parents=True)
        (bdir / "latest.bin").write_bytes(b"\x01" * 10)
        mux = MuxBackend(self.cfg)
        mux.path = "/dev/null"
        with patch.object(MuxBackend, "available", new=True), \
             patch.object(mux, "read_raw", return_value=b"\x00" * 184):
            st = mux.restore_latest()
        self.assertFalse(st.ok)
        self.assertIn("不符", st.detail)


class TestEngineAndDaemon(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {
            "JLPOWER_RUN": str(Path(self._tmp.name) / "run"),
            "JLPOWER_STATE": str(Path(self._tmp.name) / "state"),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)
        self.cfg = load_config(ROOT / "etc")

    def test_dry_run_all_profiles(self) -> None:
        eng = Engine(self.cfg)
        for name in self.cfg.profile_names:
            res = eng.apply(name, dry_run=True)
            self.assertTrue(res["ok"], f"{name} dry-run failed")
            self.assertTrue(res["dry_run"])

    def test_mux_consistent_no_attribute_error(self) -> None:
        eng = Engine(self.cfg)
        self.assertIsInstance(eng._mux_consistent(), bool)

    def test_ppt_reset_note_when_no_default(self) -> None:
        eng = Engine(self.cfg)
        with patch.object(eng.cpu, "apply_ppt", return_value=Step("CPU.ppt", True, "ok")), \
             patch.object(eng.ec, "set_quiet_boost", return_value=Step("EC.quiet", True, "ok")), \
             patch.object(eng.cpu, "set_epp", return_value=Step("CPU.epp", True, "ok")), \
             patch.object(eng.cpu, "set_boost", return_value=Step("CPU.boost", True, "ok")), \
             patch.object(eng.cpu, "set_max_mhz", return_value=Step("CPU.max", True, "ok")), \
             patch.object(eng.cpu, "apply_co", return_value=Step("CPU.co", True, "ok")), \
             patch.object(eng.gpu, "set_powerd", return_value=Step("GPU.powerd", True, "ok")), \
             patch.object(eng.gpu, "set_ctgp", return_value=Step("GPU.ctgp", True, "ok")), \
             patch.object(eng.gpu, "set_clock_offsets", return_value=Step("GPU.偏移", True, "ok")), \
             patch.object(eng, "_set_igpu_dpm", return_value=Step("iGPU.dpm", True, "ok")), \
             patch.object(eng, "_set_pcie_aspm", return_value=Step("PCIe.aspm", True, "ok")), \
             patch.object(eng, "_set_vm_tuning", return_value=Step("VM.回写策略", True, "ok")), \
             patch.object(eng, "_unlock_gpu", return_value=Step("GPU.unlock", True, "ok")):
            eng.apply("ai")
            self.assertTrue(eng.state.ppt_modified)
            res = eng.apply("office")
        ppt_steps = [s for s in res["steps"] if s["name"] == "CPU.ppt"]
        self.assertEqual(len(ppt_steps), 1)
        self.assertIn("重启恢复", ppt_steps[0]["detail"])

    def test_mux_snapshot_rejects_unknown(self) -> None:
        mux = MuxBackend(self.cfg)
        with patch.object(MuxBackend, "available", new=True):
            st = mux.snapshot("unknown")
        self.assertFalse(st.ok)

    def test_gpu_nvidia_smi_skips_d3hot(self) -> None:
        from jlpower.backends import GpuBackend
        with patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch.object(GpuBackend, "power_state", return_value="D3hot"), \
             patch("subprocess.run") as mock_run:
            res = GpuBackend.nvidia_smi()
        mock_run.assert_not_called()
        self.assertTrue(res.get("suspended"))

    def test_lock_gpu_checks_returncode(self) -> None:
        eng = Engine(self.cfg)
        bad_proc = subprocess.CompletedProcess(["nvidia-smi"], 1, "", "Insufficient Permissions")
        with patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch.object(Engine, "_nvsmi", return_value=bad_proc):
            st = eng._lock_gpu(1200, 810)
        self.assertFalse(st.ok)
        self.assertIn("Insufficient Permissions", st.detail)

    def test_daemon_ac_debounce_resets_on_stable(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        d._last_ac = True
        with patch.object(d.engine.detect, "ac_online", return_value=False):
            d._poll_ac()
        self.assertEqual(d._ac_streak, 1)
        with patch.object(d.engine.detect, "ac_online", return_value=True):
            d._poll_ac()
        self.assertEqual(d._ac_streak, 0)
        self.assertIsNone(d._ac_candidate)

    def test_daemon_thermal_clears_prev_on_manual_switch(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        d._thermal_prev_profile = "game"
        d.engine.state.profile = "office"
        with patch.object(d.engine.detect, "thermals", return_value={"cpu_Tctl": 50.0}):
            d._poll_thermal()
        self.assertIsNone(d._thermal_prev_profile)

    def test_daemon_set_fan_no_profile_changed_signal(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        emitted = []
        d.conn = type("C", (), {"emit_signal": lambda _self, *a: emitted.append(a)})()
        with patch.object(d.engine.ec, "write_reg", return_value=Step("EC", True, "ok")), \
             patch.object(d.engine.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")):
            d.SetFan("quiet")
        self.assertEqual(emitted, [])

    def test_engine_restore_includes_refresh_hz(self) -> None:
        eng = Engine(self.cfg)
        with patch.object(eng.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")), \
             patch.object(eng.ec, "set_perf_mode", return_value=Step("P", True, "ok")), \
             patch.object(eng.cpu, "set_epp", return_value=Step("E", True, "ok")), \
             patch.object(eng.cpu, "set_boost", return_value=Step("B", True, "ok")), \
             patch.object(eng.cpu, "set_max_mhz", return_value=Step("M", True, "ok")), \
             patch.object(eng.cpu, "apply_ppt", return_value=Step("T", True, "ok")), \
             patch.object(eng.cpu, "apply_co", return_value=Step("C", True, "ok")), \
             patch.object(eng.gpu, "set_powerd", return_value=Step("G", True, "ok")), \
             patch.object(eng.gpu, "set_ctgp", return_value=Step("X", True, "ok")), \
             patch.object(eng.gpu, "set_clock_offsets", return_value=Step("O", True, "ok")), \
             patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")), \
             patch.object(eng, "_set_pcie_aspm", return_value=Step("A", True, "ok")), \
             patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")), \
             patch.object(eng, "_unlock_gpu", return_value=Step("U", True, "ok")):
            res = eng.restore()
        self.assertEqual(res.get("refresh_hz"), 240)
        self.assertFalse(eng.state.auto)

    def test_daemon_get_fan_uses_ec_fan_level(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        with patch.object(type(d.engine.ec), "available", new=True), \
             patch.object(d.engine.ec, "fan_level", return_value={"cpu": 3100, "gpu": 3200}):
            out = json.loads(d.GetFan())
        self.assertEqual(out, {"cpu_rpm": 3100, "gpu_rpm": 3200})

    def test_daemon_set_fan_checks_steps(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        with patch.object(d.engine.ec, "write_reg", return_value=Step("EC", False, "fail")), \
             patch.object(d.engine.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")):
            out = json.loads(d.SetFan("max"))
        self.assertFalse(out["ok"])

    def test_daemon_reapply_restore_and_auto(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        d.engine.state.auto = False
        d.engine.state.profile = "restore"
        with patch.object(d.engine, "restore", return_value={"profile": "restore", "ok": True}) as m_rest:
            res = json.loads(d._dispatch("Reapply", ()))
        m_rest.assert_called_once()
        self.assertEqual(res["profile"], "restore")

        d.engine.state.auto = True
        with patch.object(d.engine, "apply_auto", return_value={"profile": "office", "ok": True}) as m_auto:
            res2 = json.loads(d._dispatch("Reapply", ()))
        m_auto.assert_called_once()
        self.assertEqual(res2["profile"], "office")

    def test_daemon_thermal_restore_and_exception_safety(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        d._thermal_prev_profile = "restore"
        d._thermal_prev_auto = False
        d._cool_streak = 30
        d.engine.state.profile = "silent"
        with patch.object(d.engine.detect, "thermals", return_value={"cpu_Tctl": 50.0}), \
             patch.object(d.engine, "restore", return_value={"profile": "restore", "ok": True}) as m_rest:
            ok = d._poll_thermal()
        self.assertTrue(ok)
        m_rest.assert_called_once()

        with patch.object(d.engine.detect, "thermals", side_effect=RuntimeError("sensor gone")):
            self.assertTrue(d._poll_thermal())

    def test_engine_runtime_charging_and_status_flip(self) -> None:
        eng = Engine(self.cfg)
        with patch("time.time", return_value=1000.0):
            eng._runtime({"energy_now_wh": 40.0, "energy_full_wh": 80.0, "power_w": 10.0, "status": "Discharging"})
        with patch("time.time", return_value=1200.0):
            rt_ch = eng._runtime({"energy_now_wh": 40.0, "energy_full_wh": 80.0, "power_w": 20.0, "status": "Charging"})
        self.assertEqual(len(eng._bat_hist), 1)
        self.assertEqual(rt_ch["mode"], "charge")
        with patch("time.time", return_value=1400.0):
            rt_ch2 = eng._runtime({"energy_now_wh": 42.0, "energy_full_wh": 80.0, "power_w": 5.0, "status": "Charging"})
        self.assertEqual(rt_ch2["power_source"], "energy-delta")
        self.assertEqual(rt_ch2["power_w"], 36.0)
        self.assertGreater(rt_ch2["hours"], 0)

    def test_gpu_ctgp_path_tuple_not_chars(self) -> None:
        from jlpower.backends import GpuBackend
        gpu = GpuBackend(self.cfg, ECBackend(self.cfg))
        seen = []

        def fake_glob(pat):
            seen.append(pat)
            return []

        with patch("glob.glob", side_effect=fake_glob):
            gpu.ctgp_path()
        self.assertIn("/sys/bus/acpi/devices/UNIW0001:00/ctgp_offset", seen)


class TestCLIScripts(unittest.TestCase):
    @staticmethod
    def _load_jlpower():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("jlpower_cli", str(ROOT / "bin/jlpower"))
        spec = importlib.util.spec_from_loader("jlpower_cli", loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_kwin_reset_rejects_unknown_arg(self) -> None:
        r = subprocess.run(["bash", str(ROOT / "bin/jlpower-kwin-reset"), "--unknown"],
                           capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 2)

    def test_jlpower_fmt_ec_mode(self) -> None:
        mod = self._load_jlpower()
        self.assertEqual(mod._fmt_ec_mode({"value": None, "label": "读失败"}), "读失败 (N/A)")
        self.assertEqual(mod._fmt_ec_mode({"value": 0xA0, "label": "办公"}), "办公 (0xA0)")

    def test_jlpower_ask_yes_no_eof(self) -> None:
        mod = self._load_jlpower()
        with patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}), \
             patch("builtins.input", side_effect=EOFError):
            self.assertFalse(mod.ask_yes_no("t", "q"))

    def test_jlpower_selftest_mux_snapshots(self) -> None:
        mod = self._load_jlpower()
        base_st = {
            "profile": "office",
            "ec": {"available": True, "mode": {"value": 0xA0, "label": "办公"}, "perf_owner": "key"},
            "mux": "direct",
            "mux_verified": False,
            "ryzenadj": {"installed": True},
        }
        cli = type("Cli", (), {})()
        with patch("os.path.exists", return_value=True), patch("os.path.isdir", return_value=True):
            cli.status = lambda: {**base_st, "mux_snapshots": ["direct"], "mux_diff_positions": []}
            self.assertEqual(mod.cmd_selftest(cli), 1)
            cli.status = lambda: {**base_st, "mux_snapshots": ["direct", "hybrid"], "mux_diff_positions": ["0x33", "0x66"]}
            self.assertEqual(mod.cmd_selftest(cli), 0)


class TestPlasmaEnvScripts(unittest.TestCase):
    @staticmethod
    def _make_fake_drm(base: Path, pci_id: str) -> Path:
        sysfs = base / "drm"
        conn = sysfs / "card1-eDP-1"
        conn.mkdir(parents=True)
        (conn / "status").write_text("connected\n", encoding="utf-8")
        dev_target = base / "pci" / pci_id / "drm" / "card1"
        dev_target.mkdir(parents=True)
        (conn / "device").symlink_to(dev_target)
        return sysfs

    def test_safe_mode_sanitizes_igpu_and_skips_nvidia(self) -> None:
        script = ROOT / "etc/plasma-env/00-jlpower-safe-mode.sh"
        sample_cfg = [
            {
                "name": "outputs",
                "data": [
                    {
                        "connectorName": "eDP-2",
                        "abmLevel": 4,
                        "highDynamicRange": True,
                        "wideColorGamut": True,
                        "vrrPolicy": "Always",
                        "mode": {"cvt": {"clock": 1109760}},
                        "scale": 1.75,
                        "transform": "Rotated270",
                    },
                    {
                        "connectorName": "DP-3",
                        "highDynamicRange": True,
                        "wideColorGamut": True,
                        "mode": {"cvt": {"clock": 810560}},
                    },
                ],
            }
        ]

        # 1. iGPU (hybrid mode): sanitizes eDP-2, preserves scale/transform & DP-3, writes .bak
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sysfs = self._make_fake_drm(tmp_path, "0000:06:00.0")
            home = tmp_path / "home"
            cfg_dir = home / ".config"
            cfg_dir.mkdir(parents=True)
            cfg_file = cfg_dir / "kwinoutputconfig.json"
            raw_text = json.dumps(sample_cfg, ensure_ascii=False, indent=4)
            cfg_file.write_text(raw_text, encoding="utf-8")

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["JLPOWER_DRM_SYSFS"] = str(sysfs)
            r = subprocess.run(["sh", "-c", f'. "{script}"'], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)

            updated = json.loads(cfg_file.read_text(encoding="utf-8"))
            edp, dp = updated[0]["data"]
            self.assertNotIn("mode", edp)
            self.assertEqual(edp["abmLevel"], 0)
            self.assertIs(edp["highDynamicRange"], False)
            self.assertIs(edp["wideColorGamut"], False)
            self.assertEqual(edp["vrrPolicy"], "Never")
            self.assertEqual(edp["scale"], 1.75)
            self.assertEqual(edp["transform"], "Rotated270")
            self.assertEqual(dp, sample_cfg[0]["data"][1])

            bak = cfg_dir / "kwinoutputconfig.json.bak"
            self.assertTrue(bak.exists())
            self.assertEqual(bak.read_text(encoding="utf-8"), raw_text)

        # 2. NVIDIA (direct mode): untouched, no .bak created
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sysfs = self._make_fake_drm(tmp_path, "0000:01:00.0")
            home = tmp_path / "home"
            cfg_dir = home / ".config"
            cfg_dir.mkdir(parents=True)
            cfg_file = cfg_dir / "kwinoutputconfig.json"
            raw_text = json.dumps(sample_cfg, ensure_ascii=False, indent=4)
            cfg_file.write_text(raw_text, encoding="utf-8")

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["JLPOWER_DRM_SYSFS"] = str(sysfs)
            r = subprocess.run(["sh", "-c", f'. "{script}"'], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), raw_text)
            self.assertFalse((cfg_dir / "kwinoutputconfig.json.bak").exists())

    def test_kwin_drm_exports_only_on_igpu(self) -> None:
        script = ROOT / "etc/plasma-env/kwin-drm.sh"
        cmd = f'. "{script}"; printf "%s|%s" "${{KWIN_DRM_DEVICES:-}}" "${{KWIN_USE_OVERLAYS:-}}"'

        with tempfile.TemporaryDirectory() as tmp:
            sysfs = self._make_fake_drm(Path(tmp), "0000:06:00.0")
            env = os.environ.copy()
            env.pop("KWIN_DRM_DEVICES", None)
            env.pop("KWIN_USE_OVERLAYS", None)
            env["JLPOWER_DRM_SYSFS"] = str(sysfs)
            env["JLPOWER_DRI_BY_PATH"] = str(Path(tmp) / "no-by-path")
            r = subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "/dev/dri/card1|0")
            self.assertNotIn(":", r.stdout.split("|", 1)[0])

        with tempfile.TemporaryDirectory() as tmp:
            sysfs = self._make_fake_drm(Path(tmp), "0000:01:00.0")
            env = os.environ.copy()
            env.pop("KWIN_DRM_DEVICES", None)
            env.pop("KWIN_USE_OVERLAYS", None)
            env["JLPOWER_DRM_SYSFS"] = str(sysfs)
            env["JLPOWER_DRI_BY_PATH"] = str(Path(tmp) / "no-by-path")
            r = subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout, "|")


class TestTrayAndService(unittest.TestCase):
    @staticmethod
    def _load_tray_module():
        from importlib.machinery import SourceFileLoader
        gi_mod = types.ModuleType("gi")
        gi_mod.require_version = lambda *_a, **_kw: None
        gi_repo = types.ModuleType("gi.repository")
        gi_repo.AyatanaAppIndicator3 = MagicMock()
        gi_repo.Gtk = MagicMock()
        gi_repo.GLib = MagicMock()
        gi_mod.repository = gi_repo

        with patch.dict(sys.modules, {"gi": gi_mod, "gi.repository": gi_repo}):
            loader = SourceFileLoader("jlpower_tray_test", str(ROOT / "tray/jlpower-tray"))
            spec = importlib.util.spec_from_loader("jlpower_tray_test", loader)
            assert spec is not None
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            return mod

    def test_jlpowerd_service_does_not_wait_for_multi_user(self) -> None:
        unit_text = (ROOT / "systemd/jlpowerd.service").read_text(encoding="utf-8")
        self.assertNotIn("After=multi-user.target", unit_text)
        self.assertIn("After=dbus.socket systemd-modules-load.service local-fs.target", unit_text)
        self.assertIn("WantedBy=multi-user.target", unit_text)
        self.assertIn("/proc/sys/vm", unit_text)

    def test_sleep_safe_configs_keep_aspm_and_nic_untouched(self) -> None:
        udev_text = (ROOT / "etc/udev/61-jlpower-autosuspend.rules").read_text(encoding="utf-8")
        hook_text = (ROOT / "systemd/50-jlpower-resume.sh").read_text(encoding="utf-8")
        self.assertNotIn("0000:05:00.0", udev_text)
        self.assertNotIn("0000:06:00.0", udev_text)
        self.assertIn("pre)", hook_text)
        self.assertIn("performance", hook_text)
        self.assertIn("/sys/module/pcie_aspm/parameters/policy", hook_text)

    def test_battery_optimizations_lock_gpu_effective_epp_aspm_vm(self) -> None:
        import jlpower.engine as eng_mod

        eng = Engine(self.cfg) if hasattr(self, "cfg") else Engine(load_config(ROOT / "etc"))
        # 1. _lock_gpu uses 180,1200 and 405,810 ranges
        calls = []
        ok_proc = subprocess.CompletedProcess(["nvidia-smi"], 0, "180, 405, 10.0\n", "")

        def fake_nvsmi(*args):
            calls.append(args)
            return ok_proc

        with patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch.object(Engine, "_nvsmi", side_effect=fake_nvsmi):
            st = eng._lock_gpu(1200, 810)
        self.assertTrue(st.ok)
        self.assertIn(("-lgc", "180,1200"), calls)
        self.assertIn(("-lmc", "405,810"), calls)

        # 2. effective_epp: battery/silent always cap at power; office follows key or falls back on 0x00
        self.assertEqual(eng.effective_epp("battery", 0x20)[0], "power")
        self.assertEqual(eng.effective_epp("battery", 0x00)[0], "power")
        self.assertEqual(eng.effective_epp("silent", 0x30)[0], "power")
        self.assertEqual(eng.effective_epp("office", 0x30), ("performance", "key"))
        self.assertEqual(eng.effective_epp("office", 0x00)[0], "balance_performance")

        # 3. Daemon._poll_ec_sync enforces power on battery even when EC is 0x00
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                d = Daemon(str(ROOT / "etc"))
                d.engine.state.profile = "battery"
                with patch.object(type(d.engine.ec), "available", new=True), \
                     patch.object(d.engine.ec, "current_mode", return_value={"value": 0x00, "label": "内部0"}), \
                     patch.object(d.engine.cpu, "policies", return_value=[]), \
                     patch.object(d.engine.cpu, "set_epp", return_value=Step("CPU.epp=power", True, "ok")) as m_epp:
                    self.assertTrue(d._poll_ec_sync())
                m_epp.assert_called_once_with("power")

        # 4. _set_vm_tuning and _set_pcie_aspm
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            dirty_p = tp / "dirty"
            laptop_p = tp / "laptop"
            aspm_p = tp / "policy"
            dirty_p.write_text("500\n", encoding="utf-8")
            laptop_p.write_text("0\n", encoding="utf-8")
            aspm_p.write_text("default [performance] powersave powersupersave\n", encoding="utf-8")

            with patch.object(eng_mod, "VM_DIRTY_WRITEBACK_PATH", str(dirty_p)), \
                 patch.object(eng_mod, "VM_LAPTOP_MODE_PATH", str(laptop_p)), \
                 patch.object(eng_mod, "ASPM_POLICY_PATH", str(aspm_p)):
                st_vm = eng._set_vm_tuning(1500, 5)
                self.assertTrue(st_vm.ok)
                self.assertEqual(dirty_p.read_text(encoding="utf-8").strip(), "1500")
                self.assertEqual(laptop_p.read_text(encoding="utf-8").strip(), "5")

                def fake_write_aspm(path, val):
                    Path(path).write_text(f"default performance [{val}] powersupersave\n", encoding="utf-8")

                with patch.object(eng_mod, "write_text", side_effect=fake_write_aspm):
                    st_aspm = eng._set_pcie_aspm("powersave")
                self.assertTrue(st_aspm.ok)
                self.assertFalse(eng._set_pcie_aspm("invalid").ok)

    def test_tray_refresh_returns_false_and_log_rotates(self) -> None:
        tray_path = ROOT / "tray/jlpower-tray"
        src = tray_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(tray_path))

        tray_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Tray")
        refresh_fn = next(n for n in tray_cls.body if isinstance(n, ast.FunctionDef) and n.name == "refresh")
        tick_fn = next(n for n in tray_cls.body if isinstance(n, ast.FunctionDef) and n.name == "_tick")

        refresh_returns = [n.value.value for n in ast.walk(refresh_fn) if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)]
        tick_returns = [n.value.value for n in ast.walk(tick_fn) if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)]
        self.assertEqual(refresh_returns, [False])
        self.assertEqual(tick_returns, [True])

        mod = self._load_tray_module()
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "tray.log"
            with patch.object(mod, "LOG", str(log_file)), patch.object(mod, "LOG_MAX_BYTES", 64):
                mod.log("first-line-" + "x" * 70)
                self.assertTrue(log_file.exists())
                self.assertFalse(Path(str(log_file) + ".1").exists())

                mod.log("second-line")
                rotated = Path(str(log_file) + ".1")
                self.assertTrue(rotated.exists())
                self.assertIn("first-line-", rotated.read_text(encoding="utf-8"))
                self.assertIn("second-line", log_file.read_text(encoding="utf-8"))

            fake = object.__new__(mod.Tray)
            fake.client = MagicMock()
            fake.client.status.side_effect = mod.DaemonUnavailable("GetStatus 失败")
            fake.status = {}
            fake._last_err = None
            fake.head = MagicMock()
            fake.items = {name: MagicMock() for name, _l, _d in mod.PROFILES}
            fake.mux_head = MagicMock()
            fake.ind = MagicMock()

            log_file2 = Path(tmp) / "tray2.log"
            with patch.object(mod, "LOG", str(log_file2)):
                self.assertIs(mod.Tray.refresh(fake), False)
                self.assertIs(mod.Tray.refresh(fake), False)
                lines = log_file2.read_text(encoding="utf-8").strip().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn("daemon 不可用: GetStatus 失败", lines[0])


class TestLinuxFixIntegration(unittest.TestCase):
    @staticmethod
    def _load_acpi_patch():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("jlpower_acpi_patch", str(ROOT / "bin/jlpower-acpi-patch"))
        spec = importlib.util.spec_from_loader("jlpower_acpi_patch", loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_pciehp_scan_status_unbind_on_fake_sysfs(self) -> None:
        script = str(ROOT / "bin/jlpower-pciehp")
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            pci_root = tp / "pci" / "devices"
            pci_root.mkdir(parents=True)
            drv_dir = tp / "bus" / "pci_express" / "drivers" / "pciehp"
            drv_dir.mkdir(parents=True)
            unbind_file = drv_dir / "unbind"
            unbind_file.write_text("", encoding="utf-8")

            port_dir = tp / "devices" / "pci0000:00" / "0000:00:01.1"
            gpu_dir = port_dir / "0000:01:00.0"
            gpu_dir.mkdir(parents=True)
            (gpu_dir / "vendor").write_text("0x10de\n", encoding="utf-8")
            (gpu_dir / "class").write_text("0x030000\n", encoding="utf-8")
            (pci_root / "0000:01:00.0").symlink_to(gpu_dir)

            svc_dir = port_dir / "0000:00:01.1:pcie004"
            svc_dir.mkdir()
            (svc_dir / "driver").symlink_to(drv_dir)

            env = os.environ.copy()
            env["JLPOWER_PCI_ROOT"] = str(pci_root)
            env["JLPOWER_PCIEHP_DRV"] = str(drv_dir)

            r_scan = subprocess.run([script, "--scan"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_scan.returncode, 0, r_scan.stderr)
            self.assertIn("0000:00:01.1:pcie004", r_scan.stdout)
            self.assertIn("pciehp", r_scan.stdout)

            r_st1 = subprocess.run([script, "--status"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_st1.returncode, 1)

            r_ub = subprocess.run([script, "--unbind"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_ub.returncode, 0)
            self.assertEqual(unbind_file.read_text(encoding="utf-8"), "0000:00:01.1:pcie004")

            # 模拟解绑后移除 driver 软链
            (svc_dir / "driver").unlink()
            r_st2 = subprocess.run([script, "--status"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_st2.returncode, 0)

            r_bad = subprocess.run([script, "--bad"], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_bad.returncode, 2)

        unit_text = (ROOT / "systemd/jlpower-pciehp.service").read_text(encoding="utf-8")
        self.assertIn("Before=sleep.target", unit_text)
        self.assertIn("RemainAfterExit=no", unit_text)
        self.assertIn("ExecStart=-/usr/local/bin/jlpower-pciehp --unbind", unit_text)

    def test_acpi_patch_cpmacpv4_upeprpl_and_mkinitcpio_hooks(self) -> None:
        mod = self._load_acpi_patch()

        sample_audio = '''DefinitionBlock ("", "SSDT", 2, "AMD", "CPMACPV4", 0x00000001)
{
    Method (M276, 0, Serialized)
    {
        If (!(M278 ^ M279))
        {
            M460 ("FEA-ASL-CpmPowerGateOn-1-End\\n", Zero, Zero, Zero, Zero, Zero, Zero)
            Release (M27E)
            Return (Zero)
        }
        If ((APGE == One))
        {
            If ((M27A == One))
            {
                Local0 = M017 (Zero, 0x08, One, 0x19, Zero, 0x08)
                Local1 = M019 (Local0, Zero, 0x05, Zero)
                If (((Local0 != Zero) && (Local0 != 0xFF)))
                {
                    If ((Local1 != 0xFFFFFFFF))
                    {
                        M27D ()
                    }
                }
            }
        }
    }
}
'''
        patched_audio = mod.patch_cpmacpv4(sample_audio)
        self.assertIn('"CPMACPV4", 0x00000002', patched_audio)
        self.assertIn("0x01241020", patched_audio)
        self.assertIn("While ((Local5 != Zero))", patched_audio)
        self.assertIn("M250 (Zero, Zero, Zero, 0x0124101C, One)", patched_audio)

        with self.assertRaises(ValueError):
            mod.patch_cpmacpv4(sample_audio.replace("M27D ()", "Noop"))

        sample_d3 = '''DefinitionBlock ("", "SSDT", 2, "AMD", "UPEPRPL ", 0x00000001)
{
                        Case (0x04)
                        {
                            If ((\\_SB.ACDC.RTAC == 0x20))
                            {
                                \\_SB.PCI0.SBRG.EC0.EYER = \\_SB.ACDC.YARR /* External reference */
                                \\_SB.PCI0.SBRG.EC0.EMON = \\_SB.ACDC.MONR /* External reference */
                            }
                            Else
                            {
                                \\_SB.PCI0.SBRG.EC0.EYER = Zero
                                \\_SB.PCI0.SBRG.EC0.EMON = Zero
                            }
                        }
}
'''
        patched_d3 = mod.patch_upeprpl(sample_d3)
        self.assertIn('"UPEPRPL ", 0x00000002', patched_d3)
        self.assertIn("If (CondRefOf (\\_SB.ACDC.RTAC))", patched_d3)

        with self.assertRaises(ValueError):
            mod.patch_upeprpl("DefinitionBlock (\"\", \"SSDT\", 2, \"AMD\", \"UPEPRPL \", 0x00000001) {}")

        conf = "HOOKS=(base systemd microcode autodetect modconf block filesystems)\n"
        conf_on, changed1 = mod.ensure_mkinitcpio_hook(conf, True)
        self.assertTrue(changed1)
        self.assertIn("microcode acpi_override autodetect", conf_on)
        conf_off, changed2 = mod.ensure_mkinitcpio_hook(conf_on, False)
        self.assertTrue(changed2)
        self.assertEqual(conf_off, conf)

    def test_hybrid_mode_skips_nvidia_smi_clock_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                eng = Engine(load_config(ROOT / "etc"))
                with patch.object(eng.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")), \
                     patch.object(eng.cpu, "set_epp", return_value=Step("E", True, "ok")), \
                     patch.object(eng.cpu, "set_boost", return_value=Step("B", True, "ok")), \
                     patch.object(eng.cpu, "set_max_mhz", return_value=Step("M", True, "ok")), \
                     patch.object(eng.cpu, "apply_ppt", return_value=Step("P", True, "ok")), \
                     patch.object(eng.cpu, "apply_co", return_value=Step("C", True, "ok")), \
                     patch.object(eng.gpu, "set_powerd", return_value=Step("G", True, "ok")), \
                     patch.object(eng.gpu, "set_ctgp", return_value=Step("X", True, "ok")), \
                     patch.object(eng.gpu, "set_clock_offsets", return_value=Step("O", True, "ok")), \
                     patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")), \
                     patch.object(eng, "_set_pcie_aspm", return_value=Step("A", True, "ok")), \
                     patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")), \
                     patch.object(eng, "_lock_gpu", return_value=Step("L", True, "ok")) as m_lock:
                    with patch.object(eng.detect, "mux_actual", return_value="hybrid"):
                        res_h = eng.apply("battery")
                    m_lock.assert_not_called()
                    self.assertTrue(any(s["name"] == "GPU.锁频" and s["skipped"] for s in res_h["steps"]))

                    with patch.object(eng.detect, "mux_actual", return_value="direct"):
                        eng.apply("battery")
                    m_lock.assert_called_once_with(1200, 810, None)

    def test_set_igpu_dpm_states(self) -> None:
        from jlpower.engine import ASPM_POLICIES, IGPU_DPM_LEVELS
        bad = Engine._set_igpu_dpm("invalid")
        self.assertFalse(bad.ok)

        with patch.object(Engine, "_find_igpu_dpm_path", return_value=None):
            missing = Engine._set_igpu_dpm("low")
        self.assertTrue(missing.ok)
        self.assertTrue(missing.skipped)

        with tempfile.TemporaryDirectory() as tmp:
            dpm = Path(tmp) / "power_dpm_force_performance_level"
            dpm.write_text("auto\n", encoding="utf-8")
            with patch.object(Engine, "_find_igpu_dpm_path", return_value=str(dpm)):
                ok = Engine._set_igpu_dpm("low")
            self.assertTrue(ok.ok)
            self.assertFalse(ok.skipped)
            self.assertEqual(dpm.read_text(encoding="utf-8").strip(), "low")

        cfg = load_config(ROOT / "etc")
        for name in cfg.profile_names:
            prof = cfg.profile(name)
            self.assertNotIn("vm_laptop_mode", prof)
            if "igpu_dpm" in prof:
                self.assertIn(prof["igpu_dpm"], IGPU_DPM_LEVELS)
            if "pcie_aspm" in prof:
                self.assertIn(prof["pcie_aspm"], ASPM_POLICIES)

    def test_resume_hook_shell_syntax(self) -> None:
        r = subprocess.run(["sh", "-n", str(ROOT / "systemd/50-jlpower-resume.sh")],
                           capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_shader_cache_env_script(self) -> None:
        script = ROOT / "etc/plasma-env/10-jlpower-shader-cache.sh"
        r = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        cmd = f'. "{script}"; printf "%s|%s|%s" "${{__GL_SHADER_DISK_CACHE:-}}" "${{__GL_SHADER_DISK_CACHE_SIZE:-}}" "${{__GL_SHADER_DISK_CACHE_SKIP_CLEANUP:-}}"'
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout, "1|10737418240|1")

    def test_ac_performance_epp_floor_and_nvml_offsets(self) -> None:
        from jlpower.backends import GpuBackend

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                eng = Engine(load_config(ROOT / "etc"))
                epp_game, _ = eng.effective_epp("game", 0xA0)
                epp_ai, _ = eng.effective_epp("ai", 0xA0)
                epp_office, _ = eng.effective_epp("office", 0xA0)
                self.assertEqual(epp_game, "performance")
                self.assertEqual(epp_ai, "balance_performance")
                self.assertEqual(epp_office, "power")

                with patch.object(eng.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")), \
                     patch.object(eng.cpu, "set_epp", return_value=Step("E", True, "ok")), \
                     patch.object(eng.cpu, "set_boost", return_value=Step("B", True, "ok")), \
                     patch.object(eng.cpu, "set_max_mhz", return_value=Step("M", True, "ok")), \
                     patch.object(eng.cpu, "apply_ppt", return_value=Step("P", True, "ok")), \
                     patch.object(eng.cpu, "apply_co", return_value=Step("C", True, "ok")), \
                     patch.object(eng.gpu, "set_powerd", return_value=Step("G", True, "ok")), \
                     patch.object(eng.gpu, "set_ctgp", return_value=Step("X", True, "ok")), \
                     patch.object(eng.gpu, "set_clock_offsets", return_value=Step("O", True, "ok")) as m_off, \
                     patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")), \
                     patch.object(eng, "_set_pcie_aspm", return_value=Step("A", True, "ok")), \
                     patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")), \
                     patch.object(eng, "_lock_gpu", return_value=Step("L", True, "ok")), \
                     patch.object(eng, "_unlock_gpu", return_value=Step("U", True, "ok")), \
                     patch.object(eng.detect, "mux_actual", return_value="direct"):
                    eng.apply("game")
                    eng.apply("office")
                self.assertEqual(m_off.call_args_list[0].args, (350, 1500))
                self.assertEqual(m_off.call_args_list[1].args, (0, 0))

        # _lock_gpu(None, None, mem_min=14001) runs -rgc and -lmc 14001,17000
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                eng = Engine(load_config(ROOT / "etc"))
                calls = []
                ok_proc = subprocess.CompletedProcess(["nvidia-smi"], 0, "2400, 14001, 120.0\n", "")
                def fake_nvsmi(*args):
                    calls.append(args)
                    return ok_proc
                with patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
                     patch.object(Engine, "_nvsmi", side_effect=fake_nvsmi):
                    st_min = eng._lock_gpu(None, None, mem_min=14001)
                self.assertTrue(st_min.ok)
                self.assertIn(("-rgc",), calls)
                self.assertIn(("-lmc", "14001,17000"), calls)

        with patch.object(GpuBackend, "power_state", return_value="D3cold"), \
             patch("ctypes.CDLL") as m_cdll:
            st_skip = GpuBackend.set_clock_offsets(0, 0)
        m_cdll.assert_not_called()
        self.assertTrue(st_skip.ok)
        self.assertTrue(st_skip.skipped)

        state = {"core": 0, "mem": 0}
        fake_nvml = MagicMock()
        fake_nvml.nvmlInit_v2.return_value = 0
        fake_nvml.nvmlDeviceGetHandleByIndex_v2.return_value = 0
        fake_nvml.nvmlDeviceSetGpcClkVfOffset.side_effect = lambda _d, v: (state.__setitem__("core", v.value) or 0)
        fake_nvml.nvmlDeviceSetMemClkVfOffset.side_effect = lambda _d, v: (state.__setitem__("mem", v.value) or 0)
        fake_nvml.nvmlDeviceGetGpcClkVfOffset.side_effect = lambda _d, p: (setattr(p._obj, "value", state["core"]) or 0)
        fake_nvml.nvmlDeviceGetMemClkVfOffset.side_effect = lambda _d, p: (setattr(p._obj, "value", state["mem"]) or 0)
        with patch.object(GpuBackend, "power_state", return_value="D0"), \
             patch("ctypes.CDLL", return_value=fake_nvml):
            st_clamp = GpuBackend.set_clock_offsets(999, -999)
        self.assertTrue(st_clamp.ok)
        self.assertEqual(state, {"core": 400, "mem": -500})
        self.assertIn("已夹紧", st_clamp.detail)

        # _lock_gpu(3050, None, mem_min=14001) runs both -lgc 180,3050 and -lmc 14001,17000
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                eng = Engine(load_config(ROOT / "etc"))
                calls = []
                ok_proc = subprocess.CompletedProcess(["nvidia-smi"], 0, "2400, 14751, 130.0\n", "")
                with patch("shutil.which", return_value="/usr/bin/nvidia-smi"), \
                     patch.object(Engine, "_nvsmi", side_effect=lambda *a: (calls.append(a) or ok_proc)):
                    st_both = eng._lock_gpu(3050, None, mem_min=14001)
                self.assertTrue(st_both.ok)
                self.assertIn(("-lgc", "180,3050"), calls)
                self.assertIn(("-lmc", "14001,17000"), calls)

        # hybrid mode: ai locks when AC online, skips when AC offline; office unlocks only when AC online & D0
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                eng = Engine(load_config(ROOT / "etc"))
                with patch.object(eng.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")), \
                     patch.object(eng.cpu, "set_epp", return_value=Step("E", True, "ok")), \
                     patch.object(eng.cpu, "set_boost", return_value=Step("B", True, "ok")), \
                     patch.object(eng.cpu, "set_max_mhz", return_value=Step("M", True, "ok")), \
                     patch.object(eng.cpu, "apply_ppt", return_value=Step("P", True, "ok")), \
                     patch.object(eng.cpu, "apply_co", return_value=Step("C", True, "ok")), \
                     patch.object(eng.gpu, "set_powerd", return_value=Step("G", True, "ok")), \
                     patch.object(eng.gpu, "set_ctgp", return_value=Step("X", True, "ok")), \
                     patch.object(eng.gpu, "set_clock_offsets", return_value=Step("O", True, "ok")), \
                     patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")), \
                     patch.object(eng, "_set_pcie_aspm", return_value=Step("A", True, "ok")), \
                     patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")), \
                     patch.object(eng, "_lock_gpu", return_value=Step("L", True, "ok")) as m_lock, \
                     patch.object(eng, "_unlock_gpu", return_value=Step("U", True, "ok")) as m_unlock, \
                     patch.object(eng.detect, "mux_actual", return_value="hybrid"):
                    with patch.object(eng.detect, "ac_online", return_value=True):
                        eng.apply("ai")
                    m_lock.assert_called_once_with(3050, None, None)

                    m_lock.reset_mock()
                    with patch.object(eng.detect, "ac_online", return_value=False):
                        eng.apply("ai")
                    m_lock.assert_not_called()

                    with patch.object(eng.detect, "ac_online", return_value=True), \
                         patch.object(GpuBackend, "power_state", return_value="D0"):
                        eng.apply("office")
                    m_unlock.assert_called_once()

                    m_unlock.reset_mock()
                    with patch.object(eng.detect, "ac_online", return_value=True), \
                         patch.object(GpuBackend, "power_state", return_value="D3cold"):
                        eng.apply("office")
                    m_unlock.assert_not_called()


class TestKsmAndPpd(unittest.TestCase):
    def test_set_ksm_on_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ksm = Path(tmp)
            for name in ("run", "sleep_millisecs", "pages_to_scan", "use_zero_pages", "smart_scan"):
                (ksm / name).write_text("0\n", encoding="utf-8")
            with patch("jlpower.engine.KSM_DIR", str(ksm)):
                st_on = Engine._set_ksm(True)
                self.assertTrue(st_on.ok)
                self.assertEqual((ksm / "run").read_text(encoding="utf-8").strip(), "1")
                self.assertEqual((ksm / "sleep_millisecs").read_text(encoding="utf-8").strip(), "200")
                self.assertEqual((ksm / "pages_to_scan").read_text(encoding="utf-8").strip(), "100")
                self.assertEqual((ksm / "use_zero_pages").read_text(encoding="utf-8").strip(), "1")
                self.assertEqual((ksm / "smart_scan").read_text(encoding="utf-8").strip(), "1")

                st_off = Engine._set_ksm(False)
                self.assertTrue(st_off.ok)
                self.assertEqual((ksm / "run").read_text(encoding="utf-8").strip(), "0")

    def test_ppd_mapping_and_bridge(self) -> None:
        from jlpower.ppd import PowerProfilesBridge, jlpower_to_ppd, ppd_to_jlpower

        self.assertEqual(jlpower_to_ppd("battery"), "power-saver")
        self.assertEqual(jlpower_to_ppd("silent"), "power-saver")
        self.assertEqual(jlpower_to_ppd("office"), "balanced")
        self.assertEqual(jlpower_to_ppd("present"), "balanced")
        self.assertEqual(jlpower_to_ppd("game"), "performance")
        self.assertEqual(jlpower_to_ppd("ai"), "performance")

        self.assertEqual(ppd_to_jlpower("power-saver", True), "silent")
        self.assertEqual(ppd_to_jlpower("power-saver", False), "battery")
        self.assertEqual(ppd_to_jlpower("balanced", True), "office")
        self.assertEqual(ppd_to_jlpower("performance", True), "game")

        fake_daemon = types.SimpleNamespace(
            engine=types.SimpleNamespace(
                state=types.SimpleNamespace(profile="ai"),
                detect=types.SimpleNamespace(ac_online=lambda: True),
            ),
            apply_from_ppd=MagicMock(),
        )
        bridge = PowerProfilesBridge(fake_daemon)
        # Already in 'ai' -> 'performance': must not override 'ai' with 'game'
        bridge._apply_ppd_profile("performance")
        fake_daemon.apply_from_ppd.assert_not_called()

        # Switching to 'balanced' -> 'office'
        bridge._apply_ppd_profile("balanced")
        fake_daemon.apply_from_ppd.assert_called_once_with("office")

        # HoldProfile / ReleaseProfile cookie tracking
        from gi.repository import GLib
        inv = MagicMock()
        bridge._on_method(
            None, ":1.1", "/org/freedesktop/UPower/PowerProfiles",
            "org.freedesktop.UPower.PowerProfiles",
            "HoldProfile",
            GLib.Variant("(sss)", ("performance", "compile", "vivado")),
            inv,
        )
        cookie = inv.return_value.call_args[0][0].unpack()[0]
        self.assertIn(cookie, bridge._holds)
        inv2 = MagicMock()
        bridge._on_method(
            None, ":1.1", "/org/freedesktop/UPower/PowerProfiles",
            "org.freedesktop.UPower.PowerProfiles",
            "ReleaseProfile",
            GLib.Variant("(u)", (cookie,)),
            inv2,
        )
        self.assertNotIn(cookie, bridge._holds)

    def test_daemon_write_hud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                d = Daemon(str(ROOT / "etc"))
                d.engine.state.profile = "game"
                with patch.object(type(d.engine.ec), "available", new=True), \
                     patch.object(d.engine.ec, "current_mode", return_value={"value": 0x30}), \
                     patch.object(d.engine.ec, "fan_level", return_value={"cpu": 4200, "gpu": 4500}):
                    d._write_hud()
                rdir = Path(tmp) / "run"
                mode_txt = (rdir / "hud_mode.txt").read_text(encoding="utf-8").strip()
                fan_txt = (rdir / "hud_fan.txt").read_text(encoding="utf-8").strip()
                self.assertTrue(mode_txt.startswith("game [Beast] KSM:"))
                self.assertEqual(fan_txt, "CPU 4200 / GPU 4500 RPM")


class TestTopPower(unittest.TestCase):
    @staticmethod
    def _load_top_mod():
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("jlpower_top_mod", str(ROOT / "bin" / "jlpower-top"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_top_msr_all_cores_and_cpu0_fallback(self) -> None:
        mod = self._load_top_mod()
        # 1) Root + MSR: 16 physical cores sum accurately; SoC = pkg - all_cores
        e_unit = 0.5 ** 16
        # Each core +200000 ticks (~3.05 W over 1s), 16 cores = 48.83 W; pkg = 80.0 W
        vals = {mod.RAPL_PKG: [1_000_000_000.0, 1_080_000_000.0],
                mod.RAPL_CORE: [1_000_000.0, 4_000_000.0]}
        c0 = {i: 1000 for i in range(16)}
        c1 = {i: 201000 for i in range(16)}
        msr_seq = iter([(e_unit, c0), (e_unit, c1)])
        t_vals = iter([100.0, 101.0])
        with patch.object(mod.time, "time", side_effect=lambda: next(t_vals, 101.0)), \
             patch.object(mod, "num", side_effect=lambda p: vals[p].pop(0) if p in vals else None), \
             patch.object(mod, "_read_amd_msr_cores", side_effect=lambda: next(msr_seq)), \
             patch.object(mod, "_phys_core_cpus", return_value=list(range(16))), \
             patch.object(mod, "hwmon", return_value=None), \
             patch.object(mod, "ec_read", return_value=None), \
             patch.object(mod, "rd", return_value=""):
            mod.collect()
            res = mod.collect()
        self.assertAlmostEqual(res["cpu"]["pkg"], 80.0, places=1)
        self.assertEqual(res["cpu"]["core_scope"], "all")
        self.assertAlmostEqual(res["cpu"]["core"], 48.83, places=1)
        self.assertAlmostEqual(res["cpu"]["soc"], 31.17, places=1)

        # 2) Fallback without MSR on multi-core CPU: marks cpu0 and does not compute bogus SoC
        mod._prev.update(pkg=None, core=None, msr_cores=None, msr_unit=None, t=None)
        vals2 = {mod.RAPL_PKG: [2_000_000_000.0, 2_100_000_000.0],
                 mod.RAPL_CORE: [1_000_000.0, 6_000_000.0]}
        t_vals2 = iter([200.0, 201.0])
        with patch.object(mod.time, "time", side_effect=lambda: next(t_vals2, 201.0)), \
             patch.object(mod, "num", side_effect=lambda p: vals2[p].pop(0) if p in vals2 else None), \
             patch.object(mod, "_read_amd_msr_cores", return_value=None), \
             patch.object(mod, "_phys_core_cpus", return_value=list(range(16))), \
             patch.object(mod, "hwmon", return_value=None), \
             patch.object(mod, "ec_read", return_value=None), \
             patch.object(mod, "rd", return_value=""):
            mod.collect()
            res2 = mod.collect()
        self.assertEqual(res2["cpu"]["core_scope"], "cpu0")
        self.assertAlmostEqual(res2["cpu"]["core"], 5.0, places=1)
        self.assertIsNone(res2["cpu"]["soc"])

    def test_top_hud_ec_and_nvml_d3cold_backoff(self) -> None:
        mod = self._load_top_mod()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "hud_mode.txt").write_text("battery [Office] KSM:off\n")
            (run_dir / "hud_fan.txt").write_text("CPU 1533 / GPU 1315 RPM\n")
            with patch.object(mod, "RUN_DIR", str(run_dir)):
                ec_lbl, fan = mod._read_hud_ec(max_age=10.0)
            self.assertEqual(ec_lbl, "办公")
            self.assertEqual(fan["rpm"], 1533)
            self.assertEqual(fan["rpm_gpu"], 1315)

        reader = mod._NvmlReader()
        fake_idle = {"power": 6.0, "util": 0.0, "enc": 0.0, "dec": 0.0}
        with patch.object(reader, "_ensure_handle", return_value=True), \
             patch.object(reader, "_query_nvml", return_value=fake_idle) as m_q, \
             patch.object(reader, "shutdown", wraps=reader.shutdown) as m_sd:
            # 1) D3cold 绝不触发 NVML 查询
            with patch.object(mod, "rd", return_value="D3cold"):
                d_sleep = reader.read("hybrid", continuous=True)
            self.assertEqual(d_sleep, {"throttle": "D3cold"})
            m_q.assert_not_called()

            # 2) hybrid 下连续两次空闲 -> shutdown + 进入 10s 退避窗
            t_mono = iter([10.0, 11.0, 12.0])
            with patch.object(mod, "rd", return_value="D0"), \
                 patch.object(mod.time, "monotonic", side_effect=lambda: next(t_mono)):
                reader.read("hybrid", continuous=True)
                reader.read("hybrid", continuous=True)
                self.assertEqual(m_q.call_count, 2)
                self.assertGreaterEqual(m_sd.call_count, 2)
                reader.read("hybrid", continuous=True)
                # 第 3 次处于退避窗内，直接返回缓存，不再打扰 NVML
                self.assertEqual(m_q.call_count, 2)

    def test_top_continuous_reuses_msr_and_slow_cache(self) -> None:
        mod = self._load_top_mod()
        mod._prev.update(pkg=None, core=None, msr_cores=None, msr_unit=None,
                         msr_t=None, core_w=None, soc_w=None, t=None)
        mod._SLOW_CACHE.clear()
        mod._SLOW_CACHE.update({"t": -1.0, "ec_t": -1.0})
        e_unit = 0.5 ** 16
        c0 = {i: 1000 for i in range(8)}
        c1 = {i: 101000 for i in range(8)}
        msr_seq = iter([(e_unit, c0), (e_unit, c1)])
        vals = {mod.RAPL_PKG: [1_000_000_000.0, 1_040_000_000.0, 1_080_000_000.0],
                mod.RAPL_CORE: [0.0, 0.0, 0.0]}
        t_vals = iter([100.0, 101.0, 102.0])
        with patch.object(mod.time, "time", side_effect=lambda: next(t_vals, 102.0)), \
             patch.object(mod, "num", side_effect=lambda p: vals[p].pop(0) if p in vals else None), \
             patch.object(mod, "_read_amd_msr_cores", side_effect=lambda: next(msr_seq)) as m_msr, \
             patch.object(mod, "_phys_core_cpus", return_value=list(range(8))), \
             patch.object(mod, "hwmon", return_value=None), \
             patch.object(mod, "_read_hud_ec", return_value=("办公", {"level": None, "level_gpu": None, "rpm": 1400, "rpm_gpu": 1200})), \
             patch.object(mod, "ec_read") as m_ec, \
             patch.object(mod._NVML, "read", return_value={"throttle": "D3cold"}), \
             patch.object(mod, "rd", return_value=""):
            mod.collect(continuous=True, include_msr=True, include_slow=True, include_ec_levels=False)
            r1 = mod.collect(continuous=True, include_msr=True, include_slow=False, include_ec_levels=False)
            r2 = mod.collect(continuous=True, include_msr=False, include_slow=False, include_ec_levels=False)
        self.assertEqual(m_msr.call_count, 2)
        m_ec.assert_not_called()
        self.assertEqual(r2["ec"]["label"], "办公")
        self.assertEqual(r2["fan"]["rpm"], 1400)
        self.assertAlmostEqual(r2["cpu"]["pkg"], 40.0, places=1)
        self.assertEqual(r2["cpu"]["core"], r1["cpu"]["core"])

    def test_daemon_gpu_guard_recovers_zeroed_offsets(self) -> None:
        from jlpower.backends import GpuBackend
        from jlpower.daemon import Daemon

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                d = Daemon(str(ROOT / "etc"))
                d.engine.state.profile = "game"
                with patch.object(GpuBackend, "power_state", return_value="D0"), \
                     patch.object(d.engine.gpu, "get_clock_offsets", return_value=(0, 0)), \
                     patch.object(d.engine.gpu, "set_clock_offsets",
                                  return_value=Step("GPU", True, "ok")) as m_set:
                    self.assertTrue(d._poll_gpu_guard())
                    m_set.assert_called_once_with(350, 1500)

                # Non-zero manual OC should not be overwritten
                with patch.object(GpuBackend, "power_state", return_value="D0"), \
                     patch.object(d.engine.gpu, "get_clock_offsets", return_value=(300, 1500)), \
                     patch.object(d.engine.gpu, "set_clock_offsets") as m_set2:
                    self.assertTrue(d._poll_gpu_guard())
                    m_set2.assert_not_called()

                # Sleeping dGPU (D3cold) must not be touched
                with patch.object(GpuBackend, "power_state", return_value="D3cold"), \
                     patch.object(d.engine.gpu, "get_clock_offsets") as m_get, \
                     patch.object(d.engine.gpu, "set_clock_offsets") as m_set3:
                    self.assertIsNone(GpuBackend.get_clock_offsets())
                    self.assertTrue(d._poll_gpu_guard())
                    m_get.assert_not_called()
                    m_set3.assert_not_called()


if __name__ == "__main__":
    unittest.main()
