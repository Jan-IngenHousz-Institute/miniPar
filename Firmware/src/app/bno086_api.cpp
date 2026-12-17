#include <Wire.h>
#if BNO086_USE_SPI
#include <SPI.h>
#endif
#include <math.h>
#include "app/bno086_api.h"
#include "app/board_config.h"

namespace {

sh2_SensorId_t toSh2SensorId(Bno086Report report) {
  switch (report) {
  case Bno086Report::RotationVector:     return SH2_ROTATION_VECTOR;
  case Bno086Report::Accelerometer:      return SH2_ACCELEROMETER;
  case Bno086Report::Gyroscope:          return SH2_GYROSCOPE_CALIBRATED;
  case Bno086Report::Magnetometer:       return SH2_MAGNETIC_FIELD_CALIBRATED;
  case Bno086Report::LinearAcceleration: return SH2_LINEAR_ACCELERATION;
  case Bno086Report::Gravity:            return SH2_GRAVITY;
  }
  return SH2_ROTATION_VECTOR;
}

// Standard unit-quaternion -> yaw/pitch/roll conversion (aerospace convention).
// heading_deg is normalized to 0-360; pitch/roll follow atan2/asin's natural range.
void quaternionToEuler(float qw, float qx, float qy, float qz,
                        float *heading_deg, float *pitch_deg, float *roll_deg) {
  const float ysqr = qy * qy;

  const float t0 = 2.0f * (qw * qx + qy * qz);
  const float t1 = 1.0f - 2.0f * (qx * qx + ysqr);
  const float roll = atan2f(t0, t1);

  float t2 = 2.0f * (qw * qy - qz * qx);
  t2 = t2 > 1.0f ? 1.0f : t2;
  t2 = t2 < -1.0f ? -1.0f : t2;
  const float pitch = asinf(t2);

  const float t3 = 2.0f * (qw * qz + qx * qy);
  const float t4 = 1.0f - 2.0f * (ysqr + qz * qz);
  const float yaw = atan2f(t3, t4);

  constexpr float kRadToDeg = 180.0f / (float)M_PI;
  *roll_deg = roll * kRadToDeg;
  *pitch_deg = pitch * kRadToDeg;
  *heading_deg = yaw * kRadToDeg;
  if (*heading_deg < 0) *heading_deg += 360.0f;
}

Bno086Diagnostics g_diag; // read by bno_debug

// Maps an SH2 sensor ID to our report index, or -1 for one we don't track.
int reportIndexFor(uint8_t sensor_id) {
  for (uint8_t i = 0; i < kBno086ReportCount; i++) {
    if (toSh2SensorId(static_cast<Bno086Report>(i)) == sensor_id) return i;
  }
  return -1;
}

// The SHTP layer has a single session slot, taken by every sh2_open(). A second
// begin() (bno_reset) has to free it with sh2_close() first, but sh2_close()
// on a session that was never opened dereferences null, hence this flag.
bool s_sh2_opened = false;

#if BNO086_USE_SPI
// Board-specific pins, set by begin() from the firmware interface.
int8_t s_int_pin   = -1;
int8_t s_reset_pin = -1;

// The library's own SPI HAL functions; the wrappers below call through to them.
int (*s_lib_spi_write)(sh2_Hal_t *, uint8_t *, unsigned) = nullptr;
int (*s_lib_spi_read)(sh2_Hal_t *, uint8_t *, unsigned, uint32_t *) = nullptr;
int (*s_lib_spi_open)(sh2_Hal_t *) = nullptr;

// How long a write waits for INT after WAKE is pulled low before giving up.
constexpr uint32_t kWakeTimeoutUs = 50000;
// Startup soft reset: attempts, and the pause between them.
constexpr uint8_t  kSoftResetAttempts = 5;
constexpr uint32_t kSoftResetRetryMs  = 100;

bool intAsserted() { return digitalRead(s_int_pin) == LOW; }

// NRST low time: the BNO needs 10 ns (BNO08X datasheet p. 47, Fig. 6-8); 10 ms
// is what the Adafruit library uses.
constexpr uint32_t kNrstLowMs = 10;
// The BNO asserts INT at least 90 ms after NRST rises (t1, same page).
constexpr uint32_t kNrstIntTimeoutMs = 500;

// Hardware reset on NRST. Open-drain: the pin only ever pulls low, because on
// rev 1.4 NRST is the ESP's GPIO9 boot strap; R12 pulls it back up on release.
// Returns ms from release until the BNO asserts INT, or -1 if it never does.
int32_t pulseNrst() {
  pinMode(s_reset_pin, OUTPUT_OPEN_DRAIN);
  digitalWrite(s_reset_pin, LOW);
  delay(kNrstLowMs);
  pinMode(s_reset_pin, INPUT);
  g_diag.nrst_pulses++;
  const uint32_t start = millis();
  while (millis() - start < kNrstIntTimeoutMs) {
    if (intAsserted()) return static_cast<int32_t>(millis() - start);
    delay(1);
  }
  return -1;
}

// SPI mode: the host pulls PS0/WAKE low to ask the BNO to assert INT, which
// is the BNO's signal that it's ready for a transfer. WAKE goes back high once
// INT is seen.
int spiWriteWithWake(sh2_Hal_t *self, uint8_t *buf, unsigned len) {
  if (!intAsserted()) {
    digitalWrite(BNO086_SPI_WAKE_PIN, LOW);
    const uint32_t start = micros();
    while (!intAsserted() && (micros() - start) < kWakeTimeoutUs) {
      delayMicroseconds(50);
    }
    digitalWrite(BNO086_SPI_WAKE_PIN, HIGH);
    if (!intAsserted()) {
      g_diag.wake_timeouts++;
      return SH2_ERR_TIMEOUT; // < 0: shtp_send() drops the packet instead of looping
    }
  }
  g_diag.spi_writes++;
  const int n = s_lib_spi_write(self, buf, len);
  if (n <= 0) g_diag.write_errors++;
  return n > 0 ? n : SH2_ERR_IO; // never 0, which shtp_send() would retry forever
}

// INT high means the BNO has nothing to send, so skip the library's 500 ms
// INT wait and report "no data" at once. Polls stay non-blocking.
int spiReadIfPending(sh2_Hal_t *self, uint8_t *buf, unsigned len, uint32_t *t_us) {
  if (!intAsserted()) return 0;
  const int n = s_lib_spi_read(self, buf, len, t_us);
  if (n <= 0) {
    g_diag.read_errors++;
    return n;
  }
  g_diag.packets++;
  g_diag.bytes += n;
  if (n > g_diag.max_packet) g_diag.max_packet = n;
  return n;
}

// SHTP packet: 5-byte length, channel 1 (executable), seq 0, command 1 (reset).
// The library's I2C open() sends the same packet; its SPI open() only toggles
// NRST, which rev 1.3 doesn't connect to the ESP (and which the library would
// drive high; see the Bno086Sensor constructor). It is sent on rev 1.4 too,
// after the NRST pulse, so both boards start the session the same way.
constexpr uint32_t kSoftResetBootMs = 300; // same settle time the I2C open() uses

// Soft-resets the BNO before the SH2 session opens. The SH2 driver only learns
// the channel map (control, sensor inputs) from the advertisement the BNO
// sends after its own reset. After an ESP-only reboot the BNO is still
// running from the last session and never advertises, so sh2_getProdIds()
// fails and the BNO looks absent until it is power-cycled.
int spiOpenWithSoftReset(sh2_Hal_t *self) {
  uint8_t softreset_pkt[] = {5, 0, 1, 0, 1};
  // After some ESP resets the BNO ignores the first WAKE request, so retry.
  int rc = -1;
  for (uint8_t attempt = 1; attempt <= kSoftResetAttempts; attempt++) {
    rc = spiWriteWithWake(self, softreset_pkt, sizeof(softreset_pkt));
    g_diag.reset_attempts = attempt;
    if (rc >= 0) break;
    // Clock a dummy 4-byte read with CS low before retrying: after a USB/
    // reset-button ESP reset the BNO ignored WAKE until this was done.
    SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE3));
    digitalWrite(BNO086_SPI_CS_PIN, LOW);
    for (int b = 0; b < 4; b++) SPI.transfer(0x00);
    digitalWrite(BNO086_SPI_CS_PIN, HIGH);
    SPI.endTransaction();
    delay(kSoftResetRetryMs);
  }
  if (rc < 0) {
    g_diag.begin_result = Bno086BeginResult::NoAnswer;
    return -1; // no BNO answering on SPI
  }
  delay(kSoftResetBootMs);
  return s_lib_spi_open(self); // waits for INT: the BNO's advertisement is ready
}
#endif

} // namespace

