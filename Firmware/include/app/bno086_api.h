#pragma once

#include <Arduino.h>
#include <Adafruit_BNO08x.h>
#include "app/device_config.h"

// Reports this driver knows how to drive — a small, curated subset of the
// full SH2 sensor catalog (tap/step/shake/etc. are out of scope for now).
// Values are the ordinals expected on the wire protocol
// (bno_set_report,<0-5>,<0|1>[,<interval_ms>]) — mirrors the pattern used by
// Bme280Oversampling in bme280_api.h.
enum class Bno086Report : uint8_t {
  RotationVector     = 0, // absolute orientation quaternion (+derived Euler angles)
  Accelerometer      = 1, // m/s^2, gravity included
  Gyroscope          = 2, // rad/s, calibrated
  Magnetometer       = 3, // uTesla, calibrated
  LinearAcceleration = 4, // m/s^2, gravity removed
  Gravity            = 5, // m/s^2, gravity vector only
};
constexpr uint8_t kBno086ReportCount = 6;

struct Bno086Reading {
  bool  orientation_valid  = false;
  float quat_w             = 0.0f;
  float quat_x             = 0.0f;
  float quat_y             = 0.0f;
  float quat_z             = 0.0f;
  float quat_accuracy_rad  = 0.0f; // estimated heading uncertainty, radians
  float heading_deg        = 0.0f; // 0-360
  float pitch_deg          = 0.0f; // -90..90
  float roll_deg           = 0.0f; // -180..180

  bool    accel_valid    = false;
  float   accel_x        = 0.0f;
  float   accel_y        = 0.0f;
  float   accel_z        = 0.0f;
  uint8_t accel_accuracy = 0; // 0=unreliable .. 3=high

  bool    gyro_valid    = false;
  float   gyro_x        = 0.0f;
  float   gyro_y        = 0.0f;
  float   gyro_z        = 0.0f;
  uint8_t gyro_accuracy = 0;

  bool    mag_valid    = false;
  float   mag_x        = 0.0f;
  float   mag_y        = 0.0f;
  float   mag_z        = 0.0f;
  uint8_t mag_accuracy = 0;

  bool  linear_accel_valid = false;
  float linear_accel_x     = 0.0f;
  float linear_accel_y     = 0.0f;
  float linear_accel_z     = 0.0f;

  bool  gravity_valid = false;
  float gravity_x     = 0.0f;
  float gravity_y     = 0.0f;
  float gravity_z     = 0.0f;
};

// Why begin() failed, or that it succeeded. Reported by bno_debug.
enum class Bno086BeginResult : uint8_t {
  NotRun     = 0, // begin() hasn't been called
  Ok         = 1,
  NoAnswer   = 2, // SPI: the BNO never answered WAKE (not fitted, or stuck)
  InitFailed = 3, // the bus answered, but the SH2 session or product-ID query failed
  UnknownBoard = 4, // the stored firmware interface has no pin map here; pins left alone
};

// What bno_reset did.
enum class Bno086ResetResult : uint8_t {
  Ok          = 0,
  NoResetPin  = 1, // this board's NRST isn't wired to the ESP (interface 1 = rev 1.3)
  BeginFailed = 2, // the reset pulse went out, but the new session didn't start
};

// Counters since boot, read by bno_debug. Cheap enough to keep in every
// build: they cost about 100 bytes of RAM and a few increments per transfer.
// "Events" count reports actually delivered by the chip, per report type, so
// they show at once which reports are streaming and at what rate.
struct Bno086Diagnostics {
  Bno086BeginResult begin_result = Bno086BeginResult::NotRun;
  uint8_t  reset_attempts = 0; // SPI soft-reset tries at begin(); >1 means WAKE was ignored at first
  uint32_t chip_resets    = 0; // BNO resets seen after begin() (brown-out, watchdog, ...)
  uint32_t nrst_pulses    = 0; // hardware resets sent on NRST (boards with NRST on the ESP)
  int32_t  nrst_int_ms    = -1; // last NRST pulse: ms from release to INT, -1 = none or no INT

  // SPI transport (always 0 on I2C).
  uint32_t spi_writes     = 0;
  uint32_t wake_timeouts  = 0; // WAKE pulled low but INT never came
  uint32_t write_errors   = 0;
  uint32_t packets        = 0; // SHTP packets read
  uint32_t read_errors    = 0; // INT was asserted but the read returned nothing
  uint32_t bytes          = 0;
  uint16_t max_packet     = 0;

  uint32_t events[kBno086ReportCount] = {}; // indexed by Bno086Report
  uint32_t other_events   = 0;              // reports this driver doesn't track
  uint32_t decode_errors  = 0;
};

// Adafruit_BNO08x with a fix for its SPI transport. The stock SPI HAL only
// waits for the BNO to assert INT on its own and never uses the WAKE line.
// When a write's INT wait times out it returns 0, and shtp_send() retries a 0
// forever, so begin() hung for good whenever the BNO was idle or not in SPI
// mode. This subclass hooks the HAL in _init() (see bno086_api.cpp) so writes
// pulse WAKE and fail with an error after a bounded wait, and reads return at
// once when INT says nothing is pending.
class Bno086Driver : public Adafruit_BNO08x {
public:
  using Adafruit_BNO08x::Adafruit_BNO08x;

protected:
  bool _init(int32_t sensor_id) override;
};

