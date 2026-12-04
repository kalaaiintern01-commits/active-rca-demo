/*
 * S4 recorder - raw data from the live 775 rig, streamed to the laptop over USB serial (921600 baud).
 *
 *   ADXL345   3-wire SPI (SCL D25, SDA D26, CS D32; the SDO wire is not used), 3200 Hz, read through its FIFO
 *   Hall      D23, one pulse per turn (count + time of the last pulse)
 *   INA219    I2C 0x40 on D21/D22: supply current and bus voltage
 *   DS18B20   D15: can temperature
 *   BTS7960   R_EN D27, RPWM D13 (20 kHz PWM): the motor, driven on commands from the laptop
 *
 * The laptop cuts the stream into 2 s windows and computes the features, so nothing here does any maths.
 *
 * Packets (little-endian):  AA 55 | type | len16 | payload | sum16(type..payload)
 *   'V'  uint32 first_sample_index, uint8 n, n x (int16 x, y, z)        raw ADXL counts, 3.9 mg per count
 *   'A'  Aux (below), every 50 ms
 *   'T'  text
 * Commands (text lines):  run <duty 0-100>   stop   k (keep-alive: without one for 3 s the motor is stopped)
 *                          st <BIG>|<detail>   status for the OLED (sent by tools/live_node.py)
 *                          pub                 blink the green PUB LED (one telemetry window published)
 *                          led t|a 0|1         blue TEST LED (AI test running) / red ALARM LED (fault diagnosed)
 *
 * OLED (SSD1306, I2C 0x3C, shares the bus with the INA219): drive level, speed, current, temperature, supply,
 * and the status line from the laptop. LEDs light together for 1 s at power-on as a lamp test.
 */
#include <Arduino.h>
#include <Wire.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include "driver/spi_master.h"
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>

constexpr uint8_t PIN_SCK = 25, PIN_SDIO = 26, PIN_CS = 32;
constexpr uint8_t PIN_HALL = 23, PIN_OW = 15, PIN_REN = 27, PIN_RPWM = 13;
constexpr uint8_t LED_PUB = 4, LED_PUB2 = 2, LED_TEST = 16, LED_ALARM = 17;
constexpr int TRIP_MA = 2500;            // supply current that stops the motor (held for 0.25 s)
constexpr uint32_t KEEPALIVE_MS = 3000;

// ------------------------------------------------------------------ packets
static void sendPacket(uint8_t type, const uint8_t *p, uint16_t len) {
  uint8_t h[5] = {0xAA, 0x55, type, (uint8_t)len, (uint8_t)(len >> 8)};
  uint16_t sum = type + h[3] + h[4];
  for (uint16_t i = 0; i < len; i++) sum += p[i];
  Serial.write(h, 5); Serial.write(p, len);
  uint8_t t[2] = {(uint8_t)sum, (uint8_t)(sum >> 8)};
  Serial.write(t, 2);
}
static void say(const char *fmt, ...) {
  char b[160]; va_list ap; va_start(ap, fmt); int n = vsnprintf(b, sizeof b, fmt, ap); va_end(ap);
  sendPacket('T', (const uint8_t *)b, (uint16_t)min(n, (int)sizeof b - 1));
}

