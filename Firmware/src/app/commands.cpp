#include <Wire.h>
#include "app/commands.h"
#include "HWCDC.h"
#include "app/debug_api.h"
#include "app/spectrometer_api.h"
#include "app/bme280_api.h"
#include "app/bno086_api.h"
#include "app/board_config.h"
#include "app/device_config.h"
#include <esp_system.h>

#include <ArduinoJson.h>


// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

static void printJsonSafeString(const char *s) {
  while (*s) {
    char c = *s++;
    if (c == '"' || c == '\\') {
      Serial.print('\\');
      Serial.print(c);
    } else if (c < 0x20) {
      // skip control characters
    } else {
      Serial.print(c);
    }
  }
}

static void printRawI2CScan() {
  bool first = true;
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      if (!first)
        Serial.print(',');
      first = false;
      Serial.print(F("0x"));
      if (addr < 0x10)
        Serial.print('0');
      Serial.print(addr, HEX);
    }
  }
}

static bool printRawSpectrometerChannels(const SpectrometerResult &result, bool basic_counts,
                                          float *out_par_raw = nullptr) {
  if (result.channel_count == 0) {
    Serial.print(F("error:no_channels"));
    return false;
  }

  Serial.print(spectrometerModelName(result.model));
  Serial.print(',');
  const float divisor = basic_counts ? spectrometerGetBasicCountDivisor() : 1.0f;
  float par_raw = 0;
  for (uint8_t i = 0; i < result.channel_count; i++) {
    if (i > 0)
      Serial.print(',');
    if (basic_counts) {
      const float basic_count = (float)result.channels[i] / divisor;
      Serial.print(basic_count, 4);
      par_raw += basic_count * par_coefficients[i];
    } else {
      Serial.print(result.channels[i]);
    }
  }
  if (out_par_raw) *out_par_raw = par_raw;
  return true;
}

  static bool printRawSpectrometerRead() {
  if (!spectrometerPrepareLegacyCommand())
    return false;

  SpectrometerResult result;
  if (!spectrometerReadInto(&result)) {
    Serial.print(F("error:read_failed"));
    return false;
  }
  float par_raw = 0;
  if (!printRawSpectrometerChannels(result, true, &par_raw)) return false;
  Serial.print(",PAR,");
  Serial.print(par_raw * getCalibrationSlopeValue() + getCalibrationInterceptValue());
  return true;
}

static bool printSpectrometerChannelReadRaw() {
  if (!spectrometerPrepareLegacyCommand())
    return false;

  SpectrometerResult result;
  if (!spectrometerReadInto(&result)) {
    Serial.print(F("error:read_failed"));
    return false;
  }
  return printRawSpectrometerChannels(result, false);
}

static bool printRawSpectrometerReadFlash(uint16_t led_current_ma) {
  if (!spectrometerPrepareLegacyCommand())
    return false;

  if (led_current_ma > 20)
    led_current_ma = 20;

  SpectrometerResult dark, lit, diff;
  if (!spectrometerReadInto(&dark)) {
    Serial.print(F("error:dark_read_failed"));
    return false;
  }

  const uint16_t actual_led_ma = spectrometerSetLedCurrentSilent(led_current_ma);
  if (actual_led_ma == 0xFFFF) {
    Serial.print(F("error:led_set_failed"));
    return false;
  }

  const uint8_t atime = spectrometerGetAtIME();
  const uint16_t astep = spectrometerGetAStep();
  uint32_t t_ms = ((uint32_t)(atime + 1) * (uint32_t)(astep + 1) * 278ul + 99999ul) / 100000ul + 2ul;
  if (t_ms < 5u) t_ms = 5u;
  delay(t_ms);

  if (!spectrometerReadInto(&lit)) {
    spectrometerSetLedCurrentSilent(0);
    Serial.print(F("error:lit_read_failed"));
    return false;
  }

  spectrometerSetLedCurrentSilent(0);

  diff.model = dark.model;
  diff.channel_count = dark.channel_count;
  diff.sat_mask = dark.sat_mask | lit.sat_mask;
  for (uint8_t i = 0; i < dark.channel_count; i++) {
    diff.channels[i] = lit.channels[i] > dark.channels[i] ? lit.channels[i] - dark.channels[i] : 0;
  }

  Serial.print(F("dark:"));
  printRawSpectrometerChannels(dark, false);
  Serial.print(F(";lit:"));
  printRawSpectrometerChannels(lit, false);
  Serial.print(F(";diff:"));
  printRawSpectrometerChannels(diff, false);
  return true;
}

static bool printRawSpectrometerSetLedCurrent(uint16_t led_current_ma) {
  if (!spectrometerPrepareLegacyCommand())
    return false;

  const uint16_t actual_ma = spectrometerSetLedCurrentSilent(led_current_ma);
  if (actual_ma == 0xFFFF) {
    Serial.print(F("error:led_set_failed"));
    return false;
  }
  Serial.print(actual_ma);
  return true;
}

static bool printRawSpectrometerSetAtime(const char *arg) {
  if (!arg || *arg == '\0') {
    Serial.print(F("error:missing_arg"));
    return false;
  }
  int val = atoi(arg);
  if (val < 0 || val > 255) {
    Serial.print(F("error:atime_out_of_range"));
    return false;
  }
  if (!spectrometerSetAtIMEValue(static_cast<uint8_t>(val))) {
    Serial.print(F("error:set_failed"));
    return false;
  }
  Serial.print(val);
  return true;
}