bool Bno086Driver::_init(int32_t sensor_id) {
  s_sh2_opened = true; // the base _init() always reaches sh2_open()
#if BNO086_USE_SPI
  // begin_SPI() has just put the library's SPI HAL into _HAL; swap in the
  // wrappers before the base _init() opens the SH2 session through it.
  s_lib_spi_write = _HAL.write;
  s_lib_spi_read = _HAL.read;
  s_lib_spi_open = _HAL.open;
  _HAL.write = spiWriteWithWake;
  _HAL.read = spiReadIfPending;
  _HAL.open = spiOpenWithSoftReset;
#endif
  return Adafruit_BNO08x::_init(sensor_id);
}

bool Bno086Sensor::begin() {
  available_ = false;
  g_diag.begin_result = Bno086BeginResult::NotRun;
  memset(report_enabled_, 0, sizeof(report_enabled_));
  last_ = Bno086Reading();

  if (s_sh2_opened) {
    sh2_close();
    s_sh2_opened = false;
  }

#if BNO086_USE_SPI
  const BoardPins *pins = boardPins();
  if (!pins) {
    // A board newer than this firmware: its pins may differ, so touch none.
    g_diag.begin_result = Bno086BeginResult::UnknownBoard;
    return false;
  }
  s_int_pin = pins->bno_int;
  s_reset_pin = pins->bno_reset;

  // PS0/WAKE idles high: it selects SPI at BNO reset, and pulling it low
  // would mean "wake up" to the chip.
  pinMode(BNO086_SPI_WAKE_PIN, OUTPUT);
  digitalWrite(BNO086_SPI_WAKE_PIN, HIGH);
  pinMode(s_int_pin, INPUT_PULLUP);

  // Start the bus on the board's pins before the driver does. Its internal
  // SPI.begin() is then a no-op; otherwise it would use the ESP32-C3 default
  // pins (SCK=GPIO4) and take over the I2C SCL line.
  SPI.begin(BNO086_SPI_SCK_PIN, BNO086_SPI_MISO_PIN, BNO086_SPI_MOSI_PIN, BNO086_SPI_CS_PIN);

  // Deselect the BNO and set SCK to its mode-3 idle level (high) before the
  // first real transaction. The ESP32-C3 core applies a new clock polarity
  // only when a transfer starts, i.e. after CS is already low, which gave the
  // first BNO packet after boot an extra SCK edge and a garbled first byte: on
  // rev 1.4 the soft reset was lost and init failed until bno_reset.
  pinMode(BNO086_SPI_CS_PIN, OUTPUT);
  digitalWrite(BNO086_SPI_CS_PIN, HIGH);
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE3));
  SPI.transfer(0xFF); // CS high: the BNO ignores this byte
  SPI.endTransaction();

  // Where NRST is wired (rev 1.4), start from a hardware reset. PS0/WAKE is
  // already high, so the BNO comes back up in SPI mode.
  if (s_reset_pin >= 0) g_diag.nrst_int_ms = pulseNrst();

  if (!bno_.begin_SPI(BNO086_SPI_CS_PIN, s_int_pin, &SPI)) {
    // spiOpenWithSoftReset() has already set NoAnswer if WAKE got no reply.
    if (g_diag.begin_result != Bno086BeginResult::NoAnswer) {
      g_diag.begin_result = Bno086BeginResult::InitFailed;
    }
    return false;
  }
