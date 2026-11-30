# Mini PAR meter - minimum tool to get a good numerical sense of light intensity


![vis](./KiCad/miniPAR.png)



# Commands

Commands are sent as plain text terminated with `\n`. JSON mode is also supported — send a valid JSON object and the device will respond in JSON.

* `hello`
    - Response: `MiniPAR,1.1,1.7.1` (plain: product, hardware version, firmware version) / `{"device":"MiniPAR","version":"1.1","mac":"58:CF:79:12:34:56"}` (JSON, inside a protocol frame; `version` is the hardware version, the JSON form does not report firmware)
    - Since firmware 1.07 the JSON form carries `mac`: the ESP32 eFuse MAC, uppercase, colon-separated, byte zero first. The plain form is unchanged, so tools that split it on commas keep working.
* `{"command":"INFO"}` (or `info` in plain mode)
    - Identity for openJII (generic-device contract, firmware 1.07+), one line in both modes: `{"status":"success","data":{"device_name":"NoName","device_type":"minipar","device_id":"58:CF:79:12:34:56","firmware_version":"1.7.1"}}`
    - `device_name` is the name saved with `set_name`; `device_id` is the same MAC as `hello`'s `mac`. openJII registers a MiniPAR by family plus this MAC, in the same form the Ambit reports.
* `reboot`
    - Restarts the device. Prints boot info ending with `Ready`.
* `delay_ms,<value>`
    - Example: `delay_ms,500`
    - Blocks for `<value>` milliseconds, then responds with the delay value: `500` (plain) / `{"delay_ms":500}` (JSON). Missing/negative value is treated as `0`.
* `battery`
    - Response: `NaN` (plain) / `{"battery":"NaN"}` (JSON)
    - Battery measurement not yet implemented.
* `i2c_scan`
    - Response: comma-separated list of I2C addresses that ACK (e.g. `0x39`)
* `spec[,<count>]`
    - Response: `{"spectrometer":{"model":"AS7341","channels":{"f1_415":1.2345,"f2_445":6.7890,...},"par":123.45}}` (JSON) / `model,ch0,ch1,...,par` (plain)
    - Returns **basic counts** per channel: `raw_reading / gain / integration_time_ms` (counts per millisecond per gain unit). Values are comparable across different gain and integration-time settings.
    - ⚠️ Firmware ≤ 1.05 divided by the integration time in **seconds**, so these values were 1000× larger. Check `hello`'s firmware version if you interpret them.
    - Also includes the calculated PAR value (same as the `par` command), computed from this same reading.
    - `<count>` repeats the measurement that many times (omit, or `1`, for a single reading); each reading is printed as soon as it's taken. With `<count> > 1`: JSON response becomes an array of the single-reading objects (`[{"spectrometer":{...}},{"spectrometer":{...}},...]`); plain response is the single-reading lines joined with `;` on one line.
* `spec_raw`
    - Response: same format as `spec` but raw unscaled integer counts (no normalization applied).
* `spec_flash,<mA>`
    - Example: `spec_flash,10`
    - Dark read → LED on → lit read. Response: `dark:<values>;lit:<values>;diff:<values>` (plain).
* `spec_set_atime,<0-255>`
    - Set spectrometer ATIME integration register. Response: the value set.
* `spec_set_astep,<0-65534>`
    - Set spectrometer ASTEP register. Response: the value set.
* `spec_set_gain,<0-10 (AS7341) | 0-12 (AS7343)>`
    - Set spectrometer gain index. Response: the value set.
* `spec_status` or `status`
    - Response: `model=<name>,available=<0|1>,atime=<val>,astep=<val>,gain=<val>` (plain)
* `set_led,<mA>`
    - Example: `set_led,20`
    - Response: `{"spectrometer":{"led_current_ma":20}}` (JSON) / actual mA set (plain)
    - LED current capped at 20 mA.
* `par[,<count>]`
    - Response: `123.45`
    - PAR value in µmol/m²/s, scaled by linear calibration: `y = a·par_raw + b`
    - `<count>` repeats the measurement that many times (omit, or `1`, for a single reading); each reading is printed as soon as it's taken. With `<count> > 1`: JSON response becomes an array (`[{"par":1.2},{"par":3.4},...]`); plain response is the values joined with `;` on one line.
* `par_raw`
    - Response: `1.23`
    - Weighted dot product of **basic counts** (raw / gain / integration_time_ms) and per-channel PAR coefficients. Independent of gain and integration-time settings.
* `cal_par_slope,<value>`
    - Example: `cal_par_slope,10.0`
    - Response: `{"calibration":{"slope":10.0}}`
    - Set the `a` coefficient for `y = ax + b` scaling. Persisted to NVS.
* `cal_par_intercept,<value>`
    - Example: `cal_par_intercept,2.3`
    - Response: `{"calibration":{"intercept":2.3}}`
    - Set the `b` coefficient for `y = ax + b` scaling. Persisted to NVS.
