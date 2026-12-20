import importlib.util
import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BRIDGE_PATH = Path(__file__).resolve().parent.parent / "tools" / "cooler-pwm-bridge" / "jlpower_cooler_bridge.py"
SPEC = importlib.util.spec_from_file_location("jlpower_cooler_bridge", BRIDGE_PATH)
assert SPEC and SPEC.loader
bridge = importlib.util.module_from_spec(SPEC)
sys.modules["jlpower_cooler_bridge"] = bridge
SPEC.loader.exec_module(bridge)


class TestCoolerBridge(unittest.TestCase):
    def test_d3cold_never_calls_nvidia_smi(self):
        with patch.object(bridge, "read_text", return_value="D3cold"), \
             patch.object(bridge.subprocess, "check_output") as mock_sub:
            self.assertIsNone(bridge.read_gpu_temp_safe("game", 4000))
            mock_sub.assert_not_called()

    def test_d0_quiet_zero_fan_skips_nvidia_smi(self):
        with patch.object(bridge, "read_text", return_value="D0"), \
             patch.object(bridge.subprocess, "check_output") as mock_sub:
            self.assertIsNone(bridge.read_gpu_temp_safe("office", 0))
            mock_sub.assert_not_called()

    def test_d0_game_reads_gpu_temp(self):
        with patch.object(bridge, "read_text", return_value="D0"), \
             patch.object(bridge.subprocess, "check_output", return_value="76, 98, 140.5\n"):
            self.assertEqual(bridge.read_gpu_temp_safe("game", 4200), 76.0)
            self.assertEqual(bridge.read_gpu_temp_safe("unlimited", 0), 76.0)

    def test_unlimited_water_and_blower_curves(self):
        pump, fan = bridge.compute_water_targets("unlimited", 82.0, 78.0, 36.0, None, None)
        self.assertEqual(pump, 100)
        self.assertGreaterEqual(fan, 90)
        self.assertGreaterEqual(bridge.compute_target_pwm("unlimited", 78.0, 75.0, 0, 0, None), 100)

    def test_profile_curves_and_ramp_limits(self):
        p_silent = bridge.compute_target_pwm("silent", 75.0, None, 2000, None, None)
        self.assertLessEqual(p_silent, 35)
        p_game = bridge.compute_target_pwm("game", 82.0, 78.0, 4600, 4700, None)
        self.assertGreaterEqual(p_game, 90)
        self.assertEqual(bridge.compute_target_pwm("office", 62.0, None, 2000, None, 33), 33)
        self.assertEqual(bridge.compute_target_pwm("silent", 40.0, None, 0, None, 60), 55)
        self.assertEqual(bridge.compute_target_pwm("game", 88.0, 85.0, 5000, 5000, 20), 35)

    def test_dry_run_once_smoke(self):
        with patch.object(bridge, "read_hud_state", return_value=("game", 4100, 4200)), \
             patch.object(bridge, "read_cpu_temp", return_value=(74.2, Path("/tmp/fake"))), \
             patch.object(bridge, "read_gpu_temp_safe", return_value=71.0):
            rc = bridge.main(["--dry-run", "--once"])
            self.assertEqual(rc, 0)

    def test_crc8_maxim_standard_vector(self):
        self.assertEqual(bridge.crc8_maxim(b"123456789"), 0xA1)

    def test_frame_encode_and_stream_parser(self):
        pkt = bridge.encode_set_output(7, (65, 42, 0xFF, 0xFF), mode=bridge.MODE_HOST_AUTO, ttl_sec=10)
        parser = bridge.FrameParser()
        # Leading garbage + split across two chunks
        noisy = b"\x00\xAA\x12" + pkt[:5]
        self.assertEqual(parser.feed(noisy), [])
        frames = parser.feed(pkt[5:])
        self.assertEqual(len(frames), 1)
        seq, cmd, payload = frames[0]
        self.assertEqual(seq, 7)
        self.assertEqual(cmd, bridge.CMD_SET_OUTPUT)
        self.assertEqual(payload, bytes((0, 10, 65, 42, 0xFF, 0xFF)))

        # Corrupted CRC must be rejected
        bad = bytearray(pkt)
        bad[-1] ^= 0x01
        self.assertEqual(parser.feed(bytes(bad)), [])

        # Single trailing 0xAA chunk must be retained for next chunk's 0x55
        self.assertEqual(parser.feed(pkt[:1]), [])
        frames2 = parser.feed(pkt[1:])
        self.assertEqual(len(frames2), 1)
        self.assertEqual(frames2[0][0], 7)

    def test_frame_parser_keeps_lone_sof_byte(self):
        """0xAA 单独落在一个 chunk 末尾时不能被丢掉，否则该帧永久丢失。"""
        pkt = bridge.encode_set_output(5, (50, 50, 0xFF, 0xFF))
        parser = bridge.FrameParser()
        self.assertEqual(parser.feed(pkt[:1]), [])
        frames = parser.feed(pkt[1:])
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0], 5)
        self.assertEqual(frames[0][1], bridge.CMD_SET_OUTPUT)
        self.assertEqual(frames[0][2], bytes((0, 10, 50, 50, 0xFF, 0xFF)))

    def test_frame_parser_keeps_lone_sof_byte_in_garbage(self):
        pkt = bridge.encode_ping(9)
        parser = bridge.FrameParser()
        self.assertEqual(parser.feed(b"\x00\x12\xAA"), [])
        frames = parser.feed(pkt[1:])
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][1], bridge.CMD_PING_INFO)

    def test_telemetry_decode_roundtrip(self):
        raw = struct.pack(
            "<BBBB4B4Hh",
            bridge.DEV_TYPE_WATER,
            0x3A,
            0,
            bridge.FAULT_CH0_STALL,
            70, 55, 0, 0,
            2450, 1200, bridge.RPM_UNAVAILABLE, bridge.RPM_UNAVAILABLE,
            345,
        )
        tel = bridge.decode_telemetry(raw)
        self.assertEqual(tel.dev_type, bridge.DEV_TYPE_WATER)
        self.assertEqual(tel.dev_id, 0x3A)
        self.assertEqual(tel.water_temp_c, 34.5)
        self.assertEqual(tel.rpm[2], bridge.RPM_UNAVAILABLE)

        raw_no_ntc = struct.pack(
            "<BBBB4B4Hh",
            bridge.DEV_TYPE_BLOWER, 0x11, 0, 0,
            30, 30, 0, 0,
            1500, 1520, bridge.RPM_UNAVAILABLE, bridge.RPM_UNAVAILABLE,
            bridge.TEMP_UNAVAILABLE,
        )
        self.assertIsNone(bridge.decode_telemetry(raw_no_ntc).water_temp_c)

    def test_water_targets_and_coop_blower(self):
        # Water pump must never drop below WATER_PUMP_MIN_DUTY (45%)
        pump, rad = bridge.compute_water_targets("battery", 40.0, None, 25.0, None, None)
        self.assertGreaterEqual(pump, bridge.WATER_PUMP_MIN_DUTY)
        self.assertLessEqual(rad, 25)

        # Hot water ramps pump and radiator fan up
        pump_hot, rad_hot = bridge.compute_water_targets("game", 75.0, 72.0, 41.0, None, None)
        self.assertGreaterEqual(pump_hot, 95)
        self.assertGreaterEqual(rad_hot, 90)

        # Cooperative blower stays gentle when water handles moderate load
        b_quiet = bridge.compute_blower_coop_pwm("game", 65.0, 62.0, 3000, 3000, 32.0, None)
        self.assertLessEqual(b_quiet, 35)
        # Cooperative blower assists when chip or water gets hot
        b_boost = bridge.compute_blower_coop_pwm("game", 85.0, 82.0, 4600, 4600, 39.0, None)
        self.assertGreaterEqual(b_boost, 80)

    def test_water_stall_fault_triggers_silent_once(self):
        node = bridge.NodeState(name="/dev/ttyACM0", transport=MagicMock())
        with patch.object(bridge.subprocess, "Popen"), \
             patch.object(bridge.subprocess, "run") as mock_run:
            bridge.handle_water_fault(node, auto_fallback=True)
            bridge.handle_water_fault(node, auto_fallback=True)
            mock_run.assert_called_once()
            self.assertEqual(mock_run.call_args[0][0], ["jlpower", "silent"])


if __name__ == "__main__":
    unittest.main()