#else
  if (!bno_.begin_I2C(BNO086_I2C_ADDRESS, &Wire)) {
    g_diag.begin_result = Bno086BeginResult::InitFailed;
    return false;
  }
#endif

  available_ = true;
  g_diag.begin_result = Bno086BeginResult::Ok;

  // Take over sensor-event delivery from the library (see onSensorEvent()).
  // Reports are read with sh2_service() directly; bno_.getSensorEvent() must
  // not be used from here on.
  sh2_setSensorCallback(&Bno086Sensor::onSensorEvent, this);

  // Sensible default set for a "just works" first read(): absolute
  // orientation plus the three raw axes. LinearAcceleration/Gravity are
  // opt-in via setReportEnabled() — they're derivable from Accelerometer +
  // RotationVector and not worth the extra bus traffic by default.
  setReportEnabled(Bno086Report::RotationVector, true);
  setReportEnabled(Bno086Report::Accelerometer, true);
  setReportEnabled(Bno086Report::Gyroscope, true);
  setReportEnabled(Bno086Report::Magnetometer, true);

  return true;
}

Bno086ResetResult Bno086Sensor::hardReset() {
#if BNO086_USE_SPI
  const BoardPins *pins = boardPins();
  if (!pins || pins->bno_reset < 0) return Bno086ResetResult::NoResetPin;

  bool keep[kBno086ReportCount];
  memcpy(keep, report_enabled_, sizeof(keep));
  const bool had_session = available_;

  if (!begin()) return Bno086ResetResult::BeginFailed; // begin() sends the NRST pulse

  // begin() switched the default reports back on; restore the set from before.
  if (had_session) {
    for (uint8_t i = 0; i < kBno086ReportCount; i++) {
      if (keep[i] != report_enabled_[i]) setReportEnabled(static_cast<Bno086Report>(i), keep[i]);
    }
  }
  return Bno086ResetResult::Ok;
#else
  return Bno086ResetResult::NoResetPin;
#endif
}

