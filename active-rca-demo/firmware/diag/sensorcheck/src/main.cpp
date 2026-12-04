/*
 * Sensor check - one screen that says whether every part of the rebuilt breadboard works.
 *
 *   Buttons   FAULT D18, SOURCE D19 (INPUT_PULLUP)    press count; FAULT toggles TEST LED, SOURCE toggles ALARM LED
 *   LEDs      PUB D4 (+ on-board D2), TEST RX2/16, ALARM TX2/17   lamp test at boot, PUB blinks every second
 *   OLED      SSD1306 on I2C D21/D22
 *   Hall      LM393 module DO -> D23 (active low, pull-up on the module)   pulses and rpm (1 pulse per turn)
 *   DS18B20   D15 with 4.7 k pull-up                   temperature
 *   I2C scan  0x3C OLED, 0x40 INA219 (bus volts + current)
 *   ADXL345   SPI SCK D25, MOSI D26, MISO D34, CS D32  DEVID 0xE5 + z axis (far-side pins)
 *
 * Parts that are not wired yet simply show "none"; nothing here drives the motor.
 */
#include <Arduino.h>
#include "driver/gpio.h"
#include <Wire.h>
#include <SPI.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <OneWire.h>
#include <DallasTemperature.h>

constexpr uint8_t BTN_FAULT = 18, BTN_SOURCE = 19;
constexpr uint8_t LED_PUB = 4, LED_PUB2 = 2, LED_TEST = 16, LED_ALARM = 17;
constexpr uint8_t I2C_SDA = 21, I2C_SCL = 22;
constexpr uint8_t PIN_HALL = 23, PIN_ONEWIRE = 15;   // both on the 3V3 side, which is the side in the breadboard
constexpr uint8_t ADXL_SCK = 25, ADXL_MOSI = 26, ADXL_MISO = 34, ADXL_CS = 32;   // far side: female jumpers
constexpr float INA_SHUNT_OHM = 0.1f;   // R100 shunt on the usual INA219 module

Adafruit_SSD1306 oled(128, 64, &Wire, -1);
OneWire oneWire(PIN_ONEWIRE);
DallasTemperature ds(&oneWire);
SPIClass adxlSpi(HSPI);

bool oledOk = false, inaOk = false, adxlOk = false;
uint8_t dsCount = 0;
uint8_t found[8]; uint8_t nFound = 0;

volatile uint32_t hallPulses = 0;
volatile uint32_t hallLastUs = 0;
void IRAM_ATTR onHall() {
  uint32_t now = micros();
  if (now - hallLastUs > 2000) { hallPulses++; hallLastUs = now; }   // 2 ms debounce: fine up to 30 000 rpm
}

struct Btn { uint8_t pin; bool last; uint32_t count; uint32_t t; };
Btn bFault{BTN_FAULT, true, 0, 0}, bSource{BTN_SOURCE, true, 0, 0};
bool testOn = false, alarmOn = false;

static bool pressed(Btn &b) {
  bool v = digitalRead(b.pin);
  if (v != b.last && millis() - b.t > 30) {
    b.t = millis(); b.last = v;
    if (v == LOW) { b.count++; return true; }
  }
  return false;
}

static void pub(bool on) { digitalWrite(LED_PUB, on); digitalWrite(LED_PUB2, on); }

static void lampTest() {
  const uint8_t leds[3] = {LED_PUB, LED_TEST, LED_ALARM};
  for (uint8_t p : leds) {
    if (p == LED_PUB) pub(true); else digitalWrite(p, HIGH);
    delay(300);
    if (p == LED_PUB) pub(false); else digitalWrite(p, LOW);
  }
  pub(true); digitalWrite(LED_TEST, HIGH); digitalWrite(LED_ALARM, HIGH);
  delay(500);
  pub(false); digitalWrite(LED_TEST, LOW); digitalWrite(LED_ALARM, LOW);
}

// ------------------------------------------------------------------ I2C helpers
static bool i2cPresent(uint8_t a) { Wire.beginTransmission(a); return Wire.endTransmission() == 0; }
static bool i2cRead(uint8_t a, uint8_t reg, uint8_t *buf, uint8_t n) {
  Wire.beginTransmission(a); Wire.write(reg);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom(a, n) != n) return false;
  for (uint8_t i = 0; i < n; i++) buf[i] = Wire.read();
  return true;
}

