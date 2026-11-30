#include <Wire.h>
#include "app/commands.h"
#include "HWCDC.h"
#include "app/debug_api.h"
#include "app/spectrometer_api.h"
#include "app/as7341_api.h"   // spec_diag bringup accessors — remove with spec_diag
#include "app/bme280_api.h"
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

// The ESP32 eFuse base MAC as the device's hardware identity: uppercase,
// colon-separated, byte zero first. This is the same form as the Ambit's
// trace sensor_id and INFO device_id (ambit trace_v3 format_sensor_id), so
// openJII registers every JII family by one normalized MAC.
// ESP.getEfuseMac() is the Arduino API in both core 2.x and 3.x; the IDF call
// esp_efuse_mac_get_default() moved to esp_mac.h in core 3.x.
static void formatDeviceMac(char out[18]) {
  const uint64_t efuse = ESP.getEfuseMac();
  snprintf(out, 18, "%02X:%02X:%02X:%02X:%02X:%02X",
           static_cast<unsigned>(efuse & 0xFFU),
           static_cast<unsigned>((efuse >> 8) & 0xFFU),
           static_cast<unsigned>((efuse >> 16) & 0xFFU),
           static_cast<unsigned>((efuse >> 24) & 0xFFU),
           static_cast<unsigned>((efuse >> 32) & 0xFFU),
           static_cast<unsigned>((efuse >> 40) & 0xFFU));
}

// INFO: the openJII generic-device identity contract. The platform sends
// {"command":"INFO"} and reads one bare status line; callers end the line.
// device_name is the persisted name (set_name), device_id the MAC above.
// Keep the line short.
static void printInfoLine() {
  char mac[18];
  formatDeviceMac(mac);
  Serial.print(F("{\"status\":\"success\",\"data\":{\"device_name\":\""));
  printJsonSafeString(cmd_get_dev_name());
  Serial.print(F("\",\"device_type\":\"minipar\",\"device_id\":\""));
  Serial.print(mac);
  Serial.print(F("\",\"firmware_version\":\"" DEVICE_FIRMWARE_VERSION_STR "\"}}"));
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
  // Appended after PAR so existing "model,<channels>,PAR,<value>" prefix parsing is
  // unaffected. `spec_raw` is deliberately NOT extended — hosts parse it positionally.
  Serial.print(F(",SAT,"));
  spectrometerPrintSaturation(result);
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
  // Output format frozen: "<model>,<10 channels>" and nothing else. Hosts split on ','
  // and index positionally, so appending a field here breaks them. Saturation for this
  // reading is available from `spec_sat` or `spec`.
  return printRawSpectrometerChannels(result, false);
}