bool Bno086Sensor::setReportEnabled(Bno086Report report, bool enabled, uint32_t interval_ms) {
  if (!available_) return false;
  const uint8_t idx = static_cast<uint8_t>(report);
  if (idx >= kBno086ReportCount) return false;

  const uint32_t interval_us = enabled ? interval_ms * 1000UL : 0UL;
  if (!bno_.enableReport(toSh2SensorId(report), interval_us)) {
    return false;
  }
  report_enabled_[idx] = enabled;
  return true;
}

bool Bno086Sensor::reportEnabled(Bno086Report report) const {
  const uint8_t idx = static_cast<uint8_t>(report);
  if (idx >= kBno086ReportCount) return false;
  return report_enabled_[idx];
}

void Bno086Sensor::reapplyEnabledReports() {
  for (uint8_t i = 0; i < kBno086ReportCount; i++) {
    if (report_enabled_[i]) {
      bno_.enableReport(toSh2SensorId(static_cast<Bno086Report>(i)), kDefaultIntervalMs * 1000UL);
    }
  }
}

void Bno086Sensor::onSensorEvent(void *cookie, sh2_SensorEvent_t *event) {
  auto *self = static_cast<Bno086Sensor *>(cookie);
  sh2_SensorValue_t value;
  if (sh2_decodeSensorEvent(&value, event) != SH2_OK) {
    g_diag.decode_errors++;
    return;
  }
  const int idx = reportIndexFor(value.sensorId);
  if (idx >= 0) g_diag.events[idx]++; else g_diag.other_events++;
  self->ingestEvent(value);
  self->events_seen_++;
}

void Bno086Sensor::ingestEvent(const sh2_SensorValue_t &event) {
  const uint8_t accuracy = event.status & 0x03;
  switch (event.sensorId) {
  case SH2_ROTATION_VECTOR: {
    const auto &rv = event.un.rotationVector;
    last_.quat_w = rv.real;
    last_.quat_x = rv.i;
    last_.quat_y = rv.j;
    last_.quat_z = rv.k;
    last_.quat_accuracy_rad = rv.accuracy;
    quaternionToEuler(rv.real, rv.i, rv.j, rv.k,
                       &last_.heading_deg, &last_.pitch_deg, &last_.roll_deg);
    last_.orientation_valid = true;
    break;
  }
  case SH2_ACCELEROMETER:
    last_.accel_x = event.un.accelerometer.x;
    last_.accel_y = event.un.accelerometer.y;
    last_.accel_z = event.un.accelerometer.z;
    last_.accel_accuracy = accuracy;
    last_.accel_valid = true;
    break;
  case SH2_GYROSCOPE_CALIBRATED:
    last_.gyro_x = event.un.gyroscope.x;
    last_.gyro_y = event.un.gyroscope.y;
    last_.gyro_z = event.un.gyroscope.z;
    last_.gyro_accuracy = accuracy;
    last_.gyro_valid = true;
    break;
  case SH2_MAGNETIC_FIELD_CALIBRATED:
    last_.mag_x = event.un.magneticField.x;
    last_.mag_y = event.un.magneticField.y;
    last_.mag_z = event.un.magneticField.z;
    last_.mag_accuracy = accuracy;
    last_.mag_valid = true;
    break;
  case SH2_LINEAR_ACCELERATION:
    last_.linear_accel_x = event.un.linearAcceleration.x;
    last_.linear_accel_y = event.un.linearAcceleration.y;
    last_.linear_accel_z = event.un.linearAcceleration.z;
    last_.linear_accel_valid = true;
    break;
  case SH2_GRAVITY:
    last_.gravity_x = event.un.gravity.x;
    last_.gravity_y = event.un.gravity.y;
    last_.gravity_z = event.un.gravity.z;
    last_.gravity_valid = true;
    break;
  default:
    break;
  }
}