* `get_cal_par`
    - Response: `{"calibration":{"slope":10.0,"intercept":2.3}}` (JSON) / `slope=10.0,intercept=2.3` (plain)
    - Get the current `a` (slope) and `b` (intercept) coefficients for `y = ax + b` scaling.
* `set_spec_coeff,<channel>,<value>`
    - Example: `set_spec_coeff,0,0.614975`
    - Response: `{"spectrometer_coeff":{"channel":0,"value":0.614975}}`
    - Set per-channel PAR coefficient (channel 0–17). Coefficients are applied to **basic counts** (raw / gain / integration_time_ms), so they must account for the desired normalization. Persisted to NVS.
    - Default coefficients are pre-scaled for the default AS7341 settings (ATIME=100, ASTEP=999, GAIN=2×); re-derive from calibration if defaults are changed.
    - Since firmware 1.06 these are per-millisecond basic counts, matching `basic_counts()` in [new_calibration_miniPAR/as7341_calibrate.py](new_calibration_miniPAR/as7341_calibrate.py) — upload host-fitted coefficients directly, with no factor of 1000. Coefficients written by an earlier firmware are rescaled once on the first 1.06 boot.
* `get_spec_coeff`
    - Response: `{"spectrometer_coeffs":{"channels":{"0":0.614975,"1":0.053037,...}}}`
    - Get all 18 per-channel PAR coefficients.
* `get_spec_coeff,<channel>`
    - Example: `get_spec_coeff,0`
    - Response: `{"spectrometer_coeff":{"channel":0,"value":0.614975}}`
    - Get a specific per-channel PAR coefficient.
* `set_name,<string>`
    - Response: `{"device_name":"MyDevice"}`
    - Set custom device name. Persisted to NVS.
* `get_name`
    - Response: `{"device_name":"MyDevice"}`
    - Get current device name.

## BME280 (optional temperature/pressure/humidity sensor)

Detected automatically at boot (I2C address `0x76` or `0x77`); all commands below respond with `error:not_available` (plain) / `{"bme280":{"error":"not_available"}}` (JSON) if no BME280 is fitted. Temperature, pressure, and humidity are all enabled by default, at the highest oversampling (x16), IIR filter off, one-shot read mode.

* `bme_status`
    - Response (plain): `continuous=<0|1>,continuous_active=<0|1>,temp_comp=<value>,temp_en=<0|1>,temp_osrs=<0-5>,press_en=<0|1>,press_osrs=<0-5>,hum_en=<0|1>,hum_osrs=<0-5>,iir=<0-4>`
    - Response (JSON): `{"bme280_status":{"available":true,"continuous_mode":false,"continuous_active":false,"temperature_compensation_c":0.00,"temperature":{"enabled":true,"oversampling":5},"pressure":{"enabled":true,"oversampling":5},"humidity":{"enabled":true,"oversampling":5},"iir_filter":0}}`
* `bme_set_temp_enable,<0|1>`
    - Enable/disable temperature in `bme_get_tph` output. Temperature is still sampled internally regardless (pressure/humidity compensation depend on it) — this only affects reporting.
* `bme_set_press_enable,<0|1>`
    - Enable/disable pressure in `bme_get_tph` output.
* `bme_set_hum_enable,<0|1>`
    - Enable/disable humidity in `bme_get_tph` output.
* `bme_set_temp_oversample,<0-5>`
    - Oversampling: `0`=off (clamped to `1`, since temperature must always be sampled), `1`=x1, `2`=x2, `3`=x4, `4`=x8, `5`=x16 (default).
* `bme_set_press_oversample,<0-5>`
    - Same scale as above; `0`=channel skipped by the sensor.
* `bme_set_hum_oversample,<0-5>`
    - Same scale as above; `0`=channel skipped by the sensor.
* `bme_set_iir,<0-4>`
    - IIR filter coefficient: `0`=off (default), `1`=x2, `2`=x4, `3`=x8, `4`=x16.
* `bme_set_continuous,<0|1>`
    - `0` (default) = one-shot: every `bme_get_tph` call takes its own forced-mode measurement.
    - `1` = continuous: the chip free-runs in normal mode; `bme_get_tph` blocks only on the first call after enabling (waiting for that first conversion), then returns whatever the chip's background cycle last produced.
* `bme_set_temp_comp,<value>`
    - Set the temperature compensation offset in °C, added to every raw temperature reading (and folded into the pressure/humidity compensation math) to null out self-heating bias. Persisted to NVS.
* `bme_get_temp_comp`
    - Response: current temperature compensation offset in °C.