// Thin wrapper around Adafruit_BNO08x. The BNO086 is an OPTIONAL, board-absent
// -by-default component: begin() probes for it and every accessor below is
// safe to call whether or not the chip is fitted — nothing here touches the
// underlying Adafruit_BNO08x/sh2 objects unless available_ is true, so a
// command sent to a device with no BNO086 populated is a no-op error
// response, never a crash.
class Bno086Sensor {
public:
  // The library gets no reset pin (-1): its own reset drives the pin high,
  // and on rev 1.4 NRST shares GPIO9 with the ESP's boot strap. begin() pulses
  // NRST open-drain itself on boards that wire it.
  Bno086Sensor() : bno_(-1) {}

  // Probes the configured bus (I2C by default; SPI when BNO086_USE_SPI=1 in
  // device_config.h) and initializes the chip if found. On SPI the INT and
  // NRST pins come from the board's firmware interface (board_config.h); on a
  // board with NRST wired, the BNO gets a hardware reset first. Safe to call
  // when no BNO086 is fitted — returns false, available() stays false. Safe to
  // call again: it closes the previous SH2 session first.
  bool begin();

  // Hardware-resets the BNO on NRST and starts a new session, keeping the
  // set of enabled reports (each back at the default 20 Hz). For bring-up and
  // for a BNO that stopped answering.
  Bno086ResetResult hardReset();
  bool available() const { return available_; }

  // Enables/disables one SH2 report at the given output interval. SH2 has no
  // explicit "disable" — this driver stops a report by re-requesting it at a
  // 0us interval, the accepted SH2 idiom.
  bool setReportEnabled(Bno086Report report, bool enabled, uint32_t interval_ms = kDefaultIntervalMs);
  bool reportEnabled(Bno086Report report) const;

  // Drains whatever SH2 events are currently queued (bounded — this can't
  // spin forever on a live bus) and returns the latest known value for every
  // field. A field whose report has never produced an event yet (not
  // enabled, or enabled but no sample seen) stays at its *_valid = false
  // default from the last begin().
  bool read(Bno086Reading *out);

  // Reads whatever the chip has queued, without returning it. Call it from
  // loop(): the BNO only keeps a short output queue and drops reports the
  // host doesn't collect in time, so reading only on bno_get lost most of
  // them. Safe to call when no BNO086 is fitted.
  void service();

  // Zeroes the current orientation as the new reference, based on the
  // rotation vector. persist=true keeps the tare across a power cycle.
  bool tare(bool persist = false);
  bool clearTare();

  // Commits the chip's current dynamic calibration (accel/gyro/mag bias) to
  // its own flash so it survives a power cycle.
  bool saveCalibration();
  // Selects which subsystems participate in the chip's continuous
  // auto-calibration.
  bool setCalibrationEnabled(bool accel, bool gyro, bool mag);

  Bno086Reading lastReading() const { return last_; }

private:
  static constexpr uint32_t kDefaultIntervalMs = 50; // 20 Hz
  static constexpr uint8_t  kMaxServicePolls    = 32; // bounds read()'s drain loop

  // SH2 sensor callback, registered in begin() in place of the Adafruit
  // library's own. The library's getSensorEvent() has room for one event per
  // sh2_service() call, but the BNO packs every report that falls due at the
  // same time into one SHTP packet, so all but the last one were lost. This
  // callback hands every decoded event to ingestEvent().
  static void onSensorEvent(void *cookie, sh2_SensorEvent_t *event);

  void reapplyEnabledReports();
  void drain();
  void ingestEvent(const sh2_SensorValue_t &event); // sh2_SensorValue.h comes in transitively via Adafruit_BNO08x.h

  Bno086Driver bno_;
  bool available_ = false;
  bool report_enabled_[kBno086ReportCount] = {};
  Bno086Reading last_;
  uint32_t events_seen_ = 0; // incremented by onSensorEvent()
};

extern Bno086Sensor bno086;

// ---------------------------------------------------------------------------
// Command-layer entry points — mirrors bme280_api.h: cmd_* functions print
// JSON directly and are called from commands.cpp's jsonMode branch, while the
// plain accessors below let commands.cpp build the raw-mode text output.
// ---------------------------------------------------------------------------
bool initBno086();
void bno086PrintNotAvailableError();

void cmd_bno086_status();
void cmd_bno086_get_reading();
void cmd_bno086_set_report(int argc, const char *argv[]);
void cmd_bno086_tare(int argc, const char *argv[]);
void cmd_bno086_clear_tare();
void cmd_bno086_save_calibration();
void cmd_bno086_set_cal(int argc, const char *argv[]);
void cmd_bno086_debug();
void cmd_bno086_reset();

// Raw-mode helpers (no printing) for commands.cpp's plain-text protocol.
bool bno086ReadRaw(Bno086Reading *out);
void bno086Service(); // call every loop() iteration
bool bno086SetReportRaw(int report_code, bool enabled, uint32_t interval_ms);
bool bno086TareRaw(bool persist);
bool bno086ClearTareRaw();
bool bno086SaveCalibrationRaw();
bool bno086SetCalRaw(bool accel, bool gyro, bool mag);
const Bno086Diagnostics &bno086Diagnostics();
const char *bno086BeginResultKey(Bno086BeginResult result);
int bno086IntPinLevel(); // SPI INT line now (0 = asserted), or -1 on I2C or no pin map
const char *bno086ResetResultKey(Bno086ResetResult result);
int bno086IntPin();   // INT pin in use, -1 before begin(), on I2C or with no pin map
int bno086ResetPin(); // NRST pin in use, -1 when not wired to the ESP