static void scanI2C() {
  nFound = 0;
  for (uint8_t a = 1; a < 127 && nFound < sizeof(found); a++) if (i2cPresent(a)) found[nFound++] = a;
  Serial.print("[i2c] found:");
  for (uint8_t i = 0; i < nFound; i++) Serial.printf(" 0x%02X", found[i]);
  Serial.println(nFound ? "" : " nothing");
}

// INA219: bus voltage (reg 0x02, 4 mV/bit from bit 3) and shunt voltage (reg 0x01, 10 uV/bit) -> current
static bool readIna(float &volts, float &amps) {
  uint8_t b[2];
  if (!i2cRead(0x40, 0x02, b, 2)) return false;
  volts = ((uint16_t)((b[0] << 8) | b[1]) >> 3) * 0.004f;
  if (!i2cRead(0x40, 0x01, b, 2)) return false;
  amps = (int16_t)((b[0] << 8) | b[1]) * 10e-6f / INA_SHUNT_OHM;
  return true;
}

// ------------------------------------------------------------------ ADXL345 over SPI (mode 3)
static uint8_t adxlRead(uint8_t reg) {
  adxlSpi.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE3));
  digitalWrite(ADXL_CS, LOW); adxlSpi.transfer(0x80 | reg); uint8_t v = adxlSpi.transfer(0); digitalWrite(ADXL_CS, HIGH);
  adxlSpi.endTransaction();
  return v;
}
static void adxlWrite(uint8_t reg, uint8_t v) {
  adxlSpi.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE3));
  digitalWrite(ADXL_CS, LOW); adxlSpi.transfer(reg & 0x3F); adxlSpi.transfer(v); digitalWrite(ADXL_CS, HIGH);
  adxlSpi.endTransaction();
}
// The same sensor over 3-wire SPI, bit-banged: data travels both ways on SDA, so the SDO -> D34 wire is not used.
// It proves whether the chip is alive when the normal 4-wire read returns nothing.
static bool adxl3w = false;
static void bbBegin() { pinMode(ADXL_CS, OUTPUT); digitalWrite(ADXL_CS, HIGH); pinMode(ADXL_SCK, OUTPUT); digitalWrite(ADXL_SCK, HIGH); pinMode(ADXL_MOSI, OUTPUT); }
static void bbOut(uint8_t v) {
  pinMode(ADXL_MOSI, OUTPUT);
  for (int i = 7; i >= 0; i--) { digitalWrite(ADXL_SCK, LOW); digitalWrite(ADXL_MOSI, (v >> i) & 1); delayMicroseconds(4); digitalWrite(ADXL_SCK, HIGH); delayMicroseconds(4); }
}
static uint8_t bbIn() {
  pinMode(ADXL_MOSI, INPUT);
  uint8_t v = 0;
  for (int i = 0; i < 8; i++) { digitalWrite(ADXL_SCK, LOW); delayMicroseconds(4); digitalWrite(ADXL_SCK, HIGH); v = (v << 1) | digitalRead(ADXL_MOSI); delayMicroseconds(4); }
  return v;
}
static void bbWriteReg(uint8_t reg, uint8_t v) { digitalWrite(ADXL_CS, LOW); bbOut(reg & 0x3F); bbOut(v); digitalWrite(ADXL_CS, HIGH); delayMicroseconds(20); }
static uint8_t bbReadReg(uint8_t reg) { digitalWrite(ADXL_CS, LOW); bbOut(0x80 | reg); uint8_t v = bbIn(); digitalWrite(ADXL_CS, HIGH); delayMicroseconds(20); return v; }
static float bbZ() {
  digitalWrite(ADXL_CS, LOW); bbOut(0xC0 | 0x32);
  uint8_t b[6]; for (auto &x : b) x = bbIn();
  digitalWrite(ADXL_CS, HIGH);
  return (int16_t)((b[5] << 8) | b[4]) * 0.0039f;
}