static bool printRawSpectrometerSetAStep(const char *arg) {
  if (!arg || *arg == '\0') {
    Serial.print(F("error:missing_arg"));
    return false;
  }
  long val = atol(arg);
  if (val < 0 || val > 65534) {
    Serial.print(F("error:astep_out_of_range"));
    return false;
  }
  if (!spectrometerSetAStepValue(static_cast<uint16_t>(val))) {
    Serial.print(F("error:set_failed"));
    return false;
  }
  Serial.print(val);
  return true;
}

static bool printRawSpectrometerSetGain(const char *arg) {
  if (!arg || *arg == '\0') {
    Serial.print(F("error:missing_arg"));
    return false;
  }
  int val = atoi(arg);
  const int max_gain = (spectrometer_model == SpectrometerModel::AS7341) ? 10 : 12;
  if (val < 0 || val > max_gain) {
    Serial.print(F("error:gain_out_of_range"));
    return false;
  }
  if (!spectrometerSetGainValue(val)) {
    Serial.print(F("error:set_failed"));
    return false;
  }
  Serial.print(val);
  return true;
}

static void printRawSpectrometerStatus() {
  Serial.print(F("model="));
  Serial.print(spectrometerModelName(spectrometer_model));
  Serial.print(F(",available="));
  Serial.print(spectrometer_available ? 1 : 0);
  if (spectrometer_available) {
    Serial.print(F(",atime="));
    Serial.print(spectrometerGetAtIME());
    Serial.print(F(",astep="));
    Serial.print(spectrometerGetAStep());
    Serial.print(F(",gain="));
    Serial.print(spectrometerGetGain());
  }
}

static bool setCalibrationSlopeRaw(const char *arg) {
  if (!arg || *arg == '\0') {
    Serial.print(F("error:missing_args"));
    return false;
  }
  float value = atof(arg);
  if (!setCalibrationSlopeValue(value)) {
    Serial.print(F("error:set_failed"));
    return false;
  }
  Serial.print(value);
  return true;
}

static bool setCalibrationInterceptRaw(const char *arg) {
  if (!arg || *arg == '\0') {
    Serial.print(F("error:missing_args"));
    return false;
  }
  float value = atof(arg);
  if (!setCalibrationInterceptValue(value)) {
    Serial.print(F("error:set_failed"));
    return false;
  }
  Serial.print(value);
  return true;
}

static void printRawGetDeviceName() {
  Serial.print(cmd_get_dev_name());
}

// Parses the optional trailing ",<count>" repeat argument shared by "par",
// "spec", and "tph"/"bme_get_tph". No argument (or count < 1) means 1 repeat.
static uint16_t parseRepeatCount(const String &cmd) {
  int comma = cmd.indexOf(',');
  if (comma < 0) return 1;
  long val = atol(cmd.c_str() + comma + 1);
  return (val < 1) ? 1 : (uint16_t)val;
}

// Calls print_one() `repeats` times, printing each measurement as soon as it
// is taken. A single repeat is identical to the original un-repeated command
// (no wrapping), so existing single-shot callers see no format change.
// Multiple repeats are wrapped as a JSON array in JSON mode, or joined with
// ';' on the same raw-mode line.
template <typename Fn>
static void printRepeated(uint16_t repeats, bool jsonMode, Fn &&print_one) {
  if (repeats <= 1) {
    print_one();
    return;
  }
  if (jsonMode) Serial.print('[');
  for (uint16_t i = 0; i < repeats; i++) {
    if (i > 0) Serial.print(jsonMode ? ',' : ';');
    print_one();
  }
  if (jsonMode) Serial.print(']');
}

static void printRawGetCalibration() {
  Serial.print(F("slope="));
  Serial.print(getCalibrationSlopeValue(), 6);
  Serial.print(F(",intercept="));
  Serial.print(getCalibrationInterceptValue(), 6);
}

static void printRawBme280Status() {
  if (!bme280.available()) {
    Serial.print(F("error:not_available"));
    return;
  }
  Serial.print(F("continuous="));
  Serial.print(bme280.continuousModeEnabled() ? 1 : 0);
  Serial.print(F(",continuous_active="));
  Serial.print(bme280.continuousModeActive() ? 1 : 0);
  Serial.print(F(",temp_comp="));
  Serial.print(bme280.temperatureCompensation(), 2);
  Serial.print(F(",temp_en="));
  Serial.print(bme280.temperatureEnabled() ? 1 : 0);
  Serial.print(F(",temp_osrs="));
  Serial.print(static_cast<int>(bme280.temperatureOversampling()));
  Serial.print(F(",press_en="));
  Serial.print(bme280.pressureEnabled() ? 1 : 0);
  Serial.print(F(",press_osrs="));
  Serial.print(static_cast<int>(bme280.pressureOversampling()));
  Serial.print(F(",hum_en="));
  Serial.print(bme280.humidityEnabled() ? 1 : 0);
  Serial.print(F(",hum_osrs="));
  Serial.print(static_cast<int>(bme280.humidityOversampling()));
  Serial.print(F(",iir="));
  Serial.print(static_cast<int>(bme280.iirFilter()));
}

