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

    @staticmethod
    def _mock_apply_env(eng: Engine):
        from contextlib import ExitStack
        stack = ExitStack()
        for obj, attr, ret in (
            (eng.ec, "set_quiet_boost", Step("EC.quiet", True, "ok")),
            (eng.cpu, "set_epp", Step("CPU.epp", True, "ok")),
            (eng.cpu, "set_boost", Step("CPU.boost", True, "ok")),
            (eng.cpu, "set_max_mhz", Step("CPU.max", True, "ok")),
            (eng.cpu, "apply_co", Step("CPU.co", True, "ok")),
            (eng.gpu, "set_powerd", Step("GPU.powerd", True, "ok")),
            (eng.gpu, "set_ctgp", Step("GPU.ctgp", True, "ok")),
            (eng.gpu, "set_clock_offsets", Step("GPU.偏移", True, "ok")),
            (eng.gpu, "apply_vf_curve", Step("GPU.VF曲线", True, "ok")),
            (eng, "_lock_gpu", Step("GPU.锁频", True, "ok")),
            (eng, "_set_igpu_dpm", Step("iGPU.dpm", True, "ok")),
            (eng, "_set_pcie_aspm", Step("PCIe.aspm", True, "ok")),
            (eng, "_set_vm_tuning", Step("VM.回写策略", True, "ok")),
            (eng, "_unlock_gpu", Step("GPU.unlock", True, "ok")),
        ):
            stack.enter_context(patch.object(obj, attr, return_value=ret))
        return stack

    def test_ppt_reset_note_when_no_default(self) -> None:
        eng = Engine(self.cfg)
        cpu_sec = eng.cfg.main.get("cpu")
        prev_default = cpu_sec.pop("default_ppt", None) if isinstance(cpu_sec, dict) else None
        try:
            with self._mock_apply_env(eng), \
                 patch.object(eng.cpu, "apply_ppt", return_value=Step("CPU.ppt", True, "ok")):
                eng.apply("ai")
                self.assertTrue(eng.state.ppt_modified)
                res = eng.apply("office")
        finally:
            if isinstance(cpu_sec, dict) and prev_default is not None:
                cpu_sec["default_ppt"] = prev_default
        ppt_steps = [s for s in res["steps"] if s["name"] == "CPU.ppt"]
        self.assertEqual(len(ppt_steps), 1)
        self.assertIn("重启恢复", ppt_steps[0]["detail"])

    def test_ppt_reset_restores_configured_default_ppt(self) -> None:
        eng = Engine(self.cfg)
        expected = dict(eng.cfg.get("cpu.default_ppt"))
        self.assertEqual(expected, {"stapm": 125, "fast": 145, "slow": 135, "tctl": 94})
        with self._mock_apply_env(eng), \
             patch.object(eng.cpu, "apply_ppt", return_value=Step("CPU.ppt", True, "ok")) as m_ppt:
            eng.apply("game")
            self.assertTrue(eng.state.ppt_modified)
            res = eng.apply("office")
        self.assertFalse(eng.state.ppt_modified)
        self.assertEqual(m_ppt.call_args_list[-1].args[0], expected)
        ppt_steps = [s for s in res["steps"] if s["name"] == "CPU.ppt"]
        self.assertEqual(len(ppt_steps), 1)
        self.assertFalse(ppt_steps[0]["skipped"])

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

    def test_gpu_set_powerd_resets_start_limit_on_failure(self) -> None:
        from jlpower.backends import GpuBackend
        gpu = GpuBackend(self.cfg, ECBackend(self.cfg))
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["systemctl", "start"] and sum(1 for c in calls if c[:2] == ["systemctl", "start"]) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "start-limit-hit")
            if cmd[:2] == ["systemctl", "is-active"]:
                return subprocess.CompletedProcess(cmd, 0, "active\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch("subprocess.run", side_effect=fake_run):
            st = gpu.set_powerd(True)
        self.assertTrue(st.ok)
        self.assertEqual(calls, [
            ["systemctl", "start", "nvidia-powerd.service"],
            ["systemctl", "reset-failed", "nvidia-powerd.service"],
            ["systemctl", "start", "nvidia-powerd.service"],
            ["systemctl", "is-active", "nvidia-powerd.service"],
        ])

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
             patch.object(eng.gpu, "apply_vf_curve", return_value=Step("VF", True, "ok")), \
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

        bad_abm = Engine._set_panel_power_savings(9)
        self.assertFalse(bad_abm.ok)
        with patch.object(Engine, "_find_panel_power_savings_path", return_value=None):
            skip_abm = Engine._set_panel_power_savings(2)
        self.assertTrue(skip_abm.ok and skip_abm.skipped)
        with tempfile.TemporaryDirectory() as tmp:
            abm = Path(tmp) / "panel_power_savings"
            abm.write_text("0\n", encoding="utf-8")
            with patch.object(Engine, "_find_panel_power_savings_path", return_value=str(abm)):
                ok_abm = Engine._set_panel_power_savings(2)
            self.assertTrue(ok_abm.ok and not ok_abm.skipped)
            self.assertEqual(abm.read_text(encoding="utf-8").strip(), "2")

        with patch.object(Engine, "_find_panel_power_savings_path", return_value="/tmp/fake_abm"), \
             patch("jlpower.engine.write_text", side_effect=OSError(16, "Device or resource busy")):
            busy_abm = Engine._set_panel_power_savings(2)
        self.assertTrue(busy_abm.ok and busy_abm.skipped)

        with patch("shutil.which", return_value="/usr/bin/iw"), \
             patch("glob.glob", return_value=["/sys/class/net/wlp3s0/wireless"]), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess(["iw"], 0, "", "")) as mock_iw:
            st_wifi = Engine._set_wifi_power_save(True)
        self.assertTrue(st_wifi.ok and not st_wifi.skipped)
        self.assertEqual(mock_iw.call_args[0][0], ["/usr/bin/iw", "dev", "wlp3s0", "set", "power_save", "on"])

        with tempfile.TemporaryDirectory() as tmp:
            cpu_root = Path(tmp) / "cpu"
            for cid in range(16):
                cdir = cpu_root / f"cpu{cid}"
                (cdir / "topology").mkdir(parents=True)
                (cdir / "topology/physical_package_id").write_text("0\n", encoding="utf-8")
                (cdir / "topology/core_id").write_text(f"{cid % 8}\n", encoding="utf-8")
                if cid > 0:
                    (cdir / "online").write_text("1\n", encoding="utf-8")
            from jlpower.backends import CpuBackend
            cpu_be = CpuBackend(load_config(ROOT / "etc"))
            cpu_be.cpu_sysfs_dir = str(cpu_root)
            st4 = cpu_be.set_online_cores(4)
            self.assertTrue(st4.ok and not st4.skipped)
            online_after = [cid for cid in range(1, 16) if (cpu_root / f"cpu{cid}/online").read_text().strip() == "1"]
            self.assertEqual(online_after, [1, 2, 3, 8, 9, 10, 11])
            st_all = cpu_be.set_online_cores(0)
            self.assertTrue(st_all.ok and not st_all.skipped)
            online_restored = [cid for cid in range(1, 16) if (cpu_root / f"cpu{cid}/online").read_text().strip() == "1"]
            self.assertEqual(online_restored, list(range(1, 16)))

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
                     patch.object(eng.gpu, "apply_vf_curve", return_value=Step("VF", True, "ok")) as m_vf, \
                     patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")), \
                     patch.object(eng, "_set_pcie_aspm", return_value=Step("A", True, "ok")), \
                     patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")), \
                     patch.object(eng, "_lock_gpu", return_value=Step("L", True, "ok")), \
                     patch.object(eng, "_unlock_gpu", return_value=Step("U", True, "ok")), \
                     patch.object(eng.detect, "mux_actual", return_value="direct"):
                    eng.apply("ai")
                    eng.apply("office")
                self.assertEqual(m_off.call_args_list[0].args, (0, 1500))
                self.assertEqual(m_off.call_args_list[1].args, (0, 0))
                self.assertEqual(m_vf.call_args_list[0].args[0], eng.cfg.profile("ai")["dgpu_vf"])
                self.assertTrue(m_vf.call_args_list[1].kwargs.get("reset"))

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
                    m_lock.assert_called_once_with(3150, None, None)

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
        mod = TestTopPower._load_top_mod()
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
        mod = TestTopPower._load_top_mod()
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
        mod = TestTopPower._load_top_mod()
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

    def test_top_portrait_layout_and_help_no_clipping(self) -> None:
        mod = TestTopPower._load_top_mod()
        sample = {
            "cpu": {"pkg": 54.5, "core": 2.4, "soc": 12.0, "core_scope": "all",
                    "mhz": 5212.0, "epp": "performance", "boost": "1"},
            "dgpu": {"power": 155.0, "util": 99.0, "clock": 2767.0, "mem": 14751.0,
                     "limit_w": 170.0, "max_limit_w": 175.0, "temp": 84.5,
                     "vram_used": 5981.0, "vram_total": 12227.0, "pcie_gen": 4.0, "pcie_width": 8.0},
            "igpu": 0.02,
            "bat": {"cap": 100.0, "status": "Full", "energy_wh": 80.1, "volt": 16.77,
                    "amp": 0.0, "cycles": 0, "health": 100.0},
            "temps": {"tctl": 84.0, "tccd1": 79.5, "tccd2": 76.0},
            "fan": {"rpm": 4791, "rpm_gpu": 4753, "level": 200, "level_gpu": 200},
            "ec": {"label": "狂暴"},
            "nvme": [{"name": "ZHITAI TiP", "temp": 56.0}, {"name": "YMTC PC41Q", "temp": 53.0}],
            "mem": {"used_gb": 11.7, "total_gb": 14.8, "pct": 79.0, "spd_temp": 61.0},
            "io": {"rd": 1.0, "wr": 2.0},
            "net": {"rx": 0.12, "tx": 0.34},
            "wifi": {"temp": 48.0},
            "profile": "game", "mux": "direct", "total": 219.5, "load": "2.10", "src": "estimate",
        }
        with mod.LOCK:
            mod.SNAP.clear()
            mod.SNAP.update(sample)
            for k in mod.HIST:
                mod.HIST[k].clear()
            mod.HIST["cpu"].extend([40.0, 54.5])
            mod.HIST["dgpu"].extend([140.0, 155.0])
            mod.HIST["total"].extend([190.0, 219.5])

        for rows, cols in ((36, 48), (40, 68)):
            scr = mod._PreviewScreen(rows, cols, color=False)
            mod.draw(scr)
            txt = scr.render()
            for title in ("CPU", "独显", "整机", "温度 / 风扇", "电池", "系统"):
                self.assertIn(title, txt, f"missing {title} at {cols}x{rows}")
            for expected in ("4791/4753", "CCD1 79.5℃", "CCD2 76.0℃", "WiFi 48℃", "循环0 健康100%"):
                self.assertIn(expected, txt, f"missing {expected} at {cols}x{rows}")
            for line in txt.splitlines():
                if line.startswith(("╭", "│", "╰")):
                    self.assertEqual(mod._dw(line), cols, f"broken border at {cols}x{rows}: {line!r}")

        # Verify _gpu_power_pct uses dynamic limit_w (e.g. 200 W VBIOS) instead of hardcoded 140 W
        self.assertAlmostEqual(mod._gpu_power_pct({"power": 195.0, "limit_w": 200.0}), 97.5)
        self.assertAlmostEqual(mod._gpu_power_pct({"power": 140.0}), 100.0)

        help_scr = mod._PreviewScreen(28, 46, color=False)
        mod.draw_help(help_scr)
        help_txt = help_scr.render()
        self.assertIn("jlpower-top 帮助", help_txt)
        for line in help_txt.splitlines():
            if line.startswith(("╭", "│", "╰")):
                self.assertTrue(line.endswith(("╮", "│", "╯")), f"broken help border: {line!r}")

    def test_top_fan_val_and_zero_rpm_display(self) -> None:
        mod = TestTopPower._load_top_mod()
        self.assertEqual(mod._fan_val(0), "0")
        self.assertEqual(mod._fan_val(None), "—")
        self.assertEqual(mod._fan_val(2986), "2986")
        sample = {
            "ts": 100.0,
            "ec": "狂暴",
            "mode": "狂暴",
            "profile": "game",
            "cpu": {"util": 25.0, "mhz": 3500, "pkg_w": 30.0, "core_w": 20.0,
                    "cores": [3500.0] * 4, "epp": "performance", "boost": 1, "cap_mhz": 5460,
                    "c0": 10.0, "c6": 80.0},
            "dgpu": {"present": True, "pci_state": "D0", "util": 0, "mem_util": 0,
                     "sclk": 180, "mclk": 405, "power": 15.0, "limit": 25.0,
                     "temp": 45.0, "pstate": "P8", "vram_used": 500, "vram_total": 12288,
                     "throttle": "PwrCap"},
            "igpu": 0.5,
            "total": 45.5,
            "src": "comp",
            "temps": {"tctl": 60.0, "tccd1": 55.0, "tccd2": 52.0},
            "fan": {"rpm": 0, "rpm_gpu": 2961, "level": None, "level_gpu": None},
            "bat": {"status": "Charging", "cap": 85, "energy_wh": 68.0, "smooth_w": 25.0,
                    "volt": 16.0, "amp": 1.5, "runtime_h": None, "to_full_h": 0.4,
                    "cycles": 0, "health": 100.0, "charge_w": 25.0},
            "nvme": [],
            "wifi": None,
            "io": {"rd": 0.0, "wr": 0.0},
            "mem": {"used_gb": 8.0, "total_gb": 32.0, "pct": 25.0, "spd_temp": 40.0},
            "net": {"rx_kbs": 0.0, "tx_kbs": 0.0},
            "procs": [],
            "gpu_procs": [],
        }
        with mod.LOCK:
            mod.SNAP.clear()
            mod.SNAP.update(sample)
        scr = mod._PreviewScreen(10, 48, color=False)
        mod._sec_thermal_portrait(scr, 0, 0, 48, sample, False)
        self.assertIn("风扇 0/2961", scr.render())

    def test_daemon_gpu_guard_recovers_zeroed_offsets(self) -> None:
        from jlpower.backends import GpuBackend
        from jlpower.daemon import Daemon

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                d = Daemon(str(ROOT / "etc"))
                d.engine.state.profile = "ai"
                with patch.object(GpuBackend, "power_state", return_value="D0"), \
                     patch.object(d.engine.gpu, "get_clock_offsets", return_value=(0, 0)), \
                     patch.object(d.engine.gpu, "set_clock_offsets",
                                  return_value=Step("GPU", True, "ok")) as m_set, \
                     patch.object(d.engine, "_lock_gpu", return_value=Step("GPU.锁频", True, "ok")) as m_lock, \
                     patch.object(d.engine.gpu, "apply_vf_curve",
                                  return_value=Step("GPU.VF", True, "ok")) as m_vf:
                    self.assertTrue(d._poll_gpu_guard())
                    m_set.assert_called_once_with(0, 1500)
                    m_lock.assert_called_once_with(3150, None, None)
                    m_vf.assert_called_once()

                # Legacy NVML-only profile without dgpu_vf still recovers core+mem offset
                d.engine.cfg.profiles["legacy_test"] = {
                    "dgpu_core_offset": 350, "dgpu_mem_offset": 1500
                }
                d.engine.state.profile = "legacy_test"
                with patch.object(GpuBackend, "power_state", return_value="D0"), \
                     patch.object(d.engine.gpu, "get_clock_offsets", return_value=(0, 0)), \
                     patch.object(d.engine.gpu, "set_clock_offsets",
                                  return_value=Step("GPU", True, "ok")) as m_set_leg:
                    self.assertTrue(d._poll_gpu_guard())
                    m_set_leg.assert_called_once_with(350, 1500)
                d.engine.state.profile = "game"

                # Non-zero manual OC should not be overwritten
                with patch.object(GpuBackend, "power_state", return_value="D0"), \
                     patch.object(d.engine.gpu, "get_clock_offsets", return_value=(300, 1500)), \
                     patch.object(d.engine.gpu, "set_clock_offsets") as m_set2:
                    self.assertTrue(d._poll_gpu_guard())
                    m_set2.assert_not_called()

                # Sleeping dGPU (D3cold) must not be touched
                with patch.object(GpuBackend, "power_state", return_value="D3cold"), \
                     patch.object(d.engine.gpu, "get_clock_offsets") as m_get, \
                     patch.object(d.engine.gpu, "set_clock_offsets") as m_set3, \
                     patch.object(d.engine.gpu, "apply_vf_curve") as m_vf3:
                    self.assertIsNone(GpuBackend.get_clock_offsets())
                    self.assertTrue(d._poll_gpu_guard())
                    m_get.assert_not_called()
                    m_set3.assert_not_called()
                    m_vf3.assert_not_called()

    def test_nvapi_vf_domain_boundary_and_segmented_plan(self) -> None:
        import struct
        from jlpower import nvapi_vf

        # Construct fake GetStatus / GetControl buffers mimicking RTX 5070 Ti Laptop:
        # idx 0..4 ascending graphics points, idx 5 drops voltage (foreign domain)
        sbuf = bytearray(nvapi_vf.STATUS_SIZE)
        cbuf = bytearray(nvapi_vf.CONTROL_SIZE)
        mask = bytearray(nvapi_vf.MASK_BYTES)
        samples = [
            (0, 180000, 450000, 0),
            (25, 1065000, 610000, 0),
            (35, 1500000, 700000, 0),
            (45, 2000000, 760000, 0),
            (95, 2900000, 1000000, 0),
            (126, 3082000, 1240000, 0),
            (127, 405000, 525000, 0),  # Foreign domain after 1240 mV -> must truncate!
        ]
        for idx, f_khz, v_uv, d_khz in samples:
            mask[idx // 8] |= 1 << (idx % 8)
            struct.pack_into("<II", sbuf, nvapi_vf.STATUS_ENTRIES_OFF + idx * nvapi_vf.STATUS_STRIDE, f_khz, v_uv)
            struct.pack_into("<i", cbuf, nvapi_vf.CONTROL_ENTRIES_OFF + idx * nvapi_vf.CONTROL_STRIDE + nvapi_vf.CONTROL_DELTA_OFF, d_khz)

        pts = nvapi_vf.extract_graphics_domain(sbuf, cbuf, mask, scale=1)
        self.assertEqual([p.index for p in pts], [0, 25, 35, 45, 95, 126])

        plan = nvapi_vf.plan_segmented_vf_offsets(
            pts,
            {"protect_below_mv": 650, "ramp_end_mv": 750, "offset_mhz": 350, "cap_mhz": 3150},
        )
        # Low-voltage / Max-Q step untouched
        self.assertEqual(plan[0], 0)
        self.assertEqual(plan[25], 0)
        # Ramp point at 700mV is half of +352.5MHz -> +176.25MHz snapped to 7500kHz grid = +180000 kHz
        self.assertEqual(plan[35], 180000)
        # Sweet spot at 760mV gets full +350MHz snapped to 7500kHz grid = +352500 kHz
        self.assertEqual(plan[45], 352500)
        # Tail flattened at <= 3150 MHz: at 1000mV (base 2900MHz), 3150-2900 = +250MHz -> floor step 247500
        self.assertLessEqual(2900000 + plan[95], 3150000)
        self.assertLessEqual(3082000 + plan[126], 3150000)
        self.assertNotIn(127, plan)

        # Piecewise knots + explicit point_deltas override
        kplan = nvapi_vf.plan_segmented_vf_offsets(
            pts,
            {
                "protect_below_mv": 650,
                "knots": [[650, 0], [750, 300], [900, 360], [1050, 375]],
                "point_deltas": {"45": 330},
                "cap_mhz": 3050,
            },
        )
        self.assertEqual(kplan[0], 0)
        self.assertEqual(kplan[25], 0)
        self.assertEqual(kplan[35], 150000)
        self.assertEqual(kplan[45], 330000)
        self.assertLessEqual(2900000 + kplan[95], 3050000)
        self.assertLessEqual(3082000 + kplan[126], 3050000)

    def test_nvapi_vf_d3cold_skips_and_engine_vf_order(self) -> None:
        from jlpower import nvapi_vf
        from jlpower.backends import GpuBackend

        with patch.object(nvapi_vf, "dgpu_power_state", return_value="D3cold"), \
             patch("subprocess.run") as m_sub:
            res = nvapi_vf.run_isolated("apply", {"vf_cfg": {"offset_mhz": 350}})
        m_sub.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertTrue(res["skipped"])

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {
                "JLPOWER_RUN": str(Path(tmp) / "run"),
                "JLPOWER_STATE": str(Path(tmp) / "state"),
            }):
                eng = Engine(load_config(ROOT / "etc"))
                call_order = []
                import contextlib
                with contextlib.ExitStack() as stack:
                    for ctx in (
                        patch.object(eng.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")),
                        patch.object(eng.ec, "set_perf_mode", return_value=Step("P", True, "ok")),
                        patch.object(eng.cpu, "set_epp", return_value=Step("E", True, "ok")),
                        patch.object(eng.cpu, "set_boost", return_value=Step("B", True, "ok")),
                        patch.object(eng.cpu, "set_max_mhz", return_value=Step("M", True, "ok")),
                        patch.object(eng.cpu, "apply_ppt", return_value=Step("T", True, "ok")),
                        patch.object(eng.cpu, "apply_co", return_value=Step("C", True, "ok")),
                        patch.object(eng.cpu, "apply_curve_shaper", return_value=Step("CS", True, "ok")),
                        patch.object(eng.gpu, "set_powerd", return_value=Step("G", True, "ok")),
                        patch.object(eng.gpu, "set_ctgp", return_value=Step("X", True, "ok")),
                        patch.object(eng.detect, "mux_actual", return_value="direct"),
                        patch.object(eng.detect, "ac_online", return_value=True),
                        patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")),
                        patch.object(eng, "_set_pcie_aspm", return_value=Step("A", True, "ok")),
                        patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")),
                        patch.object(eng, "_set_ksm", return_value=Step("K", True, "ok")),
                        patch.object(eng, "_unlock_gpu", return_value=Step("U", True, "ok")),
                        patch.object(eng.gpu, "set_clock_offsets",
                                     side_effect=lambda c, m: (call_order.append(("offset", c, m)), Step("O", True, "ok"))[1]),
                        patch.object(eng, "_lock_gpu",
                                     side_effect=lambda c, m1, m2: (call_order.append(("lock", c)), Step("L", True, "ok"))[1]),
                        patch.object(eng.gpu, "apply_vf_curve",
                                     side_effect=lambda cfg, cap_mhz=None, reset=False: (call_order.append(("vf", reset)), Step("VF", True, "ok"))[1]),
                    ):
                        stack.enter_context(ctx)
                    res = eng.apply("ai")
                    self.assertTrue(res["ok"])
                    self.assertTrue(eng.state.vf_modified)
                    self.assertEqual(call_order, [("offset", 0, 1500), ("lock", 3150), ("vf", False)])

                    # Verify 200W VBIOS profile parameters stay aligned across game / ai / unlimited
                    g_prof = eng.cfg.profile("game")
                    self.assertEqual(g_prof["ctgp_offset"], 60)
                    self.assertEqual(g_prof["dgpu_core_offset"], 300)
                    self.assertEqual(g_prof["dgpu_core_max"], 3200)
                    a_prof = eng.cfg.profile("ai")
                    self.assertEqual(a_prof["ctgp_offset"], 60)
                    self.assertEqual(a_prof["dgpu_core_max"], 3150)
                    u_prof = eng.cfg.profile("unlimited")
                    self.assertEqual(u_prof["ctgp_offset"], 60)
                    self.assertEqual(u_prof["dgpu_core_offset"], 350)

                    call_order.clear()
                    res2 = eng.apply("office")
                    self.assertTrue(res2["ok"])
                    self.assertFalse(eng.state.vf_modified)
                    self.assertIn(("vf", True), call_order)


class TestUniwillFanCurve(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(ROOT / "etc")

    def test_wmi_fan_pwm_and_auto_no_0741(self) -> None:
        from jlpower.backends import ECBackend

        ec = ECBackend(self.cfg)
        ec._available = True
        calls: list[str] = []

        def fake_acpi(cmd: str) -> int:
            calls.append(cmd)
            if "ECRR 0x0751" in cmd:
                return 0x10
            return 0

        with patch.object(ec, "_acpi", side_effect=fake_acpi):
            st = ec.set_fan_pwm(0, 70)
            self.assertTrue(st.ok)
        # 必须置 0x0751 |= 0x40 (0x50)，绝不能碰 0x0741
        self.assertTrue(any("ECRW 0x0751 0x50" in c for c in calls))
        self.assertFalse(any("0741" in c for c in calls))
        # 0 映射到 1 (tuxedo 防 3 分钟回转规则)，70 -> 0x46
        wmi_calls = [c for c in calls if "WMBC 0 2 b" in c]
        self.assertEqual(len(wmi_calls), 2)
        self.assertTrue(wmi_calls[0].split(" b")[1].startswith("04180100"))
        self.assertTrue(wmi_calls[1].split(" b")[1].startswith("09184600"))

        with patch.object(ec, "read_reg", return_value=(True, 0x50)), \
             patch.object(ec, "write_reg", return_value=Step("EC", True, "ok")) as m_wr:
            st2 = ec.set_fan_pwm_auto()
        self.assertTrue(st2.ok)
        m_wr.assert_called_once_with(0x0751, 0x10)

        with patch.object(ec, "read_reg", return_value=(True, 0x50)):
            cm = ec.current_mode()
        self.assertEqual(cm["base"], 0x10)
        self.assertTrue(cm["full_fan"])
        self.assertEqual(cm["label"], "内部1")

    def test_fan_curve_hysteresis_slew_ramp_guard_and_key_yield(self) -> None:
        from jlpower.fan_curve import FanCurveController, interpolate_pwm

        pts = [[48, 0], [56, 42], [76, 100], [90, 200]]
        self.assertEqual(interpolate_pwm(40.0, pts), 0)
        self.assertEqual(interpolate_pwm(66.0, pts), 71)
        self.assertEqual(interpolate_pwm(95.0, pts), 200)

        ctl = FanCurveController(self.cfg)
        writes: list[tuple[int, int]] = []
        hw_pwm = {"pwm_cpu": 0, "pwm_gpu": 0}
        ec_mode = {"value": 0x50}

        fake_ec = type("EC", (), {
            "available": True,
            "BIT_FULL_FAN": 0x40,
            "current_mode": lambda _self: dict(ec_mode),
            "read_fan_pwm": lambda _self: dict(hw_pwm),
            "set_fan_pwm": lambda _self, c, g=None, force_rearm=False: (
                writes.append((c, c if g is None else g)),
                Step("EC.fan_pwm", True, "ok"),
            )[1],
            "set_fan_pwm_auto": lambda _self: Step("EC.fan_pwm=auto", True, "ok"),
        })()

        # 1) <48C: quiet 曲线初始停转
        st = ctl.start_curve("curve:quiet", 45.0, 0.0, fake_ec, now=100.0)
        self.assertTrue(st.ok)
        self.assertEqual(writes[-1], (0, 0))

        # 2) 50C 未跨过 48+4=52C 滞回门限：仍保持停转，并触发 EC 200 回刷纠偏
        hw_pwm["pwm_cpu"] = 200
        res_hyst = ctl.tick(fake_ec, 50.0, 0.0, now=101.0)
        self.assertTrue(res_hyst["wrote"])
        self.assertEqual((res_hyst["cpu"], res_hyst["gpu"]), (0, 0))

        # 3) 54C 跨过滞回：从 0 直接跳过失速区启动到 spinup_kick=60
        hw_pwm["pwm_cpu"], hw_pwm["pwm_gpu"] = 0, 0
        res_spin = ctl.tick(fake_ec, 54.0, 0.0, now=102.0)
        self.assertEqual(res_spin["cpu"], 60)

        # 4) CPU 93C 临界保护直接拉满 200；GPU 从 0 跳到 70C（quiet 插值 78 >= kick 60）直接起转到 78
        res_crit = ctl.tick(fake_ec, 93.0, 70.0, now=103.5)
        self.assertEqual((res_crit["cpu"], res_crit["gpu"]), (200, 78))

        # 5) 用户按物理键清掉 0x40：控制器自动交还控制权
        ec_mode["value"] = 0x30
        res_yield = ctl.tick(fake_ec, 70.0, 60.0, now=105.0)
        self.assertFalse(res_yield["active"])
        self.assertTrue(res_yield["yielded"])
        self.assertEqual(ctl.mode, "auto")

    def test_daemon_fan_curve_d3cold_and_quit_cleanup(self) -> None:
        from jlpower.backends import GpuBackend

        d = Daemon(str(ROOT / "etc"))
        with patch.object(type(d.engine.ec), "available", new=True), \
             patch.object(GpuBackend, "power_state", return_value="D3cold"), \
             patch.object(d.engine.ec, "read_reg", side_effect=AssertionError("D3cold 不应读 GPU 温度")) as _, \
             patch.object(d.engine.detect, "thermals", return_value={"cpu_Tctl": 58.0}), \
             patch.object(d.engine.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")), \
             patch.object(d.engine.ec, "set_fan_pwm", return_value=Step("PWM", True, "ok")) as m_pwm:
            res = json.loads(d.SetFan("curve:cool"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["fan_mode"], "curve")
            m_pwm.assert_called()

            # 固定 PWM 50% -> 100/200
            res_pct = json.loads(d.SetFan("50%"))
            self.assertTrue(res_pct["ok"])
            self.assertEqual(res_pct["fan_manual"]["target_cpu"], 100)

        with patch.object(type(d.engine.ec), "available", new=True), \
             patch.object(d.engine.ec, "set_fan_pwm_auto", return_value=Step("A", True, "ok")) as m_auto, \
             patch.object(d.loop, "quit"):
            d._quit()
            m_auto.assert_called_once()


class TestOpenRevoFeatures(unittest.TestCase):
    def test_ec_blast_shield_and_ramfan1p5(self) -> None:
        from jlpower.backends import ECBackend
        from jlpower.fan_curve import build_ramfan1p5_entries

        ec = ECBackend(load_config(str(ROOT / "etc")))
        st_0f5f = ec.write_reg(0x0F5F, 0)
        self.assertFalse(st_0f5f.ok)
        self.assertIn("防爆盾", st_0f5f.detail)
        st_0741 = ec.write_reg(0x0741, 0x01)
        self.assertFalse(st_0741.ok)
        st_bat = ec.write_reg(0x07B9, 105)
        self.assertFalse(st_bat.ok)
        st_oob = ec.write_reg(0x1000, 1)
        self.assertFalse(st_oob.ok)

        entries = build_ramfan1p5_entries([(40, 0), (80, 160)], [(40, 0), (80, 170)])
        ctrl_vals = [v for a, v in entries if a == 0x0F5F]
        self.assertEqual(len(ctrl_vals), 1)
        self.assertGreaterEqual(ctrl_vals[0], 0xA0)

    def test_cpu_tdc_coper_and_kbd_backlight(self) -> None:
        from jlpower.backends import CpuBackend, KbdBackend

        cpu = CpuBackend(load_config(str(ROOT / "etc")))
        with patch("jlpower.backends.shutil.which", return_value="/usr/bin/ryzenadj"), \
             patch("jlpower.backends.subprocess.run") as m_run:
            m_run.return_value = subprocess.CompletedProcess([], 0, "ok", "")
            st_ppt = cpu.apply_ppt({"stapm": 42, "fast": 52, "slow": 48, "tctl": 85, "tdc": 75})
            self.assertTrue(st_ppt.ok)
            cmd_ppt = m_run.call_args[0][0]
            self.assertIn("--vrm-current=75000", cmd_ppt)

            st_co = cpu.apply_co({0: -25, 2: -20})
            self.assertTrue(st_co.ok)
            cmd_co = m_run.call_args[0][0]
            self.assertIn(f"--set-coper={(-25) & 0xFFFFF}", cmd_co)
            self.assertIn(f"--set-coper={(2 << 20) | ((-20) & 0xFFFFF)}", cmd_co)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "max_brightness").write_text("4\n", encoding="utf-8")
            (p / "brightness").write_text("0\n", encoding="utf-8")
            (p / "multi_intensity").write_text("0 50 50\n", encoding="utf-8")
            with patch.object(KbdBackend, "KBD_DIR", str(p)):
                st_kbd = KbdBackend.set_backlight(3, [10, 20, 30])
                self.assertTrue(st_kbd.ok)
                self.assertEqual((p / "brightness").read_text(encoding="utf-8").strip(), "3")
                self.assertEqual((p / "multi_intensity").read_text(encoding="utf-8").strip(), "10 20 30")
                (p / "multi_max_intensity").write_text("50 50 50\n", encoding="utf-8")
                st_scaled = KbdBackend.set_backlight(None, [255, 128, 0])
                self.assertTrue(st_scaled.ok)
                self.assertEqual((p / "multi_intensity").read_text(encoding="utf-8").strip(), "50 25 0")

    def test_daemon_proc_watcher_auto_switch(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        d.cfg.main.setdefault("watcher", {})["enabled"] = True
        d.cfg.main["watcher"]["game_procs"] = ["GameThread"]
        d.engine.state.auto = True
        d.engine.state.profile = "office"

        with patch.object(d.engine.detect, "ac_online", return_value=True), \
             patch.object(Daemon, "_scan_proc_comms", return_value={"gamethread", "bash"}), \
             patch.object(d.engine, "apply", return_value={"ok": True, "profile": "game"}) as m_apply, \
             patch.object(d, "_maybe_mux"), patch.object(d, "_publish"):
            def _fake_apply(name):
                d.engine.state.profile = name
                return {"ok": True, "profile": name}
            m_apply.side_effect = _fake_apply
            d._poll_proc_watcher()
            m_apply.assert_called_once_with("game")
            self.assertEqual(d._proc_prev_profile, "office")

        with patch.object(d.engine.detect, "ac_online", return_value=True), \
             patch.object(Daemon, "_scan_proc_comms", return_value={"bash"}), \
             patch.object(d.engine, "apply", return_value={"ok": True, "profile": "office"}) as m_apply2, \
             patch.object(d, "_maybe_mux"), patch.object(d, "_publish"):
            d._poll_proc_watcher()
            m_apply2.assert_called_once_with("office")
            self.assertIsNone(d._proc_prev_profile)

    def test_amd_smu_curve_shaper_encoding_and_parse(self) -> None:
        from jlpower.amd_smu import SmnMailbox, encode_curve_shaper_arg, parse_curve_shaper_cfg

        arg = encode_curve_shaper_arg(1, low=-10, med=-5, high=0, enable=True)
        self.assertEqual(arg & 0x7F, 1)
        self.assertEqual((arg >> 7) & 1, 1)
        self.assertEqual((arg >> 8) & 0xFF, (-10) & 0xFF)
        self.assertEqual((arg >> 16) & 0xFF, (-5) & 0xFF)
        self.assertEqual((arg >> 24) & 0xFF, 0)

        items = parse_curve_shaper_cfg({"min": -10, "med": [-5, -5, 0], "high": {"low": 0, "med": 0, "high": 5}})
        self.assertEqual(items, [(0, -10, -10, -10), (2, -5, -5, 0), (3, 0, 0, 5)])

        mb = SmnMailbox()
        with patch.object(mb, "send_rsmu", return_value=(1, 0)) as m_send:
            ok, _ = mb.apply_curve_shaper({"low": -10})
            self.assertTrue(ok)
            m_send.assert_called_once()

    def test_water_preset_fan_curve(self) -> None:
        from jlpower.fan_curve import PRESET_CURVES, interpolate_pwm

        pts = PRESET_CURVES["water"]
        self.assertEqual(interpolate_pwm(50, pts), 0)
        self.assertEqual(interpolate_pwm(60, pts), 0)
        self.assertGreaterEqual(interpolate_pwm(68, pts), 40)
        self.assertEqual(interpolate_pwm(90, pts), 200)

    def test_completions_and_cli_help_sync(self) -> None:
        import importlib.util
        import subprocess

        gen_path = ROOT / "completions" / "generate.py"
        spec = importlib.util.spec_from_file_location("jl_comp_gen", gen_path)
        self.assertIsNotNone(spec)
        comp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(comp)

        for tok in ("kbd", "battery-limit", "switch", "smu", "dorm", "dorm_game", "unlimited"):
            self.assertIn(tok, comp.SPEC["jlpower"]["subs"])
        self.assertIn("water", comp.SPEC["jlpower"]["subs"]["fan"]["args"])
        for cmd in ("jlpower-vf", "jlpower-acpi-patch", "jlpower-gui"):
            self.assertIn(cmd, comp.SPEC)

        for name, cmd_spec in comp.SPEC.items():
            self.assertEqual((ROOT / "completions" / "fish" / f"{name}.fish").read_text(encoding="utf-8"),
                             comp.gen_fish(name, cmd_spec))
            self.assertEqual((ROOT / "completions" / "bash" / name).read_text(encoding="utf-8"),
                             comp.gen_bash(name, cmd_spec))
            self.assertEqual((ROOT / "completions" / "zsh" / f"_{name}").read_text(encoding="utf-8"),
                             comp.gen_zsh(name, cmd_spec))

        fan_help = subprocess.check_output(
            [sys.executable, str(ROOT / "bin" / "jlpower"), "fan", "--help"],
            text=True,
        )
        self.assertIn("water", fan_help)
        self.assertIn("0..100%", fan_help)
        self.assertNotIn("0..100%%", fan_help)

    def test_pmtable_backend_parse_and_meta(self) -> None:
        import struct
        import tempfile
        from jlpower.amd_smu import PmTableBackend, SmnMailbox

        buf = bytearray(0x994)
        struct.pack_into("<f", buf, 0x0000, 75.0)
        struct.pack_into("<f", buf, 0x0004, 55.4)
        struct.pack_into("<f", buf, 0x0008, 85.0)
        struct.pack_into("<f", buf, 0x000C, 32.5)
        struct.pack_into("<f", buf, 0x0010, 75.0)
        struct.pack_into("<f", buf, 0x0020, 80.0)
        struct.pack_into("<f", buf, 0x0024, 76.25)
        struct.pack_into("<f", buf, 0x0028, 95.0)
        struct.pack_into("<f", buf, 0x002C, 67.25)
        struct.pack_into("<f", buf, 0x0048, 1.36)
        struct.pack_into("<f", buf, 0x004C, 1.05)
        struct.pack_into("<f", buf, 0x0050, 18.4)
        struct.pack_into("<f", buf, 0x0054, 5.2)
        struct.pack_into("<f", buf, 0x0058, 6.1)
        struct.pack_into("<f", buf, 0x005C, 1.9)
        struct.pack_into("<f", buf, 0x00FC, 110.0)
        struct.pack_into("<f", buf, 0x0100, 60.25)
        struct.pack_into("<f", buf, 0x04B4, 3.75)
        struct.pack_into("<f", buf, 0x04F4, 1.18)
        struct.pack_into("<f", buf, 0x0534, 66.5)
        struct.pack_into("<f", buf, 0x0574, 4.95)
        struct.pack_into("<f", buf, 0x05F4, 88.2)
        struct.pack_into("<f", buf, 0x0634, 11.8)
        struct.pack_into("<f", buf, 0x094C, 66.0)
        struct.pack_into("<f", buf, 0x0950, 48.0)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "smu_version").write_text("4.98.26.0\n", encoding="utf-8")
            (p / "pm_table_version").write_text("0x00621202\n", encoding="utf-8")
            (p / "pm_table_size").write_text("2452\n", encoding="utf-8")
            (p / "min_interval_ms").write_text("250\n", encoding="utf-8")
            (p / "pm_table").write_bytes(bytes(buf))

            snap = PmTableBackend.read_snapshot(str(p))
            self.assertIsNotNone(snap)
            self.assertTrue(snap["supported"])
            self.assertEqual(snap["stapm_limit_w"], 75.0)
            self.assertEqual(snap["stapm_w"], 55.4)
            self.assertEqual(snap["ppt_slow_limit_w"], 75.0)
            self.assertEqual(snap["pkg_w"], 32.5)
            self.assertEqual(snap["vdd_tdc_limit_a"], 80.0)
            self.assertEqual(snap["vdd_edc_limit_a"], 110.0)
            self.assertEqual(snap["vddcr_soc_w"], 5.2)
            self.assertEqual(snap["vcore_avg_v"], 1.05)
            self.assertEqual(len(snap["cores"]), 16)
            self.assertEqual(snap["cores"][0]["temp_c"], 66.5)
            self.assertEqual(snap["cores"][0]["freq_ghz"], 4.95)

            summary = PmTableBackend.read_summary(str(p))
            self.assertTrue(summary["available"])
            self.assertEqual(summary["stapm_limit_w"], 75.0)
            self.assertEqual(summary["vdd_tdc_limit_a"], 80.0)
            self.assertEqual(summary["vdd_edc_limit_a"], 110.0)
            self.assertEqual(summary["tccd1_c"], 66.0)
            self.assertNotIn("cores", summary)

            # 未知或缺失表版本保护
            (p / "pm_table_version").write_text("0x00629999\n", encoding="utf-8")
            bad_snap = PmTableBackend.read_snapshot(str(p))
            self.assertFalse(bad_snap["supported"])
            self.assertFalse(PmTableBackend.read_summary(str(p))["available"])

            (p / "pm_table_version").unlink()
            missing_ver_snap = PmTableBackend.read_snapshot(str(p))
            self.assertFalse(missing_ver_snap["supported"])

            # smn_transaction 暂停/恢复 paused 开关校验
            from jlpower.amd_smu import smn_transaction
            lk_path = p / "smn.lock"
            pause_path = p / "paused"
            pause_path.write_text("0\n", encoding="utf-8")
            with smn_transaction(str(lk_path), str(pause_path)):
                self.assertEqual(pause_path.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(pause_path.read_text(encoding="utf-8").strip(), "0")

        # send_rsmu 多参数兼容校验
        mb = SmnMailbox()
        with patch.object(mb, "send_rsmu_full", return_value=(1, [0x1ed80000, 0x4, 0, 0, 0, 0])) as m_full:
            rsp, out0 = mb.send_rsmu(0x04, 1, 1)
            self.assertEqual((rsp, out0), (1, 0x1ed80000))
            m_full.assert_called_once_with(0x04, 1, 1)

    def test_wall_power_estimator_and_two_point_calibration(self) -> None:
        from jlpower.core import (
            calibrate_wall_power,
            estimate_ac_wall_w,
            read_wall_power_params,
        )

        # 基于墙插 140W(芯片90W) 与 330W(芯片250W) 两点标定
        oh, eff = calibrate_wall_power(90.0, 140.0, 250.0, 330.0)
        self.assertAlmostEqual(eff, 0.842, places=3)
        self.assertAlmostEqual(oh, 27.88, places=1)
        self.assertAlmostEqual(
            estimate_ac_wall_w(90.0, overhead_w=oh, ac_efficiency=eff), 140.0, delta=0.2
        )
        self.assertAlmostEqual(
            estimate_ac_wall_w(250.0, overhead_w=oh, ac_efficiency=eff), 330.0, delta=0.3
        )
        # 电池充电功耗应一并计入墙插功耗并折算效率
        self.assertGreater(
            estimate_ac_wall_w(90.0, charge_w=30.0, overhead_w=28.0, ac_efficiency=0.842),
            estimate_ac_wall_w(90.0, charge_w=0.0, overhead_w=28.0, ac_efficiency=0.842) + 33.0,
        )
        # 效率边界保护与配置读取
        self.assertEqual(estimate_ac_wall_w(100.0, overhead_w=0.0, ac_efficiency=0.1), 200.0)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "jlpower.toml"
            p.write_text("[general]\nplatform_overhead_w = 24.5\nac_efficiency = 0.86\n", encoding="utf-8")
            self.assertEqual(read_wall_power_params(toml_path=p), (24.5, 0.86))

    def test_thermal_guard_profile_override_and_tctl_margin(self) -> None:
        d = Daemon(str(ROOT / "etc"))
        d.engine.state.profile = "unlimited"
        # unlimited sets thermal_limit_c = 102 and cpu_ppt.tctl = 95, so 95.5C overshoot must NOT trigger silent
        with patch.object(d.engine.detect, "thermals", return_value={"cpu_Tctl": 95.5}), \
             patch.object(d.engine, "apply") as m_apply:
            for _ in range(4):
                d._poll_thermal()
        m_apply.assert_not_called()

        # Explicit thermal_guard = false on a profile skips thermal protection completely
        d.engine.cfg.profiles["unlimited"]["thermal_guard"] = False
        with patch.object(d.engine.detect, "thermals", return_value={"cpu_Tctl": 105.0}), \
             patch.object(d.engine, "apply") as m_apply2:
            for _ in range(4):
                d._poll_thermal()
        m_apply2.assert_not_called()

        # Without explicit thermal_limit_c, cpu_ppt.tctl + 5 protects against PID overshoot
        d.engine.cfg.profiles["custom_test"] = {"cpu_ppt": {"tctl": 95}}
        d.engine.state.profile = "custom_test"
        with patch.object(d.engine.detect, "thermals", return_value={"cpu_Tctl": 96.0}), \
             patch.object(d.engine, "apply") as m_apply3:
            for _ in range(4):
                d._poll_thermal()
        m_apply3.assert_not_called()

    def test_gpu_power_limit_d3cold_and_engine_roundtrip(self) -> None:
        from jlpower.backends import GpuBackend

        with patch.object(GpuBackend, "power_state", return_value="D3cold"):
            st_d3 = GpuBackend.set_power_limit(150)
            self.assertTrue(st_d3.ok and st_d3.skipped)

        with patch.object(GpuBackend, "power_state", return_value="D0"), \
             patch("jlpower.backends.shutil.which", return_value="/usr/bin/nvidia-smi"), \
             patch("jlpower.backends.subprocess.run") as m_run:
            m_run.side_effect = [
                subprocess.CompletedProcess([], 0, "5.00, 200.00, 125.00\n", ""),
                subprocess.CompletedProcess([], 0, "Power limit set\n", ""),
            ]
            st_pl = GpuBackend.set_power_limit(250)
            self.assertTrue(st_pl.ok and not st_pl.skipped)
            self.assertIn("200 W（已夹紧）", st_pl.detail)
            self.assertEqual(m_run.call_args_list[1][0][0], ["/usr/bin/nvidia-smi", "-pl", "200"])

            m_run.side_effect = [
                subprocess.CompletedProcess([], 0, "5.00, 200.00, 125.00\n", ""),
                subprocess.CompletedProcess([], 1, "", "Changing power management limit is not supported"),
            ]
            st_unsup = GpuBackend.set_power_limit(150)
            self.assertTrue(st_unsup.ok and st_unsup.skipped)

        import contextlib
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "JLPOWER_RUN": str(Path(tmp) / "run"),
            "JLPOWER_STATE": str(Path(tmp) / "state"),
        }):
            eng = Engine(load_config(str(ROOT / "etc")))
            eng.cfg.profiles["dual_test"] = {
                "label": "双烤测试",
                "dgpu_powerd": False,
                "dgpu_power_limit": 150,
                "mux": "direct",
            }
            with contextlib.ExitStack() as stack:
                m_pl = stack.enter_context(
                    patch.object(eng.gpu, "set_power_limit", return_value=Step("PL", True, "150 W"))
                )
                for ctx in (
                    patch.object(eng.detect, "mux_actual", return_value="direct"),
                    patch.object(eng.detect, "ac_online", return_value=True),
                    patch.object(eng.ec, "set_quiet_boost", return_value=Step("Q", True, "ok")),
                    patch.object(eng.ec, "set_perf_mode", return_value=Step("P", True, "ok")),
                    patch.object(eng.cpu, "set_online_cores", return_value=Step("OC", True, "ok")),
                    patch.object(eng.cpu, "set_epp", return_value=Step("E", True, "ok")),
                    patch.object(eng.cpu, "set_boost", return_value=Step("B", True, "ok")),
                    patch.object(eng.cpu, "set_max_mhz", return_value=Step("M", True, "ok")),
                    patch.object(eng.cpu, "apply_ppt", return_value=Step("T", True, "ok")),
                    patch.object(eng.cpu, "apply_co", return_value=Step("C", True, "ok")),
                    patch.object(eng.cpu, "apply_curve_shaper", return_value=Step("CS", True, "ok")),
                    patch.object(eng.gpu, "set_powerd", return_value=Step("P", True, "ok")),
                    patch.object(eng.gpu, "set_ctgp", return_value=Step("X", True, "ok")),
                    patch.object(eng.gpu, "set_clock_offsets", return_value=Step("O", True, "ok")),
                    patch.object(eng, "_unlock_gpu", return_value=Step("U", True, "ok")),
                    patch.object(eng, "_set_igpu_dpm", return_value=Step("I", True, "ok")),
                    patch.object(eng, "_set_panel_power_savings", return_value=Step("A", True, "ok")),
                    patch.object(eng, "_set_pcie_aspm", return_value=Step("ASPM", True, "ok")),
                    patch.object(eng, "_set_wifi_power_save", return_value=Step("W", True, "ok")),
                    patch.object(eng, "_set_vm_tuning", return_value=Step("V", True, "ok")),
                    patch.object(eng, "_set_ksm", return_value=Step("K", True, "ok")),
                ):
                    stack.enter_context(ctx)
                res = eng.apply("dual_test")
                self.assertTrue(res["ok"])
                self.assertTrue(eng.state.pl_modified)
                m_pl.assert_called_once_with(150)

                res2 = eng.apply("office")
                self.assertTrue(res2["ok"])
                self.assertFalse(eng.state.pl_modified)
                self.assertEqual(m_pl.call_args_list[-1][0][0], None)

    def test_ec_gpu_fan_rpm_uses_046c_046d_big_endian(self) -> None:
        from jlpower.backends import ECBackend

        cfg = load_config(str(ROOT / "etc"))
        ec = ECBackend(cfg)
        ec_regs = {
            0x0464: 0x0C, 0x0465: 0xAF,  # 3247 RPM (big-endian)
            0x046C: 0x0C, 0x046D: 0xDB,  # 3291 RPM (big-endian)
            0x075B: 0x6E, 0x075C: 0x6E,
        }
        with patch.object(ec, "read_reg", side_effect=lambda reg: (reg in ec_regs, ec_regs.get(reg))):
            fan = ec.fan_level()
        self.assertEqual(fan["cpu"], 3247)
        self.assertEqual(fan["gpu"], 3291)

        mod = TestTopPower._load_top_mod()
        mod._SLOW_CACHE.update({"t": -1.0, "ec_t": -1.0})
        top_regs = {**ec_regs, 0x0751: 0x30}
        with patch.object(mod.os, "geteuid", return_value=0), \
             patch.object(mod.time, "time", return_value=100.0), \
             patch.object(mod, "num", return_value=None), \
             patch.object(mod, "_read_amd_msr_cores", return_value=None), \
             patch.object(mod, "_phys_core_cpus", return_value=[0]), \
             patch.object(mod, "hwmon", return_value=None), \
             patch.object(mod, "ec_read", side_effect=lambda reg: top_regs.get(reg)), \
             patch.object(mod._NVML, "read", return_value={"throttle": "D3cold"}), \
             patch.object(mod, "rd", return_value=""):
            res = mod.collect(continuous=False, include_msr=False, include_slow=False, include_ec_levels=True)
        self.assertEqual(res["fan"]["rpm"], 3247)
        self.assertEqual(res["fan"]["rpm_gpu"], 3291)


class TestEcAdvancedFeatures(unittest.TestCase):
    def _make_ec(self) -> ECBackend:
        cfg = Config({"ec": {"enabled": True}}, {})
        ec = ECBackend(cfg)
        ec._available = True
        return ec

    def test_read_dc_power(self):
        ec = self._make_ec()
        regs = {0x0700: 0x00, 0x0701: 0x66, 0x0702: 0x00, 0x0703: 0x5C, 0x0448: 200, 0x0449: 47}
        with patch.object(ec, "wmi_read_reg", side_effect=lambda a: (True, regs[a])):
            res = ec.read_dc_power()
        self.assertTrue(res["available"])
        self.assertEqual(res["dc_in_w"], 102)
        self.assertEqual(res["sys_w"], 92)
        self.assertEqual(res["adapter_v"], 20.0)
        self.assertEqual(res["adapter_a"], 4.7)

    def test_ec_unlock_bitmasks_never_touch_0741(self):
        ec = self._make_ec()
        mem = {0x09EE: 0x04}  # preserve bit2
        writes = []

        def fake_read(a):
            return True, mem.get(a, 0)

        def fake_write(a, v):
            writes.append((a, v))
            mem[a] = v
            return Step(f"0x{a:04X}", True, "ok")

        with patch.object(ec, "wmi_read_reg", side_effect=fake_read), \
             patch.object(ec, "wmi_write_reg", side_effect=fake_write):
            st1 = ec.set_ec_unlock(True, False)
            self.assertTrue(st1.ok)
            self.assertEqual(mem[0x09EE], 0x24)
            st2 = ec.set_ec_unlock(True, True)
            self.assertTrue(st2.ok)
            self.assertEqual(mem[0x09EE], 0x25)
            st3 = ec.set_ec_unlock(False, False)
            self.assertTrue(st3.ok)
            self.assertEqual(mem[0x09EE], 0x04)
        self.assertTrue(all(a == 0x09EE for a, _ in writes))

    def test_gpu_ec_offset_and_kbd_ec_fallback(self):
        ec = self._make_ec()
        mem = {0x0743: 0x07, 0x0767: 0x00, 0x078C: 0x00}

        def fake_read(a):
            return True, mem.get(a, 0)

        def fake_write(a, v):
            mem[a] = v
            return Step(f"0x{a:04X}", True, "ok")

        with patch.object(ec, "wmi_read_reg", side_effect=fake_read), \
             patch.object(ec, "wmi_write_reg", side_effect=fake_write):
            st_g = ec.set_gpu_ec_offset(ctgp=60, db=30)
            self.assertTrue(st_g.ok)
            self.assertEqual(mem[0x0744], 60)
            self.assertEqual(mem[0x0746], 30)

            st_k = ec.set_kbd_ec(brightness=3, rgb=[255, 0, 128])
            self.assertTrue(st_k.ok)
            self.assertEqual(mem[0x0769], 50)
            self.assertEqual(mem[0x076A], 0)
            self.assertEqual(mem[0x076B], 25)
            self.assertEqual(mem[0x0767] & 0x20, 0x20)
            self.assertEqual((mem[0x078C] >> 5) & 0x07, 3)

    def test_top_read_hud_power(self):
        mod = TestTopPower._load_top_mod()
        with patch.object(mod.os, "stat") as m_stat, \
             patch.object(mod.time, "time", return_value=100.0), \
             patch.object(mod, "rd", return_value="DC_IN=102 SYS=92 V=20.0 A=4.7\n"):
            m_stat.return_value.st_mtime = 99.0
            res = mod._read_hud_power()
        self.assertEqual(res, {"dc_in_w": 102, "sys_w": 92, "adapter_v": 20.0, "adapter_a": 4.7})

    def test_ec_adapter_limit_status_and_set(self):
        ec = self._make_ec()
        mem = {
            0x049F: 0x42,  # hw_case = 8 (280W)
            0x0DFF: 0xA5,
            0x0D42: 0x08,
            0x08B8: 0x28,
            0x083A: 0x00,
            0x083B: 0x08,
            0x0741: 0x04,
            0x09EE: 0x20,
        }
        writes: list[tuple[int, int]] = []

        def fake_read(a):
            return True, mem.get(a, 0)

        def fake_write(a, v):
            writes.append((a, v))
            mem[a] = v
            if a == 0x0D42:
                if v == 0x00:
                    mem[0x08B8], mem[0x083B] = 0x33, 0x0A
                elif v == 0x0B:
                    mem[0x08B8], mem[0x083B] = 0x42, 0x0D
                else:
                    mem[0x08B8], mem[0x083B] = 0x28, 0x08
            return Step(f"0x{a:04X}", True, "ok")

        with patch.object(ec, "wmi_read_reg", side_effect=fake_read), \
             patch.object(ec, "wmi_write_reg", side_effect=fake_write):
            st0 = ec.adapter_limit_status()
            self.assertEqual(st0["watt_w"], 280)
            self.assertEqual(st0["input_current_hex"], "0x0800")
            self.assertFalse(st0["is_overridden"])

            r330 = ec.set_adapter_limit("330")
            self.assertTrue(r330.ok)
            st1 = ec.adapter_limit_status()
            self.assertEqual(st1["tier"], "330")
            self.assertEqual(st1["watt_w"], 330)
            self.assertEqual(st1["input_current_hex"], "0x0A00")
            self.assertTrue(st1["is_overridden"])

            r420 = ec.set_adapter_limit("420")
            self.assertTrue(r420.ok)
            st2 = ec.adapter_limit_status()
            self.assertEqual(st2["tier"], "420")
            self.assertEqual(st2["watt_w"], 420)
            self.assertEqual(st2["input_current_hex"], "0x0D00")

            rauto = ec.set_adapter_limit("auto")
            self.assertTrue(rauto.ok)
            self.assertEqual(mem[0x0D42], 0x08)
            self.assertEqual(ec.adapter_limit_status()["input_current_hex"], "0x0800")
            self.assertFalse(any(a == 0x0741 for a, _ in writes))


if __name__ == "__main__":
    unittest.main()
