"""蛟龙16 Pro 外置 4 线涡轮散热器 25 kHz PWM 控制器 (MicroPython 版本)
兼容: ESP32 / ESP32-S3 / ESP32-C3 / Raspberry Pi Pico (RP2040)
保存为开发板上的 main.py 即可开机自启。
"""

import sys
import time
import select
from machine import Pin, PWM

PIN_PWM = 4               # PWM 输出引脚 (RP2040 Pico 可改为 2)
PWM_INVERTED = True       # 若经过 S8050 / 2N7002 反相开漏驱动蓝线设 True；直连设 False
FALLBACK_PWM = 45         # 脱离电脑后自动回落的静音压风占空比 (%)
SERIAL_TIMEOUT_MS = 10000

pwm = PWM(Pin(PIN_PWM), freq=25000)
current_pwm = FALLBACK_PWM
serial_active = False
last_cmd_ms = time.ticks_ms()


def set_pwm(pct: int) -> None:
    global current_pwm
    pct = max(0, min(100, int(pct)))
    current_pwm = pct
    out_pct = (100 - pct) if PWM_INVERTED else pct
    if hasattr(pwm, "duty_u16"):
        pwm.duty_u16(int(out_pct * 65535 // 100))
    else:
        pwm.duty(int(out_pct * 1023 // 100))


set_pwm(FALLBACK_PWM)
poll = select.poll()
poll.register(sys.stdin, select.POLLIN)
last_stat_ms = time.ticks_ms()
buf = ""

while True:
    while poll.poll(0):
        ch = sys.stdin.read(1)
        if not ch:
            break
        if ch == "\r":
            continue
        if ch == "\n":
            s = buf.strip()
            buf = ""
            if s.startswith("PWM"):
                try:
                    set_pwm(int(s[3:].strip()))
                    serial_active = True
                    last_cmd_ms = time.ticks_ms()
                except ValueError:
                    pass
            elif s == "PING":
                serial_active = True
                last_cmd_ms = time.ticks_ms()
        elif len(buf) < 48:
            buf += ch

    now = time.ticks_ms()
    if serial_active and time.ticks_diff(now, last_cmd_ms) > SERIAL_TIMEOUT_MS:
        serial_active = False
        set_pwm(FALLBACK_PWM)

    if time.ticks_diff(now, last_stat_ms) >= 1000:
        last_stat_ms = now
        print(f"STAT pwm={current_pwm} mode={'serial' if serial_active else 'fallback'}")
    time.sleep_ms(20)
