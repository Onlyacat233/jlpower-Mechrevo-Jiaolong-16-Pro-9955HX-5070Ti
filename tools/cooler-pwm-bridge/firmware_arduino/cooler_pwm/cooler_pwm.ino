// 蛟龙16 Pro 外置 4 线涡轮散热器 25 kHz PWM 控制器固件
// 兼容: ESP32 / ESP32-S3 / ESP32-C3, RP2040 (Pico), STM32, Arduino Nano/Uno
//
// 串口协议 (115200 baud, 行结束 \n):
//   主机 -> 单片机:
//     PWM <0..100>    设置目标占空比 (例: "PWM 65\n")
//     PING            刷新心跳并返回当前状态
//   单片机 -> 主机:
//     STAT pwm=65 rpm=2400 mode=serial
//
// 拔掉 USB / 电脑休眠超时 (>10s 无指令) 后自动切换到:
//   - 若接了 10K 手动电位器 (USE_POT_FALLBACK 1): 读旋钮无级调速
//   - 若没接电位器 (USE_POT_FALLBACK 0): 自动回落到便携甜点转速 FALLBACK_PWM (默认 45%)

#include <Arduino.h>

// ---------------- 用户硬件引脚与极性配置 ----------------
#if defined(ESP32)
  #define PIN_PWM   4       // ESP32 / S3 / C3 任意支持 PWM 引脚
  #define PIN_TACH  5       // 测速输入 (可选, 需 10K 上拉到 3.3V)
  #define PIN_POT   1       // 可选 10K 电位器 ADC 引脚
#elif defined(ARDUINO_ARCH_RP2040)
  #define PIN_PWM   2
  #define PIN_TACH  3
  #define PIN_POT   26
#elif defined(ARDUINO_ARCH_STM32)
  #define PIN_PWM   PA8     // STM32 常用 TIM1_CH1
  #define PIN_TACH  PA9
  #define PIN_POT   PA0
#else
  #define PIN_PWM   9       // AVR (Nano/Uno) Timer1 25kHz 引脚 9
  #define PIN_TACH  2
  #define PIN_POT   A0
#endif

// 若使用 NPN 三极管 (S8050/2N2222) 或 NMOS (2N7002) 反相开漏驱动风扇蓝线，设 1；
// 若直接由 5V 容忍开漏/直连引脚驱动，设 0。
#define PWM_INVERTED      1

// 脱离电脑时是否读取电位器旋钮 (1=读电位器, 0=固定回落 FALLBACK_PWM)
#define USE_POT_FALLBACK  0
#define FALLBACK_PWM      45      // 拔电脑接充电宝外带时的默认静音压风占空比 (%)
#define SERIAL_TIMEOUT_MS 10000UL // 10秒没收到主机心跳则切入离线模式
// --------------------------------------------------------

static volatile uint32_t g_tach_pulses = 0;
static int g_current_pwm = FALLBACK_PWM;
static bool g_serial_active = false;
static uint32_t g_last_cmd_ms = 0;
static uint32_t g_last_stat_ms = 0;
static char g_line_buf[48];
static uint8_t g_line_len = 0;

#if defined(ESP32)
void IRAM_ATTR on_tach_edge() { g_tach_pulses++; }
#else
void on_tach_edge() { g_tach_pulses++; }
#endif

static void pwm_hw_init() {
#if defined(ESP32)
  #if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
    ledcAttach(PIN_PWM, 25000, 8);
  #else
    ledcSetup(0, 25000, 8);
    ledcAttachPin(PIN_PWM, 0);
  #endif
#elif defined(ARDUINO_ARCH_RP2040)
  analogWriteFreq(25000);
  analogWriteRange(255);
  pinMode(PIN_PWM, OUTPUT);
#elif defined(ARDUINO_ARCH_STM32)
  analogWriteFrequency(25000);
  analogWriteResolution(8);
  pinMode(PIN_PWM, OUTPUT);
#else
  // AVR Uno/Nano Timer1 Fast PWM Top=ICR1=320 -> 16MHz / (2*1*320) = 25 kHz on Pin 9 (OC1A)
  pinMode(PIN_PWM, OUTPUT);
  TCCR1A = _BV(COM1A1) | _BV(WGM11);
  TCCR1B = _BV(WGM13) | _BV(CS10);
  ICR1 = 320;
  OCR1A = 0;
#endif
}

static void pwm_hw_write(int pct) {
  if (pct < 0) pct = 0;
  if (pct > 100) pct = 100;
  g_current_pwm = pct;
  int out_pct = PWM_INVERTED ? (100 - pct) : pct;

#if defined(ARDUINO_ARCH_AVR)
  OCR1A = (uint16_t)((uint32_t)out_pct * 320UL / 100UL);
#else
  uint8_t duty = (uint8_t)((uint32_t)out_pct * 255UL / 100UL);
  #if defined(ESP32)
    #if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
      ledcWrite(PIN_PWM, duty);
    #else
      ledcWrite(0, duty);
    #endif
  #else
    analogWrite(PIN_PWM, duty);
  #endif
#endif
}

static void handle_line(const char *line) {
  while (*line == ' ' || *line == '\t') line++;
  if (strncmp(line, "PWM", 3) == 0) {
    int val = atoi(line + 3);
    pwm_hw_write(val);
    g_serial_active = true;
    g_last_cmd_ms = millis();
  } else if (strncmp(line, "PING", 4) == 0) {
    g_serial_active = true;
    g_last_cmd_ms = millis();
  }
}

void setup() {
  Serial.begin(115200);
  pwm_hw_init();
  pwm_hw_write(FALLBACK_PWM);
  pinMode(PIN_TACH, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_TACH), on_tach_edge, FALLING);
  g_last_cmd_ms = millis();
  g_last_stat_ms = millis();
}

void loop() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      g_line_buf[g_line_len] = '\0';
      if (g_line_len > 0) handle_line(g_line_buf);
      g_line_len = 0;
    } else if (g_line_len + 1 < sizeof(g_line_buf)) {
      g_line_buf[g_line_len++] = c;
    }
  }

  uint32_t now = millis();
  if (g_serial_active && (now - g_last_cmd_ms > SERIAL_TIMEOUT_MS)) {
    g_serial_active = false;
  }

  if (!g_serial_active) {
#if USE_POT_FALLBACK
    int raw = analogRead(PIN_POT);
    int max_adc =
      #if defined(ESP32) || defined(ARDUINO_ARCH_STM32)
        4095;
      #else
        1023;
      #endif
    int pct = (int)((long)raw * 100L / max_adc);
    pwm_hw_write(pct);
#else
    if (g_current_pwm != FALLBACK_PWM) {
      pwm_hw_write(FALLBACK_PWM);
    }
#endif
  }

  if (now - g_last_stat_ms >= 1000UL) {
    noInterrupts();
    uint32_t pulses = g_tach_pulses;
    g_tach_pulses = 0;
    interrupts();
    uint32_t dt_ms = now - g_last_stat_ms;
    g_last_stat_ms = now;
    // 标准 4 线风扇每转产生 2 个脉冲 -> RPM = (pulses / 2) * (60000 / dt_ms)
    uint32_t rpm = (dt_ms > 0) ? (pulses * 30000UL / dt_ms) : 0;
    Serial.print("STAT pwm=");
    Serial.print(g_current_pwm);
    Serial.print(" rpm=");
    Serial.print(rpm);
    Serial.print(" mode=");
    Serial.println(g_serial_active ? "serial" : "fallback");
  }
}