* `bme_get_tph[,<count>]` (alias: `tph[,<count>]`)
    - Response (plain): `<temperature_c>,<pressure_hpa>,<humidity_pct>` — positional CSV, blank field for a disabled channel.
    - Response (JSON): `{"bme280":{"temperature_c":23.45,"pressure_hpa":1013.25,"humidity_pct":45.20}}` — `null` for a disabled channel.
    - Behavior depends on `bme_set_continuous`: one-shot mode (default) takes a fresh forced-mode reading every call; continuous mode waits for the first conversion only on the first call after being enabled, then returns the most recent free-running reading on every call after that.
    - `<count>` repeats the measurement that many times (omit, or `1`, for a single reading); each reading is printed as soon as it's taken. With `<count> > 1`: JSON response becomes an array of the single-reading objects; plain response is the single-reading CSV rows joined with `;` on one line.


# Status LED (GPIO 10)

The LED on GPIO 10 provides a visual indication of spectrometer state:

| LED state | Meaning |
|-----------|---------|
| Off | No spectrometer detected at boot |
| Solid on | Spectrometer detected, all channels within range |
| Blinking 20 Hz | At least one spectrometer channel is saturated |

Saturation is checked automatically on every spectrometer read (`spec`, `spec_raw`, `par`, `par_raw`, etc.). The LED returns to solid-on as soon as the next read finds all channels within range. Reduce gain or integration time (`spec_set_gain`, `spec_set_atime`, `spec_set_astep`) to clear saturation.


# Protocol

* Command terminator: `\n` (`\r` is ignored)
* PAR units: µmol/m²/s
* **Basic counts**: `raw_reading / gain / integration_time_ms`, where `integration_time_ms = (ATIME+1) × (ASTEP+1) × 2.78e-3 ms`. Used by `spec`, `par`, and `par_raw` — values are gain/integration-time independent. This is the ams AN000633 §2.1 convention; firmware ≤ 1.05 used seconds instead, see [CALIBRATION.md](new_calibration_miniPAR/CALIBRATION.md#units-migration-firmware-105--106).
* **Default AS7341 settings**: ATIME=100, ASTEP=999, GAIN=2× (integration time ≈ 280.8 ms). Per-channel PAR coefficients stored in NVS are calibrated for basic counts at these defaults.


# Building and releasing firmware

`tools/build_release_assets.sh` builds the PlatformIO environment and puts flashable assets in `dist/`: `minipar-fw-v<version>.bin` (application, 0x10000), `bootloader.bin` (0x0), `partitions.bin` (0x8000), `boot_app0.bin` (0xe000) and `manifest.json` with offsets and SHA-256 hashes.

The firmware version is semver and nobody edits it by hand. `Firmware/tools/version.py` injects it at build time, and it is what plain `hello`, INFO and the measurement frame's `device_firmware` report. Releases are cut by [semantic-release](https://semantic-release.gitbook.io/) from the commit history, the same way as the Ambit and Ambyte firmware. Firmware 1.07 corresponds to v1.7.0. Until 1.07 `device_firmware` was a bare JSON number (`1.07`); from 1.7.1 it is a string (`"1.7.1"`).

* **PR titles are [Conventional Commits](https://www.conventionalcommits.org/)**, for example `fix(firmware): debounce the button`. PRs merge by squash only, must be up to date with `main`, and become one commit with the PR title as subject and the PR body as message. The title decides the release: `feat` gives a minor release, `fix`, `perf` and `revert` a patch, `feat!:` or a `BREAKING CHANGE:` line in the PR body a major. `docs`, `chore`, `ci`, `build`, `refactor`, `style` and `test` do not release. Do not edit the commit message in the merge dialog: the build was made for the title and body as they are.
* **Every PR** runs `.github/workflows/pr.yml` with a read-only token: the `Validate PR title` check, then `Build firmware`, which previews the version merging would publish (shown in the run summary), builds with that version and uploads `dist/` as an artifact for testing. Editing the title or body reruns it.
* **Merging to `main`** runs `.github/workflows/release.yml`. When the merged commits call for a release and something under `Firmware/` or `tools/build_release_assets.sh` changed since the last tag, it builds the merged commit with that version, checks the assets (`tools/verify_release_assets.py`: file set, flash layout, sizes, hashes, embedded version) and publishes them as GitHub release `v<version>`. A case, PCB or notebook change does not publish an identical binary on its own; it is included in the next firmware release. If publishing fails after the tag was pushed, use **Re-run failed jobs** on that run; if the run is gone, start *Release firmware* by hand with `resume_tag` set to the tag, while that commit is still the head of `main`. Either finishes the draft or creates the missing release; it never deletes or overwrites one. A by-hand run rebuilds the firmware, and builds are not byte-identical, so a draft that already holds files from the failed run is refused: delete those draft files first.
* openJII lists the published releases of this repository as MiniPAR firmware (backend setting `FIRMWARE_REPO_MINIPAR`).

Local build: `PIO="uvx --from platformio pio" tools/build_release_assets.sh`. Without an argument the version is `git describe`, for example `1.7.1-2-gabc1234-dirty`, or `0.0.0-dev` without tags.


FW Design (L. Grabowski, L. Caracciolo),

HW Design (L. Grabowski)