static float adxlZ() {
  if (adxl3w) return bbZ();
  adxlSpi.beginTransaction(SPISettings(2000000, MSBFIRST, SPI_MODE3));
  digitalWrite(ADXL_CS, LOW); adxlSpi.transfer(0xC0 | 0x32);
  uint8_t b[6]; for (auto &x : b) x = adxlSpi.transfer(0);
  digitalWrite(ADXL_CS, HIGH); adxlSpi.endTransaction();
  return (int16_t)((b[5] << 8) | b[4]) * 0.0039f;   // full resolution: 3.9 mg/LSB
}

// ------------------------------------------------------------------ raw pin levels, before any bus is started
// Each pin is read twice: with the internal pull-up and with the internal pull-down (both ~45 k).
//   H/H = held high by the wiring (a real pull-up or a powered module)     L/L = held low (short to GND, or pressed)
//   H/L = floating: nothing (or nothing powered) is connected to the pin
static char lvl(uint8_t pin, uint8_t mode) { pinMode(pin, mode); delay(3); return digitalRead(pin) ? 'H' : 'L'; }
static bool i2cStuck = false;
static void pinReport() {
  struct { uint8_t pin; const char *name; const char *hh, *ll, *hl; } t[] = {
    {I2C_SDA,     "D21 OLED SDA  ", "ok (OLED pull-up seen)", "STUCK LOW: shorted to GND / wrong hole", "floating: OLED not powered or wire missing"},
    {I2C_SCL,     "D22 OLED SCK  ", "ok (OLED pull-up seen)", "STUCK LOW: shorted to GND / wrong hole", "floating: OLED not powered or wire missing"},
    {PIN_ONEWIRE, "D15 DS18B20   ", "ok (4.7 k pull-up seen)", "STUCK LOW: yellow wire shorted to GND", "floating: 4.7 k resistor or yellow wire missing"},
    {PIN_HALL,    "D23 Hall DO   ", "ok (module powered, no magnet)", "LOW: magnet near sensor, or DO shorted to GND", "floating: Hall module not powered or DO wire missing"},
    {BTN_FAULT,   "D18 FAULT btn ", "held HIGH: wired to + rail instead of - rail?", "LOW: pressed, or button turned 90 degrees (always on)", "ok (open until pressed)"},
    {BTN_SOURCE,  "D19 SOURCE btn", "held HIGH: wired to + rail instead of - rail?", "LOW: pressed, or button turned 90 degrees (always on)", "ok (open until pressed)"},
  };
  Serial.println("[pins] level with pull-up / pull-down");
  for (auto &e : t) {
    char u = lvl(e.pin, INPUT_PULLUP), d = lvl(e.pin, INPUT_PULLDOWN);
    // stuck low: a hard short, or only a resistor to 0 V (a module whose VDD is not at 3.3 V)? Push with the weakest drive (~5 mA).
    bool soft = false;
    if (u == 'L') {
      gpio_set_drive_capability((gpio_num_t)e.pin, GPIO_DRIVE_CAP_0);
      pinMode(e.pin, OUTPUT); digitalWrite(e.pin, HIGH); delay(2);
      soft = digitalRead(e.pin);
      gpio_set_drive_capability((gpio_num_t)e.pin, GPIO_DRIVE_CAP_2);
    }
    // held high: by a pull-up resistor (normal), or tied straight to 3.3 V? Pull down with the weakest drive (~5 mA).
    bool hardHigh = false;
    if (u == 'H' && d == 'H') {
      gpio_set_drive_capability((gpio_num_t)e.pin, GPIO_DRIVE_CAP_0);
      pinMode(e.pin, OUTPUT); digitalWrite(e.pin, LOW); delay(2);
      hardHigh = digitalRead(e.pin);
      gpio_set_drive_capability((gpio_num_t)e.pin, GPIO_DRIVE_CAP_2);
    }
    pinMode(e.pin, (e.pin == BTN_FAULT || e.pin == BTN_SOURCE) ? INPUT_PULLUP : INPUT);
    const char *msg = (u == 'H' && d == 'H') ? e.hh : (u == 'L') ? e.ll : e.hl;
    Serial.printf("[pins] %s %c/%c  %s\n", e.name, u, d, msg);
    if (hardHigh) Serial.printf("[pins]    -> TIED STRAIGHT TO 3.3 V: this pin's column has a wire into the + rail (or a VCC pin)\n");
    if (u == 'L') Serial.printf("[pins]    -> %s\n", soft ? "pulled low through a resistor: the module's VDD is not at 3.3 V (VDD/GND wires swapped, or VDD wire missing)"
                                                         : "hard short to GND: this wire or pin sits in a GND column or the - rail");
    if ((e.pin == I2C_SDA || e.pin == I2C_SCL) && u == 'L') i2cStuck = true;
  }
  // SDA and SCL shorted together? drive one low and watch the other
  pinMode(I2C_SCL, INPUT_PULLUP); pinMode(I2C_SDA, OUTPUT); digitalWrite(I2C_SDA, LOW); delay(3);
  bool tied = !i2cStuck && digitalRead(I2C_SCL) == LOW;
  pinMode(I2C_SDA, INPUT); pinMode(I2C_SCL, INPUT);
  if (tied) { i2cStuck = true; Serial.println("[pins] D21 and D22 are SHORTED TOGETHER (both wires in the same column?)"); }

  // BTS7960 logic inputs (far-side pins). Read only: these two pins are never driven here, so the motor cannot start.
  // Afterwards both are parked on the internal pull-down, which keeps R_EN low = driver disabled.
  struct { uint8_t pin; const char *name; } b[] = {{27, "D27 BTS R_EN  "}, {13, "D13 BTS RPWM  "}};
  for (auto &e : b) {
    char u = lvl(e.pin, INPUT_PULLUP), d = lvl(e.pin, INPUT_PULLDOWN);
    const char *msg = (u == 'H' && d == 'H') ? "HELD HIGH: wired to 3.3 V / 5 V instead of the driver input?"
                    : (u == 'L') ? "driver input seen (pulled low by the module)"
                    : "no load seen: wire missing, or the input pulls too weakly to detect";
    Serial.printf("[pins] %s %c/%c  %s\n", e.name, u, d, msg);
  }

  // ADXL345 lines (far-side pins). The usual breakout pulls SCL, SDA and CS up to its own 3.3 V, so a wire that
  // reaches a powered sensor reads H/H. D34 (SDO) is input-only with no internal pulls, so it is not tested here.
  struct { uint8_t pin; const char *name; } a[] = {{ADXL_SCK, "D25 ADXL SCL  "}, {ADXL_MOSI, "D26 ADXL SDA  "}, {ADXL_CS, "D32 ADXL CS   "}};
  for (auto &e : a) {
    char u = lvl(e.pin, INPUT_PULLUP), d = lvl(e.pin, INPUT_PULLDOWN);
    pinMode(e.pin, INPUT);
    const char *msg = (u == 'H' && d == 'H') ? "ok (wire reaches a powered sensor)"
                    : (u == 'L') ? "held LOW: sensor has no 3.3 V (VCC wire off), or this wire touches GND"
                    : "nothing seen: this wire is off, or the sensor has no power";
    Serial.printf("[pins] %s %c/%c  %s\n", e.name, u, d, msg);
    if (u == 'L') {   // low through a resistor (sensor unpowered) or a dead short to GND (pin touching grounded metal)?
      gpio_set_drive_capability((gpio_num_t)e.pin, GPIO_DRIVE_CAP_0);
      pinMode(e.pin, OUTPUT); digitalWrite(e.pin, HIGH); delay(2);
      bool soft = digitalRead(e.pin);
      gpio_set_drive_capability((gpio_num_t)e.pin, GPIO_DRIVE_CAP_2);
      pinMode(e.pin, INPUT);
      Serial.printf("[pins]    -> %s\n", soft ? "low through a resistor: sensor is connected but unpowered" : "DEAD SHORT to GND: this pin touches grounded metal or a GND pin");
    }
  }
  // are the three lines shorted to each other (for example through the motor can)? Lift one weakly and watch the others.
  pinMode(ADXL_MOSI, INPUT_PULLDOWN); pinMode(ADXL_CS, INPUT_PULLDOWN);
  gpio_set_drive_capability((gpio_num_t)ADXL_SCK, GPIO_DRIVE_CAP_0);
  pinMode(ADXL_SCK, OUTPUT); digitalWrite(ADXL_SCK, HIGH); delay(3);
  bool sckUp = digitalRead(ADXL_SCK), sdaFollows = digitalRead(ADXL_MOSI), csFollows = digitalRead(ADXL_CS);
  gpio_set_drive_capability((gpio_num_t)ADXL_SCK, GPIO_DRIVE_CAP_2);
  pinMode(ADXL_SCK, INPUT); pinMode(ADXL_MOSI, INPUT); pinMode(ADXL_CS, INPUT);
  Serial.printf("[pins] ADXL lines: lifting SCL -> SCL %c, SDA %c, CS %c  (%s)\n", sckUp ? 'H' : 'L', sdaFollows ? 'H' : 'L', csFollows ? 'H' : 'L',
                (sdaFollows || csFollows) ? "they move together: joined through the sensor's unpowered supply, or shorted" : "independent");
  Serial.flush();
}