// Positional CSV: temperature_c,pressure_hpa,humidity_pct — blank field for a disabled channel.
static void printRawBme280Reading(const Bme280Reading &r) {
  if (r.temperature_valid) Serial.print(r.temperature_c, 2);
  Serial.print(',');
  if (r.pressure_valid) Serial.print(r.pressure_hpa, 2);
  Serial.print(',');
  if (r.humidity_valid) Serial.print(r.humidity_pct, 2);
}

static bool printRawBme280GetTph() {
  if (!bme280.available()) {
    Serial.print(F("error:not_available"));
    return false;
  }
  Bme280Reading reading;
  if (!bme280ReadRaw(&reading)) {
    Serial.print(F("error:read_failed"));
    return false;
  }
  printRawBme280Reading(reading);
  return true;
}

static const char *bno086ReportKeyRaw(Bno086Report report) {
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

static void printRawBno086Status() {
  if (!bno086.available()) {
    Serial.print(F("error:not_available"));
    return;
  }
  for (uint8_t i = 0; i < kBno086ReportCount; i++) {
    Serial.print(bno086ReportKeyRaw(static_cast<Bno086Report>(i)));
    Serial.print('=');
    Serial.print(bno086.reportEnabled(static_cast<Bno086Report>(i)) ? 1 : 0);
    Serial.print(',');
  }
  Serial.print(F("accel_cal="));
  Serial.print(bno086.lastReading().accel_accuracy);
  Serial.print(F(",gyro_cal="));
  Serial.print(bno086.lastReading().gyro_accuracy);
  Serial.print(F(",mag_cal="));
  Serial.print(bno086.lastReading().mag_accuracy);
}

// Works whether or not a BNO086 was detected: that is when it's most useful.
static void printRawBno086Debug() {
  const Bno086Diagnostics &d = bno086Diagnostics();
  Serial.print(F("available="));      Serial.print(bno086.available() ? 1 : 0);
  Serial.print(F(",begin="));         Serial.print(bno086BeginResultKey(d.begin_result));
  Serial.print(F(",board_interface=")); Serial.print(boardInterface());
  Serial.print(F(",int_pin="));       Serial.print(bno086IntPin());
  Serial.print(F(",reset_pin="));     Serial.print(bno086ResetPin());
  Serial.print(F(",reset_attempts=")); Serial.print(d.reset_attempts);
  Serial.print(F(",chip_resets="));   Serial.print(d.chip_resets);
  Serial.print(F(",nrst_pulses="));   Serial.print(d.nrst_pulses);
  Serial.print(F(",nrst_int_ms="));   Serial.print(d.nrst_int_ms);
  Serial.print(F(",int="));           Serial.print(bno086IntPinLevel());
  Serial.print(F(",spi_writes="));    Serial.print(d.spi_writes);
  Serial.print(F(",wake_timeouts=")); Serial.print(d.wake_timeouts);
  Serial.print(F(",write_errors="));  Serial.print(d.write_errors);
  Serial.print(F(",packets="));       Serial.print(d.packets);
  Serial.print(F(",read_errors="));   Serial.print(d.read_errors);
  Serial.print(F(",bytes="));         Serial.print(d.bytes);
  Serial.print(F(",max_packet="));    Serial.print(d.max_packet);
  Serial.print(F(",decode_errors=")); Serial.print(d.decode_errors);
  for (uint8_t i = 0; i < kBno086ReportCount; i++) {
    Serial.print(F(",ev_"));
    Serial.print(bno086ReportKeyRaw(static_cast<Bno086Report>(i)));
    Serial.print('=');
    Serial.print(d.events[i]);
  }
  Serial.print(F(",ev_other="));
  Serial.print(d.other_events);
}

// Positional CSV, blank field for a report that has never produced a sample:
// heading_deg,pitch_deg,roll_deg,accel_x,accel_y,accel_z,gyro_x,gyro_y,gyro_z,
// mag_x,mag_y,mag_z,linear_accel_x,linear_accel_y,linear_accel_z,gravity_x,gravity_y,gravity_z
static void printRawBno086Reading(const Bno086Reading &r) {
  if (r.orientation_valid) Serial.print(r.heading_deg, 2);
  Serial.print(',');
  if (r.orientation_valid) Serial.print(r.pitch_deg, 2);
  Serial.print(',');
  if (r.orientation_valid) Serial.print(r.roll_deg, 2);
  Serial.print(',');
  if (r.accel_valid) Serial.print(r.accel_x, 4);
  Serial.print(',');
  if (r.accel_valid) Serial.print(r.accel_y, 4);
  Serial.print(',');
  if (r.accel_valid) Serial.print(r.accel_z, 4);
  Serial.print(',');
  if (r.gyro_valid) Serial.print(r.gyro_x, 4);
  Serial.print(',');
  if (r.gyro_valid) Serial.print(r.gyro_y, 4);
  Serial.print(',');
  if (r.gyro_valid) Serial.print(r.gyro_z, 4);
  Serial.print(',');
  if (r.mag_valid) Serial.print(r.mag_x, 4);
  Serial.print(',');
  if (r.mag_valid) Serial.print(r.mag_y, 4);
  Serial.print(',');
  if (r.mag_valid) Serial.print(r.mag_z, 4);
  Serial.print(',');
  if (r.linear_accel_valid) Serial.print(r.linear_accel_x, 4);
  Serial.print(',');
  if (r.linear_accel_valid) Serial.print(r.linear_accel_y, 4);
  Serial.print(',');
  if (r.linear_accel_valid) Serial.print(r.linear_accel_z, 4);
  Serial.print(',');
  if (r.gravity_valid) Serial.print(r.gravity_x, 4);
  Serial.print(',');
  if (r.gravity_valid) Serial.print(r.gravity_y, 4);
  Serial.print(',');
  if (r.gravity_valid) Serial.print(r.gravity_z, 4);
}

static void printRawBno086Reset() {
  const uint32_t start = millis();
  const Bno086ResetResult result = bno086.hardReset();
  const uint32_t total_ms = millis() - start;
  Serial.print(F("result="));    Serial.print(bno086ResetResultKey(result));
  Serial.print(F(",available=")); Serial.print(bno086.available() ? 1 : 0);
  Serial.print(F(",begin="));    Serial.print(bno086BeginResultKey(bno086Diagnostics().begin_result));
  Serial.print(F(",int_ms="));
  Serial.print(result == Bno086ResetResult::NoResetPin ? -1 : bno086Diagnostics().nrst_int_ms);
  Serial.print(F(",total_ms=")); Serial.print(total_ms);
}

// ---------------------------------------------------------------------------
// Board identity (board_config.h)
// ---------------------------------------------------------------------------

static void printBoardJson() {
  Serial.print(F("{\"board\":{\"tag\":\""));
  Serial.print(boardTag()); // set_board only stores [A-Za-z0-9._-]
  Serial.print(F("\",\"interface\":"));
  Serial.print(boardInterface());
  Serial.print(F(",\"stored\":"));
  Serial.print(boardInterfaceStored() ? F("true") : F("false"));
  Serial.print(F(",\"known\":"));
  Serial.print(boardInterfaceKnown() ? F("true") : F("false"));
  const BoardPins *pins = boardPins();
  Serial.print(F(",\"bno_int_pin\":"));
  Serial.print(pins ? pins->bno_int : -1);
  Serial.print(F(",\"bno_reset_pin\":"));
  Serial.print(pins ? pins->bno_reset : -1);
  Serial.print(F("}}"));
}

static void printBoardRaw() {
  const BoardPins *pins = boardPins();
  Serial.print(F("tag="));         Serial.print(boardTag());
  Serial.print(F(",interface="));  Serial.print(boardInterface());
  Serial.print(F(",stored="));     Serial.print(boardInterfaceStored() ? 1 : 0);
  Serial.print(F(",known="));      Serial.print(boardInterfaceKnown() ? 1 : 0);
  Serial.print(F(",bno_int_pin=")); Serial.print(pins ? pins->bno_int : -1);
  Serial.print(F(",bno_reset_pin=")); Serial.print(pins ? pins->bno_reset : -1);
}

// set_board,<tag>,<interface>: stores both for the next boot.
static void handleSetBoard(const String &cmd, bool jsonMode) {
  const int c1 = cmd.indexOf(',');
  const int c2 = (c1 > 0) ? cmd.indexOf(',', c1 + 1) : -1;
  if (c1 < 0 || c2 < 0) {
    if (jsonMode) Serial.print(F("{\"board\":{\"error\":\"missing_args\"}}"));
    else Serial.print(F("error:missing_args"));
    return;
  }
  String tag = cmd.substring(c1 + 1, c2);
  String iface = cmd.substring(c2 + 1);
  tag.trim();
  iface.trim();
  const long interface = iface.length() > 0 && isDigit(iface[0]) ? iface.toInt() : -1;
  const BoardSetResult result = boardSet(tag.c_str(), interface);
  if (result != BoardSetResult::Ok) {
    if (jsonMode) {
      Serial.print(F("{\"board\":{\"error\":\""));
      Serial.print(boardSetResultKey(result));
      Serial.print(F("\"}}"));
    } else {
      Serial.print(F("error:"));
      Serial.print(boardSetResultKey(result));
    }
    return;
  }
  const bool known = boardInterfaceIsKnown(interface);
  if (jsonMode) {
    Serial.print(F("{\"board\":{\"stored\":{\"tag\":\""));
    Serial.print(tag);
    Serial.print(F("\",\"interface\":"));
    Serial.print(interface);
    Serial.print(F(",\"known\":"));
    Serial.print(known ? F("true") : F("false"));
    Serial.print(F("},\"applies\":\"after_reboot\"}}"));
  } else {
    Serial.print(F("stored,tag="));
    Serial.print(tag);
    Serial.print(F(",interface="));
    Serial.print(interface);
    Serial.print(F(",known="));
    Serial.print(known ? 1 : 0);
    Serial.print(F(",reboot to apply"));
  }
}

static bool printRawBno086GetReading() {
  if (!bno086.available()) {
    Serial.print(F("error:not_available"));
    return false;
  }
  Bno086Reading reading;
  if (!bno086ReadRaw(&reading)) {
    Serial.print(F("error:read_failed"));
    return false;
  }
  printRawBno086Reading(reading);
  return true;
}

// ---------------------------------------------------------------------------
// JSON protocol wrapper
// ---------------------------------------------------------------------------

static bool serial_string_init() {
  uint8_t mac[6];
  esp_efuse_mac_get_default(mac);
  char mac_str[18];
  snprintf(mac_str, sizeof(mac_str), "%02X:%02X:%02X:%02X:%02X:%02X",
           mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);

  Serial.print("{\"device_name\":\"" DEVICE_PRODUCT_NAME "\",\"device_version\":\"" DEVICE_VERSION "\",\"device_id\":\"");
  Serial.print(mac_str);
  Serial.print("\",\"device_battery\":\"NaN\",\"device_firmware\":" DEVICE_FIRMWARE_VERSION_STR ",\"sample\":[{\"protocol_id\":\"NaN\",\"set\":[");
  return true;
}

static bool serial_string_end() {
  Serial.print(F("]}]}" DEVICE_FRAME_FOOTER));
  Serial.print('\n');
  return true;
}

bool handleJsonProtocol(const String &json) {
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, json);

  if (err) {
    Serial.print(F("{\"error\":\"json_parse_error\",\"detail\":\""));
    Serial.print(err.c_str());
    Serial.println(F("\"}"));
    return false;
  }

  bool handledAny = false;
  bool firstOut = true;

  serial_string_init();

  auto processProtocolSet = [&](JsonArray proto) {
    for (JsonVariant setV : proto) {
      JsonObject setObj = setV.as<JsonObject>();
      if (setObj.isNull())
        continue;

      const char *cmd = setObj["label"];
      if (!cmd)
        continue;

      uint16_t repeats = setObj["protocol_repeats"] | 1;
      if (repeats == 0)
        repeats = 1;

      for (uint16_t i = 0; i < repeats; i++) {
        if (!firstOut)
          Serial.print(',');
        firstOut = false;

        handleCommandText(String(cmd), true);
        handledAny = true;
      }
    }
  };

  if (doc.is<JsonArray>()) {
    JsonArray arr = doc.as<JsonArray>();
    // Try: array of objects each containing a "set" key
    for (JsonVariant v : arr) {
      JsonObject obj = v.as<JsonObject>();
      if (obj.isNull())
        continue;
      JsonArray proto = obj["set"].as<JsonArray>();
      if (!proto.isNull())
        processProtocolSet(proto);
    }
    // Fallback: treat the array itself as the command list
    if (!handledAny)
      processProtocolSet(arr);
  } else if (doc.is<JsonObject>()) {
    // Iterate all members; process any array value as the command list
    for (JsonPair kv : doc.as<JsonObject>()) {
      JsonArray proto = kv.value().as<JsonArray>();
      if (!proto.isNull()) {
        processProtocolSet(proto);
        break;
      }
    }
  } else {
    serial_string_end();
    return false;
  }

  serial_string_end();
  return handledAny;
}