// ------------------------------------------------------------------ ADXL345, 3-wire SPI through the IDF driver
static spi_device_handle_t adxl;
static void aw(uint8_t reg, uint8_t v) {
  spi_transaction_t t = {}; t.cmd = reg & 0x3F; t.length = 8; t.flags = SPI_TRANS_USE_TXDATA; t.tx_data[0] = v;
  spi_device_polling_transmit(adxl, &t);
}
static void ar(uint8_t reg, uint8_t *buf, size_t n) {
  spi_transaction_t t = {}; t.cmd = 0x80 | (n > 1 ? 0x40 : 0) | reg; t.rxlength = 8 * n; t.rx_buffer = buf;
  spi_device_polling_transmit(adxl, &t);
}
static bool adxlBegin() {
  spi_bus_config_t bus = {};
  bus.mosi_io_num = PIN_SDIO; bus.miso_io_num = -1; bus.sclk_io_num = PIN_SCK; bus.quadwp_io_num = -1; bus.quadhd_io_num = -1;
  bus.max_transfer_sz = 32;
  spi_device_interface_config_t dev = {};
  dev.command_bits = 8; dev.mode = 3; dev.clock_speed_hz = 4000000; dev.spics_io_num = PIN_CS;
  dev.flags = SPI_DEVICE_3WIRE | SPI_DEVICE_HALFDUPLEX; dev.queue_size = 1;
  if (spi_bus_initialize(HSPI_HOST, &bus, 0) != ESP_OK) return false;
  if (spi_bus_add_device(HSPI_HOST, &dev, &adxl) != ESP_OK) return false;
  aw(0x2D, 0x00);                // standby while it is configured
  aw(0x31, 0x4B);                // 3-wire SPI, full resolution, +/-16 g
  uint8_t id = 0; ar(0x00, &id, 1);
  if (id != 0xE5) return false;
  aw(0x2C, 0x0F);                // 3200 Hz output rate
  aw(0x38, 0x80 | 16);           // FIFO in stream mode
  aw(0x2E, 0x00);                // no interrupt pins used
  aw(0x2D, 0x08);                // measure
  return true;
}

// samples go from the drain task (core 0) to loop() (core 1) through a single-producer single-consumer ring
struct Smp { int16_t x, y, z; };
constexpr uint32_t RING = 8192;                       // 2.5 s of samples
static Smp ring[RING];
static volatile uint32_t wr = 0, rd = 0;              // total samples written / read
static volatile uint32_t fifoOverruns = 0, ringDropped = 0;

static void drainTask(void *) {
  for (;;) {
    uint8_t src = 0, st = 0;
    ar(0x30, &src, 1);                                // INT_SOURCE: bit 0 = the sensor's FIFO overran (samples lost)
    if (src & 0x01) fifoOverruns++;
    ar(0x39, &st, 1);
    uint8_t n = st & 0x3F;
    for (uint8_t i = 0; i < n; i++) {
      uint8_t b[6]; ar(0x32, b, 6);                   // one multi-byte read pops one FIFO entry
      if (wr - rd >= RING) { ringDropped++; continue; }
      Smp &s = ring[wr % RING];
      s.x = (int16_t)(b[1] << 8 | b[0]); s.y = (int16_t)(b[3] << 8 | b[2]); s.z = (int16_t)(b[5] << 8 | b[4]);
      wr = wr + 1;
    }
    if (n < 8) vTaskDelay(1);
  }
}

// ------------------------------------------------------------------ Hall, INA219, DS18B20
// The module's output goes low while the magnet is in front of it. As the magnet arrives or leaves, the output can
// chatter, giving extra falling edges. A falling edge only counts as a new turn if the output had been high (no
// magnet) for at least 1 ms just before it: chatter lasts far less, while the magnet-free part of a turn is several
// ms even at 10 000 rpm. Nothing here depends on the speed, so it cannot lock onto every second pulse.
static volatile uint32_t hallCount = 0, hallLastUs = 0, hallHighSince = 0, hallRejected = 0;
static volatile bool hallWasHigh = false;
constexpr uint32_t HALL_MIN_HIGH_US = 1000;
static void IRAM_ATTR onHall() {
  uint32_t now = micros();
  bool high = (REG_READ(GPIO_IN_REG) >> PIN_HALL) & 1;
  if (high) { if (!hallWasHigh) { hallWasHigh = true; hallHighSince = now; } return; }
  bool clean = hallWasHigh && now - hallHighSince >= HALL_MIN_HIGH_US;
  hallWasHigh = false;
  if (!clean) { hallRejected = hallRejected + 1; return; }
  hallCount = hallCount + 1; hallLastUs = now;
}

static bool inaOk = false;
static bool inaReg(uint8_t reg, int16_t &v) {
  Wire.beginTransmission(0x40); Wire.write(reg);
  if (Wire.endTransmission(false) != 0 || Wire.requestFrom(0x40, 2) != 2) return false;
  uint8_t hi = Wire.read(), lo = Wire.read(); v = (int16_t)(hi << 8 | lo); return true;
}