// ------------------------------------------------------------------ setup / loop
void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println("\n##### SENSOR CHECK - live rig breadboard #####");
  pinMode(BTN_FAULT, INPUT_PULLUP); pinMode(BTN_SOURCE, INPUT_PULLUP);
  for (uint8_t p : {LED_PUB, LED_PUB2, LED_TEST, LED_ALARM}) { pinMode(p, OUTPUT); digitalWrite(p, LOW); }
  lampTest();
  Serial.println("[led] lamp test done: green D4, blue RX2, red TX2");

  pinReport();
  if (i2cStuck) Serial.println("[i2c] skipped: the bus lines are stuck, fix the wiring above first");
  else {
    Wire.begin(I2C_SDA, I2C_SCL);
    Wire.setTimeOut(30);
    scanI2C();
    bool has3C = false, has40 = false;
    for (uint8_t i = 0; i < nFound; i++) { has3C |= found[i] == 0x3C; has40 |= found[i] == 0x40; }
    if (!has3C || !has40) {
      // nothing (or not everything) answers: try the bus with the two wires swapped, to catch crossed SDA / SCL
      Wire.end();
      Wire.begin(I2C_SCL, I2C_SDA);
      Wire.setTimeOut(30);
      Serial.print("[i2c] with D21/D22 roles SWAPPED:");
      uint8_t n = 0;
      for (uint8_t a = 1; a < 127; a++) if (i2cPresent(a)) { Serial.printf(" 0x%02X", a); n++; }
      Serial.println(n ? "  <- these devices have SDA and SCL crossed" : " nothing");
      Wire.end();
      Wire.begin(I2C_SDA, I2C_SCL);
      Wire.setTimeOut(30);
    }
    oledOk = i2cPresent(0x3C) && oled.begin(SSD1306_SWITCHCAPVCC, 0x3C);
    inaOk = i2cPresent(0x40);
  }
  Serial.printf("[oled] %s  [ina219] %s\n", oledOk ? "ok" : "none", inaOk ? "ok" : "none");

  // first ask over SDA alone (3-wire), then the normal way (4-wire, answer on SDO -> D34)
  bbBegin();
  bbWriteReg(0x31, 0x4B);                      // 3-wire SPI, full-res, +/-16 g
  uint8_t id3 = bbReadReg(0x00);
  bbWriteReg(0x31, 0x0B);                      // back to 4-wire for the normal test
  pinMode(ADXL_CS, OUTPUT); digitalWrite(ADXL_CS, HIGH);
  adxlSpi.begin(ADXL_SCK, ADXL_MISO, ADXL_MOSI, ADXL_CS);
  uint8_t id = adxlRead(0x00);
  adxlOk = id == 0xE5;
  if (adxlOk) { adxlWrite(0x31, 0x0B); adxlWrite(0x2C, 0x0F); adxlWrite(0x2D, 0x08); }   // +/-16 g full-res, 3200 Hz, measure
  else if (id3 == 0xE5) {                      // chip is alive, only the SDO path is dead: carry on over SDA
    adxlSpi.end(); bbBegin();
    bbWriteReg(0x31, 0x4B); bbWriteReg(0x2C, 0x0F); bbWriteReg(0x2D, 0x08);
    adxl3w = adxlOk = true;
  }
  Serial.printf("[adxl345] DEVID over SDO (D34) 0x%02X, over SDA alone 0x%02X -> %s\n", id, id3,
                adxl3w ? "SENSOR IS ALIVE; nothing arrives on SDO -> D34, reading over SDA instead"
                : adxlOk ? "ok" : "none (expected until it is wired)");

  ds.begin();
  ds.setWaitForConversion(false);
  dsCount = ds.getDeviceCount();
  Serial.printf("[ds18b20] %u probe(s) on D15%s\n", dsCount, dsCount ? "" : "  -> check the 4.7 k pull-up and the yellow wire");
  if (dsCount) ds.requestTemperatures();

  pinMode(PIN_HALL, INPUT);   // the LM393 module's own pull-up (or Wokwi's 10 k) holds the line high
  attachInterrupt(digitalPinToInterrupt(PIN_HALL), onHall, FALLING);
  Serial.println("[hall] counting falling edges on D23 (1 pulse per turn)");
}