bool handleCommandText(const String &cmd, bool jsonMode) {
  if (cmd == "hello") {
    if (jsonMode) {
      Serial.print(F("{\"device\":\"" DEVICE_PRODUCT_NAME "\",\"version\":\"" DEVICE_VERSION "\",\"board\":\""));
      Serial.print(boardTag());
      Serial.print(F("\",\"board_interface\":"));
      Serial.print(boardInterface());
      Serial.print('}');
    } else {
      // Fields appended at the end, so readers of the first three still work.
      Serial.print(F(DEVICE_PRODUCT_NAME "," DEVICE_VERSION "," DEVICE_FIRMWARE_VERSION_STR ","));
      Serial.print(boardTag());
      Serial.print(',');
      Serial.print(boardInterface());
    }

  } else if (cmd.startsWith("set_board")) {
    handleSetBoard(cmd, jsonMode);

  } else if (cmd == "get_board") {
    if (jsonMode) {
      printBoardJson();
    } else {
      printBoardRaw();
    }

  } else if (cmd == "battery") {
    if (jsonMode) {
      Serial.print(F("{\"battery\":\"NaN\"}"));
    } else {
      Serial.print(F("NaN"));
    }

  } else if (cmd == "i2c_scan") {
    if (jsonMode) {
      i2c_scan();
    } else {
      printRawI2CScan();
    }

  } else if (cmd == "spec" || cmd.startsWith("spec,")) {
    printRepeated(parseRepeatCount(cmd), jsonMode, [&]() {
      if (jsonMode) {
        spectrometer_read();
      } else {
        printRawSpectrometerRead();
      }
    });

  } else if (cmd == "spec_raw") {
    if (jsonMode) {
      spectrometer_read_raw();
    } else {
      printSpectrometerChannelReadRaw();
    }

  } else if (cmd.startsWith("set_led")) {
    int ledCurrent = 10; // default LED current in mA
    int comma = cmd.indexOf(',');
    if (comma > 0) {
      String arg = cmd.substring(comma + 1);
      arg.trim();
      ledCurrent = arg.toInt();
    }
    if (jsonMode) {
      spectrometer_set_led_current(static_cast<uint16_t>(ledCurrent));
    } else {
      printRawSpectrometerSetLedCurrent(static_cast<uint16_t>(ledCurrent));
    }

  } else if (cmd.startsWith("spec_flash")) {
    int ledCurrent = 10; // default LED current in mA
    int comma = cmd.indexOf(',');
    if (comma > 0) {
      String arg = cmd.substring(comma + 1);
      arg.trim();
      ledCurrent = arg.toInt();
    }
    if (jsonMode) {
      spectrometer_read_flash(static_cast<uint16_t>(ledCurrent));
    } else {
      printRawSpectrometerReadFlash(static_cast<uint16_t>(ledCurrent));
    }

  } else if (cmd.startsWith("spec_set_atime")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      cmd_spectrometer_set_atime(comma > 0 ? 1 : 0, &arg);
    } else {
      printRawSpectrometerSetAtime(arg);
    }

  } else if (cmd.startsWith("spec_set_astep")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      cmd_spectrometer_set_astep(comma > 0 ? 1 : 0, &arg);
    } else {
      printRawSpectrometerSetAStep(arg);
    }

  } else if (cmd.startsWith("spec_set_gain")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      cmd_spectrometer_set_gain(comma > 0 ? 1 : 0, &arg);
    } else {
      printRawSpectrometerSetGain(arg);
    }

  } else if (cmd == "spec_status" || cmd == "status") {
    if (jsonMode) {
      cmd_spectrometer_status();
    } else {
      printRawSpectrometerStatus();
    }

  } else if (cmd == "par_raw") {
    float par_raw = 0;
    if (cmd_get_par_raw(&par_raw)) {
      if (jsonMode) {
        Serial.print(F("{\"par_raw\":"));
        Serial.print(par_raw);
        Serial.print(F("}"));
      } else {
        Serial.print(par_raw);
      }
    }

  } else if (cmd == "par" || cmd.startsWith("par,")) {
    printRepeated(parseRepeatCount(cmd), jsonMode, [&]() {
      float par = 0;
      if (cmd_get_par(&par)) {
        if (jsonMode) {
          Serial.print(F("{\"par\":"));
          Serial.print(par);
          Serial.print(F("}"));
        } else {
          Serial.print(par);
        }
      }
    });

  } else if (cmd.startsWith("cal_par_slope")) {
    int comma = cmd.indexOf(',');
    if (comma > 0) {
      const char *arg = cmd.c_str() + comma + 1;
      if (jsonMode) {
        set_calibration_slope(1, &arg);
      } else {
        setCalibrationSlopeRaw(arg);
      }
    } else {
      if (jsonMode) {
        Serial.print(F("{\"calibration\":{\"error\":\"missing_args\"}}"));
      } else {
        Serial.print(F("error:missing_args"));
      }
    }

  } else if (cmd.startsWith("cal_par_intercept")) {
    int comma = cmd.indexOf(',');
    if (comma > 0) {
      const char *arg = cmd.c_str() + comma + 1;
      if (jsonMode) {
        set_calibration_intercept(1, &arg);
      } else {
        setCalibrationInterceptRaw(arg);
      }
    } else {
      if (jsonMode) {
        Serial.print(F("{\"calibration\":{\"error\":\"missing_args\"}}"));
      } else {
        Serial.print(F("error:missing_args"));
      }
    }

  } else if (cmd == "get_cal_par") {
    if (jsonMode) {
      cmd_get_calibration();
    } else {
      printRawGetCalibration();
    }

  } else if (cmd.startsWith("set_name")) {
    int comma = cmd.indexOf(',');
    if (comma > 0) {
      const char *arg = cmd.c_str() + comma + 1;
      cmd_set_dev_name(1, &arg);
      if (jsonMode) {
        Serial.print(F("{\"device_name\":\""));
        printJsonSafeString(cmd_get_dev_name());
        Serial.print(F("\"}"));
      } else {
        printRawGetDeviceName();
      }
    } else {
      if (jsonMode) {
        Serial.print(F("{\"error\":\"missing_args\"}"));
      } else {
        Serial.print(F("error:missing_args"));
      }
    }

  } else if (cmd.startsWith("get_name")) {
    if (jsonMode) {
      Serial.print(F("{\"device_name\":\""));
      printJsonSafeString(cmd_get_dev_name());
      Serial.print(F("\"}"));
    } else {
      printRawGetDeviceName();
    }

  } else if (cmd.startsWith("set_spec_coeff")) {
    // Format: set_spec_coeff,<channel>,<value>
    int firstComma = cmd.indexOf(',');
    if (firstComma > 0) {
      const char *remaining = cmd.c_str() + firstComma + 1;
      String remainingStr(remaining);
      int secondComma = remainingStr.indexOf(',');
      if (secondComma > 0) {
        const char *argv[] = {
          remaining,
          remaining + secondComma + 1
        };
        if (jsonMode) {
          cmd_set_spec_coeff(2, argv);
        } else {
          cmd_set_spec_coeff(2, argv);
        }
      } else {
        if (jsonMode) {
          Serial.print(F("{\"spectrometer_coeff\":{\"error\":\"missing_args\"}}"));
        } else {
          Serial.print(F("error:missing_args"));
        }
      }
    } else {
      if (jsonMode) {
        Serial.print(F("{\"spectrometer_coeff\":{\"error\":\"missing_args\"}}"));
      } else {
        Serial.print(F("error:missing_args"));
      }
    }

  } else if (cmd.startsWith("get_spec_coeff")) {
    // Format: get_spec_coeff or get_spec_coeff,<channel>
    int comma = cmd.indexOf(',');
    if (comma > 0) {
      const char *arg = cmd.c_str() + comma + 1;
      const char *argv[] = { arg };
      if (jsonMode) {
        cmd_get_spec_coeff(1, argv);
      } else {
        cmd_get_spec_coeff(1, argv);
      }
    } else {
      // No argument - return all coefficients
      if (jsonMode) {
        cmd_get_spec_coeff(0, nullptr);
      } else {
        // For raw mode, print all coefficients comma-separated
        for (int i = 0; i < 18; i++) {
          if (i > 0) Serial.print(',');
          Serial.print(par_coefficients[i], 6);
        }
      }
    }

  } else if (cmd == "bme_status") {
    if (jsonMode) {
      cmd_bme280_status();
    } else {
      printRawBme280Status();
    }

  } else if (cmd.startsWith("bme_set_temp_enable")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_temp_enable(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetTempEnableRaw(atoi(arg) != 0)) {
      Serial.print(bme280.temperatureEnabled() ? 1 : 0);
    } else {
      Serial.print(F("error:missing_arg"));
    }

  } else if (cmd.startsWith("bme_set_press_enable")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_press_enable(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetPressEnableRaw(atoi(arg) != 0)) {
      Serial.print(bme280.pressureEnabled() ? 1 : 0);
    } else {
      Serial.print(F("error:missing_arg"));
    }

  } else if (cmd.startsWith("bme_set_hum_enable")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_hum_enable(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetHumEnableRaw(atoi(arg) != 0)) {
      Serial.print(bme280.humidityEnabled() ? 1 : 0);
    } else {
      Serial.print(F("error:missing_arg"));
    }

  } else if (cmd.startsWith("bme_set_temp_oversample")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_temp_oversample(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetTempOversampleRaw(atoi(arg))) {
      Serial.print(static_cast<int>(bme280.temperatureOversampling()));
    } else {
      Serial.print(F("error:invalid_arg"));
    }

  } else if (cmd.startsWith("bme_set_press_oversample")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_press_oversample(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetPressOversampleRaw(atoi(arg))) {
      Serial.print(static_cast<int>(bme280.pressureOversampling()));
    } else {
      Serial.print(F("error:invalid_arg"));
    }

  } else if (cmd.startsWith("bme_set_hum_oversample")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_hum_oversample(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetHumOversampleRaw(atoi(arg))) {
      Serial.print(static_cast<int>(bme280.humidityOversampling()));
    } else {
      Serial.print(F("error:invalid_arg"));
    }

  } else if (cmd.startsWith("bme_set_iir")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_iir(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetIIRRaw(atoi(arg))) {
      Serial.print(static_cast<int>(bme280.iirFilter()));
    } else {
      Serial.print(F("error:invalid_arg"));
    }

  } else if (cmd.startsWith("bme_set_continuous")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_continuous(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280SetContinuousRaw(atoi(arg) != 0)) {
      Serial.print(bme280.continuousModeEnabled() ? 1 : 0);
    } else {
      Serial.print(F("error:missing_arg"));
    }

  } else if (cmd.startsWith("bme_set_temp_comp")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bme280_set_temp_comp(comma > 0 ? 1 : 0, argv);
    } else if (comma > 0 && bme280.available() && bme280SetTempCompRaw(atof(arg))) {
      Serial.print(bme280.temperatureCompensation(), 2);
    } else if (!bme280.available()) {
      Serial.print(F("error:not_available"));
    } else {
      Serial.print(F("error:missing_arg"));
    }

  } else if (cmd == "bme_get_temp_comp") {
    if (jsonMode) {
      cmd_bme280_get_temp_comp();
    } else if (bme280.available()) {
      Serial.print(bme280.temperatureCompensation(), 2);
    } else {
      Serial.print(F("error:not_available"));
    }

  } else if (cmd == "bme_get_tph" || cmd.startsWith("bme_get_tph,") ||
             cmd == "tph" || cmd.startsWith("tph,")) {
    printRepeated(parseRepeatCount(cmd), jsonMode, [&]() {
      if (jsonMode) {
        cmd_bme280_get_tph();
      } else {
        printRawBme280GetTph();
      }
    });

  } else if (cmd == "bno_debug") {
    if (jsonMode) {
      cmd_bno086_debug();
    } else {
      printRawBno086Debug();
    }

  } else if (cmd == "bno_reset") {
    if (jsonMode) {
      cmd_bno086_reset();
    } else {
      printRawBno086Reset();
    }

  } else if (cmd == "bno_status") {
    if (jsonMode) {
      cmd_bno086_status();
    } else {
      printRawBno086Status();
    }

  } else if (cmd == "bno_get" || cmd.startsWith("bno_get,")) {
    printRepeated(parseRepeatCount(cmd), jsonMode, [&]() {
      if (jsonMode) {
        cmd_bno086_get_reading();
      } else {
        printRawBno086GetReading();
      }
    });

  } else if (cmd.startsWith("bno_set_report")) {
    // Format: bno_set_report,<report 0-5>,<0|1>[,<interval_ms>]
    int firstComma = cmd.indexOf(',');
    if (firstComma > 0) {
      String rest = cmd.substring(firstComma + 1);
      int secondComma = rest.indexOf(',');
      if (secondComma > 0) {
        String reportStr = rest.substring(0, secondComma);
        String afterEnable = rest.substring(secondComma + 1);
        int thirdComma = afterEnable.indexOf(',');
        String enableStr = (thirdComma > 0) ? afterEnable.substring(0, thirdComma) : afterEnable;
        String intervalStr = (thirdComma > 0) ? afterEnable.substring(thirdComma + 1) : String("50");
        if (jsonMode) {
          const char *argv[] = { reportStr.c_str(), enableStr.c_str(), intervalStr.c_str() };
          cmd_bno086_set_report(3, argv);
        } else if (!bno086.available()) {
          Serial.print(F("error:not_available"));
        } else if (bno086SetReportRaw(reportStr.toInt(), enableStr.toInt() != 0, (uint32_t)intervalStr.toInt())) {
          Serial.print(bno086ReportKeyRaw(static_cast<Bno086Report>(reportStr.toInt())));
          Serial.print(',');
          Serial.print(enableStr.toInt() != 0 ? 1 : 0);
        } else {
          Serial.print(F("error:set_failed"));
        }
      } else {
        if (jsonMode) Serial.print(F("{\"bno086\":{\"error\":\"missing_args\"}}"));
        else Serial.print(F("error:missing_args"));
      }
    } else {
      if (jsonMode) Serial.print(F("{\"bno086\":{\"error\":\"missing_args\"}}"));
      else Serial.print(F("error:missing_args"));
    }

  } else if (cmd.startsWith("bno_tare")) {
    int comma = cmd.indexOf(',');
    const char *arg = (comma > 0) ? cmd.c_str() + comma + 1 : "";
    if (jsonMode) {
      const char *argv[] = { arg };
      cmd_bno086_tare(comma > 0 ? 1 : 0, argv);
    } else if (!bno086.available()) {
      Serial.print(F("error:not_available"));
    } else if (bno086TareRaw(comma > 0 && atoi(arg) != 0)) {
      Serial.print(F("ok"));
    } else {
      Serial.print(F("error:tare_failed"));
    }

  } else if (cmd == "bno_clear_tare") {
    if (jsonMode) {
      cmd_bno086_clear_tare();
    } else if (!bno086.available()) {
      Serial.print(F("error:not_available"));
    } else if (bno086ClearTareRaw()) {
      Serial.print(F("ok"));
    } else {
      Serial.print(F("error:clear_tare_failed"));
    }

  } else if (cmd == "bno_save_cal") {
    if (jsonMode) {
      cmd_bno086_save_calibration();
    } else if (!bno086.available()) {
      Serial.print(F("error:not_available"));
    } else if (bno086SaveCalibrationRaw()) {
      Serial.print(F("ok"));
    } else {
      Serial.print(F("error:save_calibration_failed"));
    }

  } else if (cmd.startsWith("bno_set_cal")) {
    // Format: bno_set_cal,<accel 0|1>,<gyro 0|1>,<mag 0|1>
    int firstComma = cmd.indexOf(',');
    if (firstComma > 0) {
      String rest = cmd.substring(firstComma + 1);
      int c2 = rest.indexOf(',');
      int c3 = (c2 > 0) ? rest.indexOf(',', c2 + 1) : -1;
      if (c2 > 0 && c3 > 0) {
        String accelStr = rest.substring(0, c2);
        String gyroStr = rest.substring(c2 + 1, c3);
        String magStr = rest.substring(c3 + 1);
        if (jsonMode) {
          const char *argv[] = { accelStr.c_str(), gyroStr.c_str(), magStr.c_str() };
          cmd_bno086_set_cal(3, argv);
        } else if (!bno086.available()) {
          Serial.print(F("error:not_available"));
        } else if (bno086SetCalRaw(accelStr.toInt() != 0, gyroStr.toInt() != 0, magStr.toInt() != 0)) {
          Serial.print(accelStr.toInt() != 0 ? 1 : 0);
          Serial.print(',');
          Serial.print(gyroStr.toInt() != 0 ? 1 : 0);
          Serial.print(',');
          Serial.print(magStr.toInt() != 0 ? 1 : 0);
        } else {
          Serial.print(F("error:set_cal_failed"));
        }
      } else {
        if (jsonMode) Serial.print(F("{\"bno086\":{\"error\":\"missing_args\"}}"));
        else Serial.print(F("error:missing_args"));
      }
    } else {
      if (jsonMode) Serial.print(F("{\"bno086\":{\"error\":\"missing_args\"}}"));
      else Serial.print(F("error:missing_args"));
    }

  } else if (cmd.startsWith("delay_ms")) {
    int comma = cmd.indexOf(',');
    long ms = (comma > 0) ? atol(cmd.c_str() + comma + 1) : 0;
    if (ms < 0) ms = 0;
    delay(static_cast<uint32_t>(ms));
    if (jsonMode) {
      Serial.print(F("{\"delay_ms\":"));
      Serial.print(ms);
      Serial.print(F("}"));
    } else {
      Serial.print(ms);
    }

  } else if (cmd == "reboot") {
    if (jsonMode) {
      cmd_reboot();
    } else {
      Serial.println(F("reboot"));
      Serial.flush();
      esp_restart();
    }

  } else if (cmd.length() > 0) {
    if (jsonMode) {
      Serial.print(F("{\"error\":\"unknown_command\"}"));
    } else {
      Serial.print(F("error:unknown_command"));
    }
    return false;
  }
  return true;
}