static OneWire oneWire(PIN_OW);
static DallasTemperature ds(&oneWire);

// ------------------------------------------------------------------ motor
static int dutyNow = 0, dutyTarget = 0;                // percent
static bool tripped = false, timedOut = false;
static uint32_t lastKeepAlive = 0;
static void motorApply() {
  if (dutyNow <= 0) { ledcWrite(0, 0); digitalWrite(PIN_REN, LOW); }
  else { digitalWrite(PIN_REN, HIGH); ledcWrite(0, dutyNow * 255 / 100); }
}
static void motorStop(const char *why) {
  dutyTarget = dutyNow = 0; motorApply();
  if (why) say("motor stopped: %s", why);
}

#pragma pack(push, 1)
struct Aux {
  uint32_t t_ms, sample_idx, hall_count, hall_last_us;
  int16_t cur_ma; uint16_t bus_mv; int16_t temp_c100;
  uint8_t duty, flags;                                 // flags: 1 running, 2 tripped, 4 keep-alive timeout, 8 temperature valid
  uint32_t fifo_overruns, ring_dropped, hall_rejected;
};
#pragma pack(pop)

// ------------------------------------------------------------------ OLED + LEDs
static Adafruit_SSD1306 oled(128, 64, &Wire, -1, 100000UL, 100000UL);   // the library talks at 400 kHz by default; the long jumpers garble that
static bool oledOk = false;

// The jumper wires to this OLED garble long I2C bursts (a garbled data burst is read as commands, one of them
// "display off"), so the panel is set up and refreshed here in short transfers: one command per transfer and
// 16 data bytes per transfer. The library is used only to draw into its frame buffer.
static void oledCmd(uint8_t c) { Wire.beginTransmission(0x3C); Wire.write(0x00); Wire.write(c); Wire.endTransmission(); }
static void oledInit() {
  const uint8_t init[] = {0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40, 0x8D, 0x14, 0x20, 0x00, 0xA1, 0xC8,
                          0xDA, 0x12, 0x81, 0xCF, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6, 0x2E, 0xAF};
  for (uint8_t c : init) oledCmd(c);
}
static void oledFlush() {
  for (uint8_t c : {(uint8_t)0x21, (uint8_t)0, (uint8_t)127, (uint8_t)0x22, (uint8_t)0, (uint8_t)7}) oledCmd(c);
  const uint8_t *buf = oled.getBuffer();
  for (int i = 0; i < 1024; i += 16) {
    Wire.beginTransmission(0x3C); Wire.write(0x40); Wire.write(buf + i, 16); Wire.endTransmission();
  }
}
static char stBig[12] = "STARTING", stDetail[24] = "waiting for laptop";
static bool ledTest = false, ledAlarm = false;
static uint32_t pubBlinkUntil = 0;
static uint32_t rpmShown = 0;

static bool oledHold = false;   // the "oledtest" command owns the screen while it runs
static int oledStatus() { Wire.requestFrom((uint16_t)0x3C, (size_t)1); return Wire.available() ? Wire.read() : -1; }

static void drawOled(uint16_t busMv, int16_t curMa, int16_t tempC100, bool tempValid) {
  if (!oledOk || oledHold) return;
  oled.clearDisplay();
  oled.setTextColor(SSD1306_WHITE);
  oled.setTextSize(1); oled.setCursor(0, 0);
  oled.printf("MOTOR-01 S4  drive%3d%%", dutyNow);
  oled.drawFastHLine(0, 10, 128, SSD1306_WHITE);
  oled.setTextSize(2); oled.setCursor(0, 14); oled.print(stBig);
  oled.setTextSize(1); oled.setCursor(0, 33); oled.print(stDetail);
  oled.setCursor(0, 45); oled.printf("%5lu rpm  %5.3f A", (unsigned long)rpmShown, curMa / 1000.0f);
  oled.setCursor(0, 56);
  if (tempValid) oled.printf("%5.1f C   %5.2f V", tempC100 / 100.0f, busMv / 1000.0f);
  else oled.printf("temp --    %5.2f V", busMv / 1000.0f);
  oledFlush();
}