void Bno086Sensor::drain() {
  // The chip can reset itself independently of the host (brown-out, internal
  // watchdog, ...); a reset silently clears every enabled report, so re-arm
  // whichever ones we think are still on before trusting the event stream.
  if (bno_.wasReset()) {
    g_diag.chip_resets++;
    reapplyEnabledReports();
  }

  // Each sh2_service() call handles at most one SHTP packet (which may carry
  // several reports, all passed to onSensorEvent()). Keep servicing until a
  // pass yields no sensor events; the bound stops this spinning on a busy bus.
  for (uint8_t i = 0; i < kMaxServicePolls; i++) {
    const uint32_t before = events_seen_;
    sh2_service();
    if (events_seen_ == before) break;
  }
}

void Bno086Sensor::service() {
  if (!available_) return;
  drain();
}

bool Bno086Sensor::read(Bno086Reading *out) {
  if (!available_ || !out) return false;
  drain();
  *out = last_;
  return true;
}

bool Bno086Sensor::tare(bool persist) {
  if (!available_) return false;
  if (sh2_setTareNow(SH2_TARE_X | SH2_TARE_Y | SH2_TARE_Z, SH2_TARE_BASIS_ROTATION_VECTOR) != SH2_OK) {
    return false;
  }
  if (persist && sh2_persistTare() != SH2_OK) {
    return false;
  }
  return true;
}

bool Bno086Sensor::clearTare() {
  if (!available_) return false;
  return sh2_clearTare() == SH2_OK;
}

bool Bno086Sensor::saveCalibration() {
  if (!available_) return false;
  return sh2_saveDcdNow() == SH2_OK;
}

bool Bno086Sensor::setCalibrationEnabled(bool accel, bool gyro, bool mag) {
  if (!available_) return false;
  uint8_t mask = 0;
  if (accel) mask |= SH2_CAL_ACCEL;
  if (gyro)  mask |= SH2_CAL_GYRO;
  if (mag)   mask |= SH2_CAL_MAG;
  return sh2_setCalConfig(mask) == SH2_OK;
}

Bno086Sensor bno086;

// ---------------------------------------------------------------------------
// Raw-mode helpers (no printing) — used by commands.cpp's plain-text protocol.
// ---------------------------------------------------------------------------

bool bno086ReadRaw(Bno086Reading *out) { return bno086.read(out); }
void bno086Service() { bno086.service(); }

bool bno086SetReportRaw(int report_code, bool enabled, uint32_t interval_ms) {
  if (report_code < 0 || report_code >= kBno086ReportCount) return false;
  return bno086.setReportEnabled(static_cast<Bno086Report>(report_code), enabled, interval_ms);
}

bool bno086TareRaw(bool persist) { return bno086.tare(persist); }
bool bno086ClearTareRaw() { return bno086.clearTare(); }
bool bno086SaveCalibrationRaw() { return bno086.saveCalibration(); }
bool bno086SetCalRaw(bool accel, bool gyro, bool mag) { return bno086.setCalibrationEnabled(accel, gyro, mag); }

const Bno086Diagnostics &bno086Diagnostics() { return g_diag; }

const char *bno086BeginResultKey(Bno086BeginResult result) {
  switch (result) {
  case Bno086BeginResult::NotRun:     return "not_run";
  case Bno086BeginResult::Ok:         return "ok";
  case Bno086BeginResult::NoAnswer:   return "no_answer";
  case Bno086BeginResult::InitFailed: return "init_failed";
  case Bno086BeginResult::UnknownBoard: return "unknown_board";
  }
  return "unknown";
}

const char *bno086ResetResultKey(Bno086ResetResult result) {
  switch (result) {
  case Bno086ResetResult::Ok:          return "ok";
  case Bno086ResetResult::NoResetPin:  return "no_reset_pin";
  case Bno086ResetResult::BeginFailed: return "begin_failed";
  }
  return "unknown";
}

int bno086IntPinLevel() {
#if BNO086_USE_SPI
  return s_int_pin >= 0 ? digitalRead(s_int_pin) : -1;
#else
  return -1;
#endif
}