// ------------------------------------------------------------------ motor spin test: runs ONLY on the serial command "spin"
// Ramps RPWM to a low duty over 1 s, holds 2 s, then switches the driver off. The INA219 watches the supply current
// the whole time and R_EN is dropped at once above SPIN_MAX_AMPS. Nothing else in this program touches D27 / D13.
constexpr uint8_t BTS_REN = 27, BTS_RPWM = 13;
constexpr float SPIN_MAX_AMPS = 2.5f;

static void spinTest(uint8_t dutyPct, uint32_t HOLD = 2000, uint32_t RAMP = 1000) {
  float v = 0, a = 0;
  if (!inaOk || !readIna(v, a)) { Serial.println("[spin] refused: INA219 not answering, so the current cannot be watched"); return; }
  if (v < 9.0f) { Serial.printf("[spin] refused: only %.2f V at the INA219 - the 12 V supply is off\n", v); return; }
  Serial.printf("[spin] start: %.2f V, idle %.2f A, target duty %u %%, cut-off %.1f A\n", v, a, dutyPct, SPIN_MAX_AMPS);
  pinMode(BTS_REN, OUTPUT); digitalWrite(BTS_REN, LOW);
  ledcSetup(0, 20000, 8); ledcAttachPin(BTS_RPWM, 0); ledcWrite(0, 0);
  uint32_t p0 = hallPulses, pHold = p0, n = 0;
  uint32_t secAt = 0, secPulses = p0, secN = 0; float secSum = 0, secZmin = 99, secZmax = -99;
  float peak = 0, sum = 0, vMin = v, zMin = 99, zMax = -99;
  bool tripped = false, holdMarked = false;
  digitalWrite(LED_TEST, HIGH);
  digitalWrite(BTS_REN, HIGH);
  uint32_t t0 = millis();
  while (millis() - t0 < RAMP + HOLD) {
    uint32_t t = millis() - t0;
    uint32_t d = t < RAMP ? (uint32_t)dutyPct * t / RAMP : dutyPct;
    ledcWrite(0, d * 255 / 100);
    if (readIna(v, a)) {
      if (a > peak) peak = a;
      if (v < vMin) vMin = v;
      if (t >= RAMP) { sum += a; n++; }
      if (a > SPIN_MAX_AMPS) { tripped = true; break; }
      secSum += a; secN++;
    }
    if (t >= RAMP && !holdMarked) { holdMarked = true; pHold = hallPulses; }
    if (adxlOk) { float z = adxlZ(); if (z < zMin) zMin = z; if (z > zMax) zMax = z; if (z < secZmin) secZmin = z; if (z > secZmax) secZmax = z; }
    if (t - secAt >= 1000) {   // one progress line per second
      uint32_t hp = hallPulses;
      Serial.printf("[spin] t=%lus duty %lu%% | %.2f A | %.2f V | hall %lu/s | z swing %.2f g\n", (unsigned long)(t / 1000), (unsigned long)d,
                    secN ? secSum / secN : 0.0f, v, (unsigned long)(hp - secPulses), adxlOk ? secZmax - secZmin : 0.0f);
      secAt = t; secPulses = hp; secSum = 0; secN = 0; secZmin = 99; secZmax = -99;
    }
    delay(10);
  }
  ledcWrite(0, 0); digitalWrite(BTS_REN, LOW);   // driver off
  digitalWrite(LED_TEST, testOn);
  uint32_t pulses = hallPulses - p0, holdPulses = hallPulses - pHold;
  float avg = n ? sum / n : 0;
  Serial.printf("[spin] done%s: peak %.2f A, running %.2f A, lowest supply %.2f V\n", tripped ? " (CUT OFF: over current)" : "", peak, avg, vMin);
  Serial.printf("[spin] hall pulses %lu (%.0f rpm while holding)\n", (unsigned long)pulses, holdPulses * 60.0f / (HOLD / 1000.0f));
  if (adxlOk) Serial.printf("[spin] adxl z swing %.2f g\n", zMax - zMin);
  Serial.printf("[spin] verdict: %s\n", tripped ? "current too high - motor stalled or shorted" : peak < 0.05f ? "NO current drawn - driver is not switching (R_EN / RPWM / B+ / motor wiring)" : "driver switched and the motor drew current");
}