static void leds(uint32_t now) {
  bool pub = now < pubBlinkUntil;
  digitalWrite(LED_PUB, pub); digitalWrite(LED_PUB2, pub);
  digitalWrite(LED_TEST, ledTest);
  digitalWrite(LED_ALARM, ledAlarm || tripped);
}

void setup() {
  Serial.setTxBufferSize(16384);
  Serial.begin(921600);
  for (uint8_t p : {LED_PUB, LED_PUB2, LED_TEST, LED_ALARM}) { pinMode(p, OUTPUT); digitalWrite(p, LOW); }
  pinMode(PIN_REN, OUTPUT); digitalWrite(PIN_REN, LOW);
  ledcSetup(0, 20000, 8); ledcAttachPin(PIN_RPWM, 0); ledcWrite(0, 0);
  delay(100);

  Wire.begin(21, 22); Wire.setClock(100000); Wire.setTimeOut(20);   // 100 kHz: the long jumper wires garble 400 kHz (an OLED frame then takes ~95 ms)
  Wire.beginTransmission(0x40); inaOk = Wire.endTransmission() == 0;
  if (inaOk) {   // reset first: the chip keeps any earlier configuration until it loses power
    Wire.beginTransmission(0x40); Wire.write(0x00); Wire.write(0x80); Wire.write(0x00); Wire.endTransmission();
    delay(5);
    // 0x39EF: 32 V range, +/-320 mV shunt, bus 12-bit, shunt averaged over 32 samples (17 ms), continuous.
    // The motor is switched at 20 kHz, so a single 0.5 ms sample lands on a random point of the current ripple.
    Wire.beginTransmission(0x40); Wire.write(0x00); Wire.write(0x39); Wire.write(0xEF); Wire.endTransmission();
  }
  Wire.beginTransmission(0x3C);
  if (Wire.endTransmission() == 0 && oled.begin(SSD1306_SWITCHCAPVCC, 0x3C, false, false)) {   // buffer only: no reset, no bus re-init
    oledOk = true;
    oledInit();
  }
  for (uint8_t p : {LED_PUB, LED_PUB2, LED_TEST, LED_ALARM}) digitalWrite(p, HIGH);   // lamp test
  if (oledOk) {
    oled.clearDisplay(); oled.setTextColor(SSD1306_WHITE); oled.setTextSize(2); oled.setCursor(0, 8); oled.print("MOTOR-01");
    oled.setTextSize(1); oled.setCursor(0, 32); oled.print("live rig S4"); oled.setCursor(0, 44); oled.print("lamp test: 3 LEDs on");
    oledFlush();
  }
  delay(1000);
  for (uint8_t p : {LED_PUB, LED_PUB2, LED_TEST, LED_ALARM}) digitalWrite(p, LOW);
  ds.begin(); ds.setWaitForConversion(false); ds.requestTemperatures();
  pinMode(PIN_HALL, INPUT);
  hallWasHigh = digitalRead(PIN_HALL); hallHighSince = micros();
  attachInterrupt(digitalPinToInterrupt(PIN_HALL), onHall, CHANGE);

  bool ok = adxlBegin();
  say("S4 recorder: adxl %s, ina219 %s, ds18b20 %u, oled %s", ok ? "ok" : "MISSING", inaOk ? "ok" : "MISSING", ds.getDeviceCount(), oledOk ? "ok" : "MISSING");
  if (ok) xTaskCreatePinnedToCore(drainTask, "adxl", 4096, nullptr, 5, nullptr, 0);
  lastKeepAlive = millis();
}