#if BNO086_USE_SPI
int bno086IntPin() { return s_int_pin; }
int bno086ResetPin() { return s_reset_pin; }
#else
int bno086IntPin() { return -1; }
int bno086ResetPin() { return -1; }
#endif

// ---------------------------------------------------------------------------
// Command-layer entry points — JSON output
// ---------------------------------------------------------------------------

bool initBno086() {
  const bool found = bno086.begin();
  Serial.println(found ? F("BNO086 detected") : F("No BNO086 detected"));
  return found;
}

void bno086PrintNotAvailableError() {
  Serial.print(F("{\"bno086\":{\"error\":\"not_available\"}}"));
}

namespace {

const char *reportKey(Bno086Report report) {
  switch (report) {
  case Bno086Report::RotationVector:     return "rotation_vector";
  case Bno086Report::Accelerometer:      return "accelerometer";
  case Bno086Report::Gyroscope:          return "gyroscope";
  case Bno086Report::Magnetometer:       return "magnetometer";
  case Bno086Report::LinearAcceleration: return "linear_acceleration";
  case Bno086Report::Gravity:            return "gravity";
  }
  return "unknown";
}

} // namespace

void cmd_bno086_status() {
  Serial.print(F("{\"bno086_status\":{\"available\":"));
  Serial.print(bno086.available() ? F("true") : F("false"));
  if (bno086.available()) {
    Serial.print(F(",\"reports\":{"));
    for (uint8_t i = 0; i < kBno086ReportCount; i++) {
      if (i > 0) Serial.print(',');
      Serial.print('"');
      Serial.print(reportKey(static_cast<Bno086Report>(i)));
      Serial.print(F("\":"));
      Serial.print(bno086.reportEnabled(static_cast<Bno086Report>(i)) ? F("true") : F("false"));
    }
    Serial.print(F("},\"calibration_accuracy\":{\"accel\":"));
    Serial.print(bno086.lastReading().accel_accuracy);
    Serial.print(F(",\"gyro\":"));
    Serial.print(bno086.lastReading().gyro_accuracy);
    Serial.print(F(",\"mag\":"));
    Serial.print(bno086.lastReading().mag_accuracy);
    Serial.print(F("}"));
  }
  Serial.print(F("}}"));
}

namespace {

void printReadingJson(const Bno086Reading &r) {
  Serial.print(F("{\"bno086\":{\"orientation\":{\"quat_w\":"));
  if (r.orientation_valid) Serial.print(r.quat_w, 5); else Serial.print(F("null"));
  Serial.print(F(",\"quat_x\":"));
  if (r.orientation_valid) Serial.print(r.quat_x, 5); else Serial.print(F("null"));
  Serial.print(F(",\"quat_y\":"));
  if (r.orientation_valid) Serial.print(r.quat_y, 5); else Serial.print(F("null"));
  Serial.print(F(",\"quat_z\":"));
  if (r.orientation_valid) Serial.print(r.quat_z, 5); else Serial.print(F("null"));
  Serial.print(F(",\"accuracy_rad\":"));
  if (r.orientation_valid) Serial.print(r.quat_accuracy_rad, 4); else Serial.print(F("null"));
  Serial.print(F(",\"heading_deg\":"));
  if (r.orientation_valid) Serial.print(r.heading_deg, 2); else Serial.print(F("null"));
  Serial.print(F(",\"pitch_deg\":"));
  if (r.orientation_valid) Serial.print(r.pitch_deg, 2); else Serial.print(F("null"));
  Serial.print(F(",\"roll_deg\":"));
  if (r.orientation_valid) Serial.print(r.roll_deg, 2); else Serial.print(F("null"));

  Serial.print(F("},\"accel\":{\"x\":"));
  if (r.accel_valid) Serial.print(r.accel_x, 4); else Serial.print(F("null"));
  Serial.print(F(",\"y\":"));
  if (r.accel_valid) Serial.print(r.accel_y, 4); else Serial.print(F("null"));
  Serial.print(F(",\"z\":"));
  if (r.accel_valid) Serial.print(r.accel_z, 4); else Serial.print(F("null"));
  Serial.print(F(",\"accuracy\":"));
  Serial.print(r.accel_accuracy);

  Serial.print(F("},\"gyro\":{\"x\":"));
  if (r.gyro_valid) Serial.print(r.gyro_x, 4); else Serial.print(F("null"));
  Serial.print(F(",\"y\":"));
  if (r.gyro_valid) Serial.print(r.gyro_y, 4); else Serial.print(F("null"));
  Serial.print(F(",\"z\":"));
  if (r.gyro_valid) Serial.print(r.gyro_z, 4); else Serial.print(F("null"));
  Serial.print(F(",\"accuracy\":"));
  Serial.print(r.gyro_accuracy);

  Serial.print(F("},\"mag\":{\"x\":"));
  if (r.mag_valid) Serial.print(r.mag_x, 4); else Serial.print(F("null"));
  Serial.print(F(",\"y\":"));
  if (r.mag_valid) Serial.print(r.mag_y, 4); else Serial.print(F("null"));
  Serial.print(F(",\"z\":"));
  if (r.mag_valid) Serial.print(r.mag_z, 4); else Serial.print(F("null"));
  Serial.print(F(",\"accuracy\":"));
  Serial.print(r.mag_accuracy);

  Serial.print(F("},\"linear_accel\":{\"x\":"));
  if (r.linear_accel_valid) Serial.print(r.linear_accel_x, 4); else Serial.print(F("null"));
  Serial.print(F(",\"y\":"));
  if (r.linear_accel_valid) Serial.print(r.linear_accel_y, 4); else Serial.print(F("null"));
  Serial.print(F(",\"z\":"));
  if (r.linear_accel_valid) Serial.print(r.linear_accel_z, 4); else Serial.print(F("null"));

  Serial.print(F("},\"gravity\":{\"x\":"));
  if (r.gravity_valid) Serial.print(r.gravity_x, 4); else Serial.print(F("null"));
  Serial.print(F(",\"y\":"));
  if (r.gravity_valid) Serial.print(r.gravity_y, 4); else Serial.print(F("null"));
  Serial.print(F(",\"z\":"));
  if (r.gravity_valid) Serial.print(r.gravity_z, 4); else Serial.print(F("null"));
  Serial.print(F("}}}"));
}

} // namespace