void loop() {
  static uint32_t tick = 0, lastPulses = 0, tempAt = 0;
  static float tempC = NAN, rpm = 0, volts = NAN, amps = NAN, adxlG = NAN;

  static String cmd;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      // "spin"  or  "spin <duty %> <seconds>"   (duty capped at 100, hold at 30 s; ramp is 3 s above 40 % duty)
      if (cmd.startsWith("spin")) {
        int duty = 30, secs = 2;
        sscanf(cmd.c_str() + 4, "%d %d", &duty, &secs);
        duty = constrain(duty, 5, 100); secs = constrain(secs, 1, 30);
        spinTest(duty, secs * 1000UL, duty > 40 ? 3000 : 1000);
      }
      cmd = "";
    }
    else if (cmd.length() < 16) cmd += c;
  }

  if (pressed(bFault)) { testOn = !testOn; digitalWrite(LED_TEST, testOn); Serial.printf("[btn] FAULT  x%lu  (TEST LED %s)\n", (unsigned long)bFault.count, testOn ? "on" : "off"); }
  if (pressed(bSource)) { alarmOn = !alarmOn; digitalWrite(LED_ALARM, alarmOn); Serial.printf("[btn] SOURCE x%lu  (ALARM LED %s)\n", (unsigned long)bSource.count, alarmOn ? "on" : "off"); }

  uint32_t now = millis();
  pub(now % 1000 < 150);   // PUB blink once a second

  if (dsCount && now - tempAt >= 800) {   // conversion takes up to 750 ms
    tempC = ds.getTempCByIndex(0);
    ds.requestTemperatures();
    tempAt = now;
  }

  if (now - tick < 1000) return;
  tick = now;
  uint32_t p = hallPulses;
  rpm = (p - lastPulses) * 60.0f;   // pulses in the last second x 60
  lastPulses = p;
  if (inaOk && !readIna(volts, amps)) volts = amps = NAN;
  if (adxlOk) adxlG = adxlZ();

  Serial.printf("hall %lu (%.0f rpm) | temp %s | ina %s | adxl %s | btn F%lu S%lu\n",
    (unsigned long)p, rpm,
    dsCount ? String(tempC, 1).c_str() : "none",
    inaOk ? (String(volts, 2) + " V " + String(amps, 2) + " A").c_str() : "none",
    adxlOk ? (String(adxlG, 2) + " g").c_str() : "none",
    (unsigned long)bFault.count, (unsigned long)bSource.count);

  if (!oledOk) return;
  oled.clearDisplay(); oled.setTextColor(SSD1306_WHITE); oled.setTextSize(1);
  oled.setCursor(0, 0);  oled.print("SENSOR CHECK");
  oled.setCursor(0, 10); oled.printf("Hall %lu  %.0frpm", (unsigned long)p, rpm);
  oled.setCursor(0, 19); if (dsCount) oled.printf("Temp %.1f C", tempC); else oled.print("Temp: no probe");
  oled.setCursor(0, 28); if (inaOk) oled.printf("INA %.2fV %.2fA", volts, amps); else oled.print("INA219: none");
  oled.setCursor(0, 37); oled.printf("ADXL345 %s", adxlOk ? "ok" : "--");
  oled.setCursor(0, 46); oled.print("I2C"); for (uint8_t i = 0; i < nFound && i < 4; i++) oled.printf(" %02X", found[i]);
  oled.setCursor(0, 55); oled.printf("FAULT %lu  SOURCE %lu", (unsigned long)bFault.count, (unsigned long)bSource.count);
  oled.display();
}