void loop() {
  static uint32_t tAux = 0, tRamp = 0, tTemp = 0, tBus = 0;
  static int16_t curMa = 0, tempC100 = 0; static uint16_t busMv = 0; static bool tempValid = false;
  static uint8_t over = 0;
  static String cmd;
  uint32_t now = millis();

  // vibration samples out, up to 60 per packet
  uint32_t avail = wr - rd;
  while (avail >= 20) {
    uint8_t n = (uint8_t)min(avail, (uint32_t)60);
    uint8_t buf[5 + 60 * 6];
    uint32_t first = rd; memcpy(buf, &first, 4); buf[4] = n;
    for (uint8_t i = 0; i < n; i++) memcpy(buf + 5 + i * 6, &ring[(first + i) % RING], 6);
    rd = first + n;
    sendPacket('V', buf, 5 + n * 6);
    avail = wr - rd;
  }

  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      if (cmd == "k") lastKeepAlive = now;
      else if (cmd == "ina") {                         // raw INA219 registers, for checking the current reading
        int16_t c0 = 0, c1 = 0, c2 = 0; bool o0 = inaReg(0x00, c0), o1 = inaReg(0x01, c1), o2 = inaReg(0x02, c2);
        say("ina219 config 0x%04X%s  shunt raw %d (%.2f mV)%s  bus raw 0x%04X%s", (uint16_t)c0, o0 ? "" : "?", c1, c1 * 0.01f, o1 ? "" : "?", (uint16_t)c2, o2 ? "" : "?");
      }
      else if (cmd == "stop") { lastKeepAlive = now; motorStop("stop command"); }
      else if (cmd == "pub") pubBlinkUntil = now + 150;
      else if (cmd == "oledtest") {
        // Does the panel switch itself off once it starts drawing current? A weak VDD/GND contact makes the
        // controller reset (display off) as the charge pump loads it; the effect grows with the number of lit pixels.
        // Status byte bit 6 (64) set = display off.
        oledHold = true;
        oledInit(); oledCmd(0x81); oledCmd(0x01);                     // minimum contrast
        oled.clearDisplay(); oled.setTextColor(SSD1306_WHITE); oled.setTextSize(1); oled.setCursor(0, 0); oled.print("LOW POWER TEST");
        oledFlush();
        int a0 = oledStatus(); delay(1000); int a1 = oledStatus(); delay(2000); int a2 = oledStatus();
        oledCmd(0x81); oledCmd(0xCF); oledCmd(0xA5);                   // full contrast, every pixel on
        int b0 = oledStatus(); delay(1000); int b1 = oledStatus(); delay(2000); int b2 = oledStatus();
        oledCmd(0xA4);
        say("oledtest dim text: status %d, %d, %d | all white: %d, %d, %d (64 = off; -1 = no answer)", a0, a1, a2, b0, b1, b2);
        oledInit(); oledHold = false;
      }
      else if (cmd == "oledwhite" || cmd == "oledram") {
        // 0x8D 0x14 charge pump on, 0xAF display on, then 0xA5 = every pixel on regardless of RAM (or 0xA4 = back to RAM)
        const uint8_t seq[] = {0x8D, 0x14, 0xAF, (uint8_t)(cmd == "oledwhite" ? 0xA5 : 0xA4)};
        uint8_t okn = 0;
        for (uint8_t c : seq) { Wire.beginTransmission(0x3C); Wire.write(0x00); Wire.write(c); okn += Wire.endTransmission() == 0; }
        Wire.requestFrom((uint16_t)0x3C, (size_t)1);
        int st = Wire.available() ? Wire.read() : -1;
        say("%s: %u of 4 commands acknowledged, status byte %d (%s)", cmd.c_str(), okn, st, st < 0 ? "no answer" : (st & 0x40) ? "display OFF" : "display ON");
      }
      else if (cmd == "diag") {
        // (diag continues below; "oledwhite" lights every pixel to test the panel itself)
        // An LED + resistor to GND pulls a pin low against the weak internal pull-up (~45 k); an open pin or an LED
        // fitted backwards does not. Read each LED pin with pull-up and pull-down, then put it back as an output.
        const uint8_t pins[4] = {LED_PUB, LED_PUB2, LED_TEST, LED_ALARM};
        const char *names[4] = {"green D4", "onboard D2", "blue RX2", "red TX2"};
        for (int i = 0; i < 4; i++) {
          pinMode(pins[i], INPUT_PULLUP); delay(5); int u = digitalRead(pins[i]);
          pinMode(pins[i], INPUT_PULLDOWN); delay(5); int d = digitalRead(pins[i]);
          pinMode(pins[i], OUTPUT); digitalWrite(pins[i], LOW);
          say("led %s: pull-up %c pull-down %c -> %s", names[i], u ? 'H' : 'L', d ? 'H' : 'L',
              !u ? "LED (or something) to GND seen" : d ? "held HIGH: wired to 3.3 V?" : "nothing seen: open, wrong column, or LED backwards");
        }
        // SSD1306 status byte: bit 6 set = display OFF
        Wire.requestFrom((uint16_t)0x3C, (size_t)1);
        int st = Wire.available() ? Wire.read() : -1;
        say("oled status byte %d -> %s", st, st < 0 ? "no answer" : (st & 0x40) ? "display is OFF" : "display is ON");
      }
      else if (cmd.startsWith("led ") && cmd.length() >= 7) {
        bool on = cmd[6] == '1';
        if (cmd[4] == 't') ledTest = on; else if (cmd[4] == 'a') ledAlarm = on;
      }
      else if (cmd.startsWith("st ")) {
        int bar = cmd.indexOf('|');
        String big = bar > 0 ? cmd.substring(3, bar) : cmd.substring(3), det = bar > 0 ? cmd.substring(bar + 1) : "";
        strlcpy(stBig, big.c_str(), sizeof stBig); strlcpy(stDetail, det.c_str(), sizeof stDetail);
      }
      else if (cmd.startsWith("run")) {
        lastKeepAlive = now;
        int d = constrain(atoi(cmd.c_str() + 3), 0, 100);
        if (tripped) say("refused: tripped on over-current, restart the board to clear");
        else if (!inaOk) say("refused: no INA219, so the current cannot be watched");
        else if (busMv < 9000 && d > 0) say("refused: only %u mV at the INA219 - the 12 V supply is off", busMv);
        else { dutyTarget = d; timedOut = false; say("duty target %d %%", d); }
      }
      cmd = "";
    } else if (cmd.length() < 64) cmd += c;
  }

  if (now - tRamp >= 30) {                              // soft start and stop: about 3 s from 0 to 100 %
    tRamp = now;
    if (dutyNow != dutyTarget) { dutyNow += dutyNow < dutyTarget ? 1 : -1; motorApply(); }
  }
  if (dutyNow > 0 && now - lastKeepAlive > KEEPALIVE_MS) { timedOut = true; motorStop("no keep-alive from the laptop"); }

  if (now - tAux >= 50) {
    tAux = now;
    int16_t raw;
    if (inaOk && inaReg(0x01, raw)) curMa = raw / 10;   // 10 uV per count across 0.1 ohm = 0.1 mA per count
    if (now - tBus >= 500) { tBus = now; if (inaOk && inaReg(0x02, raw)) busMv = ((uint16_t)raw >> 3) * 4; }
    if (curMa > TRIP_MA) { if (++over >= 5) { tripped = true; digitalWrite(LED_ALARM, HIGH); motorStop("over-current"); } } else over = 0;
    if (now - tTemp >= 1000) {
      tTemp = now;
      float t = ds.getTempCByIndex(0);
      tempValid = t > -100; if (tempValid) tempC100 = (int16_t)lroundf(t * 100);
      ds.requestTemperatures();
    }
    Aux a;
    a.t_ms = now; a.sample_idx = wr;
    noInterrupts(); a.hall_count = hallCount; a.hall_last_us = hallLastUs; interrupts();
    a.cur_ma = curMa; a.bus_mv = busMv; a.temp_c100 = tempC100; a.duty = (uint8_t)dutyNow;
    a.flags = (dutyNow > 0) | (tripped << 1) | (timedOut << 2) | (tempValid << 3);
    a.fifo_overruns = fifoOverruns; a.ring_dropped = ringDropped; a.hall_rejected = hallRejected;
    sendPacket('A', (const uint8_t *)&a, sizeof a);
  }
  leds(now);
  static uint32_t tOled = 0, hallAtOled = 0;
  if (now - tOled >= 500) {
    uint32_t h; noInterrupts(); h = hallCount; interrupts();
    rpmShown = tOled ? (h - hallAtOled) * 60000UL / (now - tOled) : 0;
    hallAtOled = h; tOled = now;
    drawOled(busMv, curMa, tempC100, tempValid);
  }
}
