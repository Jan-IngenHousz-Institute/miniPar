#pragma once

// ---------------------------------------------------------------------------
// Device identity — fixed at build time
// ---------------------------------------------------------------------------
#define DEVICE_PRODUCT_NAME     "MiniPAR"
#define DEVICE_VERSION          "1.1"
// 1.06 — `spec` basic counts switched from per-second to per-millisecond (ams AN000633
// §2.1). `par`/`par_raw` are unchanged: the coefficients rescale with them. A host that
// interprets `spec` values must gate on this version; `hello` reports it.
// 1.07 — JSON-mode `hello` adds "mac"; new INFO identity command (openJII generic
// contract) reporting the eFuse MAC as device_id. No measurement output changed.
// From 1.7.0 (= 1.07) the version is semver from the release tag, injected by
// tools/version.py; edit nothing here to release.
#ifndef MINIPAR_FW_VERSION
#define MINIPAR_FW_VERSION "0.0.0-dev"
#endif
#define DEVICE_FIRMWARE_VERSION_STR  MINIPAR_FW_VERSION

// device ID is a unique identifier for the device, derived from the the MAC address

// Sentinel appended to every JSON output frame (CRC-like footer)
#define DEVICE_FRAME_FOOTER     "7A1E3AA1"

// ---------------------------------------------------------------------------
// Hardware / communication
// ---------------------------------------------------------------------------
#define DEVICE_SERIAL_BAUD      115200
#define DEVICE_I2C_SDA_PIN      3
#define DEVICE_I2C_SCL_PIN      4
#define DEVICE_STATUS_LED_PIN   10

// ---------------------------------------------------------------------------
// Configurable parameters — stored in NVS; these are the compile-time defaults
// ---------------------------------------------------------------------------
#define DEVICE_DEFAULT_NAME     "NoName"
#define DEVICE_NAME_MAX_LEN     20