void cmd_bno086_get_reading() {
  if (!bno086.available()) { bno086PrintNotAvailableError(); return; }
  Bno086Reading reading;
  if (!bno086ReadRaw(&reading)) {
    Serial.print(F("{\"bno086\":{\"error\":\"read_failed\"}}"));
    return;
  }
  printReadingJson(reading);
}

void cmd_bno086_set_report(int argc, const char *argv[]) {
  if (!bno086.available()) { bno086PrintNotAvailableError(); return; }
  if (argc < 2) { Serial.print(F("{\"bno086\":{\"error\":\"missing_args\"}}")); return; }
  const int report_code = atoi(argv[0]);
  const bool enabled = atoi(argv[1]) != 0;
  const uint32_t interval_ms = (argc >= 3) ? (uint32_t)atol(argv[2]) : 50;
  if (report_code < 0 || report_code >= kBno086ReportCount) {
    Serial.print(F("{\"bno086\":{\"error\":\"report_out_of_range_0_5\"}}"));
    return;
  }
  if (!bno086SetReportRaw(report_code, enabled, interval_ms)) {
    Serial.print(F("{\"bno086\":{\"error\":\"set_failed\"}}"));
    return;
  }
  Serial.print(F("{\"bno086\":{\"report\":\""));
  Serial.print(reportKey(static_cast<Bno086Report>(report_code)));
  Serial.print(F("\",\"enabled\":"));
  Serial.print(enabled ? F("true") : F("false"));
  Serial.print(F("}}"));
}

void cmd_bno086_tare(int argc, const char *argv[]) {
  if (!bno086.available()) { bno086PrintNotAvailableError(); return; }
  const bool persist = (argc >= 1) && atoi(argv[0]) != 0;
  if (!bno086TareRaw(persist)) {
    Serial.print(F("{\"bno086\":{\"error\":\"tare_failed\"}}"));
    return;
  }
  Serial.print(F("{\"bno086\":{\"tare\":\"ok\",\"persisted\":"));
  Serial.print(persist ? F("true") : F("false"));
  Serial.print(F("}}"));
}

void cmd_bno086_clear_tare() {
  if (!bno086.available()) { bno086PrintNotAvailableError(); return; }
  if (!bno086ClearTareRaw()) {
    Serial.print(F("{\"bno086\":{\"error\":\"clear_tare_failed\"}}"));
    return;
  }
  Serial.print(F("{\"bno086\":{\"tare\":\"cleared\"}}"));
}