// `spec_sat` — take a reading and report only whether it is usable.
static bool printRawSpectrometerSaturation() {
  if (!spectrometerPrepareLegacyCommand())
    return false;

  SpectrometerResult result;
  if (!spectrometerReadInto(&result)) {
    Serial.print(F("error:read_failed"));
    return false;
  }
  spectrometerPrintSaturation(result);
  Serial.print(F(",full_scale,"));
  Serial.print(spectrometerGetFullScale());
  return true;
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
  // Saturation in either half poisons the difference, so both are carried through.
  diff.sat_mask = dark.sat_mask | lit.sat_mask;
  diff.sat_flags = (uint8_t)(dark.sat_flags | lit.sat_flags);
  for (uint8_t i = 0; i < dark.channel_count; i++) {
    diff.channels[i] = lit.channels[i] > dark.channels[i] ? lit.channels[i] - dark.channels[i] : 0;
  }

  Serial.print(F("dark:"));
  printRawSpectrometerChannels(dark, false);
  Serial.print(F(";lit:"));
  printRawSpectrometerChannels(lit, false);
  Serial.print(F(";diff:"));
  printRawSpectrometerChannels(diff, false);
  // Previously computed and then thrown away, which hid a clipped flash entirely.
  Serial.print(F(";sat:"));
  spectrometerPrintSaturation(diff);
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

// ---------------------------------------------------------------------------
// `spec_diag` — TEMPORARY AS7341 saturation bringup aid.
//
// Dumps the raw status registers around one reading without interpreting them, so the
// ASAT bit positions in STATUS2 can be confirmed on hardware rather than inherited from
// the AS7343 sibling. Follows the same delete-me discipline as AS7343_BRINGUP_RAW_DUMP.
//
// Run under four conditions and compare the bytes:
//   dark / room light / over-driven (LED close, gain 512x) / over-driven violet-blue only
// The last one is decisive: if STATUS (0x93) shows a bit when only F1-F4 clip, then a
// single latched check could replace the per-pass STATUS2 reads in as7341_readInto().
//
// DELETE this command, its dispatch entry, and the as7341_*Diag* accessors once the bit
// positions are confirmed and recorded in as7341_api.cpp.
// ---------------------------------------------------------------------------
static bool printRawSpectrometerDiag() {
  if (!spectrometerPrepareLegacyCommand())
    return false;
  if (spectrometer_model != SpectrometerModel::AS7341) {
    Serial.print(F("error:as7341_only"));
    return false;
  }

  SpectrometerResult result;
  if (!spectrometerReadInto(&result)) {
    Serial.print(F("error:read_failed"));
    return false;
  }

  uint8_t status = 0, status2_low = 0, status2_high = 0, intenab = 0;
  as7341_getLastStatusBytes(&status, &status2_low, &status2_high);
  as7341_readDiagRegister(as7341_intenabRegister(), &intenab);

  Serial.print(F("status=0x"));
  Serial.print(status, HEX);
  Serial.print(F(",status2_low=0x"));
  Serial.print(status2_low, HEX);
  Serial.print(F(",status2_high=0x"));
  Serial.print(status2_high, HEX);
  Serial.print(F(",intenab=0x"));
  Serial.print(intenab, HEX);
  Serial.print(F(",gain="));
  Serial.print(spectrometerGetGain());
  Serial.print(F(",atime="));
  Serial.print(spectrometerGetAtIME());
  Serial.print(F(",astep="));
  Serial.print(spectrometerGetAStep());
  Serial.print(F(",full_scale="));
  Serial.print(spectrometerGetFullScale());
  Serial.print(F(",sat="));
  spectrometerPrintSaturation(result);
  Serial.print(F(",counts:"));
  for (uint8_t i = 0; i < result.channel_count; i++) {
    if (i > 0) Serial.print(',');
    Serial.print(result.channels[i]);
  }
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

// ---------------------------------------------------------------------------
// JSON protocol wrapper
// ---------------------------------------------------------------------------

static bool serial_string_init() {
  char mac_str[18];
  formatDeviceMac(mac_str);

  Serial.print("{\"device_name\":\"" DEVICE_PRODUCT_NAME "\",\"device_version\":\"" DEVICE_VERSION "\",\"device_id\":\"");
  Serial.print(mac_str);
  Serial.print("\",\"device_battery\":\"NaN\",\"device_firmware\":\"" DEVICE_FIRMWARE_VERSION_STR "\",\"sample\":[{\"protocol_id\":\"NaN\",\"set\":[");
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

  // {"command":"INFO"} is an identity query, not a protocol: answer it bare,
  // without the measurement frame.
  if (doc.is<JsonObject>()) {
    const char *command = doc["command"];
    if (command && strcasecmp(command, "INFO") == 0) {
      printInfoLine();
      Serial.print('\n');
      return true;
    }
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
      char mac[18];
      formatDeviceMac(mac);
      Serial.print(F("{\"device\":\"" DEVICE_PRODUCT_NAME "\",\"version\":\"" DEVICE_VERSION "\",\"mac\":\""));
      Serial.print(mac);
      Serial.print(F("\"}"));
    } else {
      Serial.print(F(DEVICE_PRODUCT_NAME "," DEVICE_VERSION "," DEVICE_FIRMWARE_VERSION_STR));
    }

  } else if (cmd.equalsIgnoreCase("info")) {
    // Line-mode alias of {"command":"INFO"}; prints the same JSON line.
    printInfoLine();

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

  } else if (cmd == "spec_sat") {
    if (jsonMode) {
      cmd_spectrometer_saturation();
    } else {
      printRawSpectrometerSaturation();
    }

  } else if (cmd == "spec_diag") {
    // TEMPORARY bringup aid — delete with printRawSpectrometerDiag().
    printRawSpectrometerDiag();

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