void cmd_bno086_save_calibration() {
  if (!bno086.available()) { bno086PrintNotAvailableError(); return; }
  if (!bno086SaveCalibrationRaw()) {
    Serial.print(F("{\"bno086\":{\"error\":\"save_calibration_failed\"}}"));
    return;
  }
  Serial.print(F("{\"bno086\":{\"calibration\":\"saved\"}}"));
}

void cmd_bno086_set_cal(int argc, const char *argv[]) {
  if (!bno086.available()) { bno086PrintNotAvailableError(); return; }
  if (argc < 3) { Serial.print(F("{\"bno086\":{\"error\":\"missing_args\"}}")); return; }
  const bool accel = atoi(argv[0]) != 0;
  const bool gyro  = atoi(argv[1]) != 0;
  const bool mag   = atoi(argv[2]) != 0;
  if (!bno086SetCalRaw(accel, gyro, mag)) {
    Serial.print(F("{\"bno086\":{\"error\":\"set_cal_failed\"}}"));
    return;
  }
  Serial.print(F("{\"bno086\":{\"cal_accel\":"));
  Serial.print(accel ? F("true") : F("false"));
  Serial.print(F(",\"cal_gyro\":"));
  Serial.print(gyro ? F("true") : F("false"));
  Serial.print(F(",\"cal_mag\":"));
  Serial.print(mag ? F("true") : F("false"));
  Serial.print(F("}}"));
}

// Works whether or not a BNO086 was detected: that is when it's most useful.
void cmd_bno086_debug() {
  const Bno086Diagnostics &d = g_diag;
  Serial.print(F("{\"bno086_debug\":{\"available\":"));
  Serial.print(bno086.available() ? F("true") : F("false"));
  Serial.print(F(",\"begin\":\""));
  Serial.print(bno086BeginResultKey(d.begin_result));
  Serial.print(F("\",\"board_interface\":")); Serial.print(boardInterface());
  Serial.print(F(",\"int_pin\":"));         Serial.print(bno086IntPin());
  Serial.print(F(",\"reset_pin\":"));       Serial.print(bno086ResetPin());
  Serial.print(F(",\"reset_attempts\":")); Serial.print(d.reset_attempts);
  Serial.print(F(",\"chip_resets\":"));     Serial.print(d.chip_resets);
  Serial.print(F(",\"nrst_pulses\":"));     Serial.print(d.nrst_pulses);
  Serial.print(F(",\"nrst_int_ms\":"));     Serial.print(d.nrst_int_ms);
  Serial.print(F(",\"int\":"));             Serial.print(bno086IntPinLevel());
  Serial.print(F(",\"spi_writes\":"));      Serial.print(d.spi_writes);
  Serial.print(F(",\"wake_timeouts\":"));   Serial.print(d.wake_timeouts);
  Serial.print(F(",\"write_errors\":"));    Serial.print(d.write_errors);
  Serial.print(F(",\"packets\":"));         Serial.print(d.packets);
  Serial.print(F(",\"read_errors\":"));     Serial.print(d.read_errors);
  Serial.print(F(",\"bytes\":"));           Serial.print(d.bytes);
  Serial.print(F(",\"max_packet\":"));      Serial.print(d.max_packet);
  Serial.print(F(",\"decode_errors\":"));   Serial.print(d.decode_errors);
  Serial.print(F(",\"events\":{"));
  for (uint8_t i = 0; i < kBno086ReportCount; i++) {
    Serial.print('"');
    Serial.print(reportKey(static_cast<Bno086Report>(i)));
    Serial.print(F("\":"));
    Serial.print(d.events[i]);
    Serial.print(',');
  }
  Serial.print(F("\"other\":"));
  Serial.print(d.other_events);
  Serial.print(F("}}}"));
}

void cmd_bno086_reset() {
  const uint32_t start = millis();
  const Bno086ResetResult result = bno086.hardReset();
  const uint32_t total_ms = millis() - start;
  Serial.print(F("{\"bno_reset\":{\"result\":\""));
  Serial.print(bno086ResetResultKey(result));
  Serial.print(F("\",\"available\":"));
  Serial.print(bno086.available() ? F("true") : F("false"));
  Serial.print(F(",\"begin\":\""));
  Serial.print(bno086BeginResultKey(g_diag.begin_result));
  Serial.print(F("\",\"int_ms\":"));
  Serial.print(result == Bno086ResetResult::NoResetPin ? -1 : g_diag.nrst_int_ms);
  Serial.print(F(",\"total_ms\":"));
  Serial.print(total_ms);
  Serial.print(F("}}"));
}
