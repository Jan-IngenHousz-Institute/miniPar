#pragma once

// ---------------------------------------------------------------------------
// Device identity — fixed at build time
// ---------------------------------------------------------------------------
#define DEVICE_PRODUCT_NAME     "MiniPAR"
#define DEVICE_VERSION          "1.1"
#define DEVICE_FIRMWARE_VERSION      1.05f
#define DEVICE_FIRMWARE_VERSION_STR  "1.05"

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
// BNO086 IMU (optional) — bus interface & pin configuration
// ---------------------------------------------------------------------------
// PCB rev 1.3 and 1.4 (KiCad/miniParMain, U6) wire the BNO086 on SPI. Set
// BNO086_USE_SPI to 0 to fall back to I2C on DEVICE_I2C_SDA_PIN /
// DEVICE_I2C_SCL_PIN for older boards; bno086_api.cpp branches on this define.
#define BNO086_USE_SPI 1

// I2C address (I2C mode only): SA0 low = 0x4A, high = 0x4B.
#define BNO086_I2C_ADDRESS 0x4B

// SPI pins, the same on rev 1.3 and rev 1.4 (ESP8685 U8 <-> BNO08X U6). These
// don't match the ESP32-C3 Arduino default SPI pins (SCK=4 is I2C SCL here), so
// bno086_api.cpp calls SPI.begin() with them explicitly.
#define BNO086_SPI_SCK_PIN   7   // U8.13 MTDO/GPIO7 -> U6.19 H_SCL/SCK
#define BNO086_SPI_MISO_PIN  5   // U8.10 MTDI/GPIO5 -> U6.20 H_MISO
#define BNO086_SPI_MOSI_PIN  6   // U8.12 MTCK/GPIO6 -> U6.17 H_MOSI
#define BNO086_SPI_CS_PIN    8   // U8.14 GPIO8      -> U6.18 H_CSN (rev 1.4: R11 pull-up)
// PS0/WAKE (PS1 is tied to 3V3). PS0 must be high from before the BNO's reset
// until its first INT to select SPI (BNO08X datasheet p. 18), and it's the
// active-low WAKE input afterwards, so the firmware holds it high.
#define BNO086_SPI_WAKE_PIN  2   // U8.6 GPIO2       -> U6.6 PS0/WAKE (rev 1.4: R10 pull-up)

// ---------------------------------------------------------------------------
// Pins that differ between board revisions, by firmware interface
// ---------------------------------------------------------------------------
// The interface number changes only when a chip or connector moves to another
// ESP pin; BOM-only and layout-only revisions keep it. Each unit stores its
// interface at bring-up (set_board,<tag>,<interface>; see board_config.h). A
// unit with nothing stored runs interface 2. The table is in board_config.cpp.

// Interface 1 = PCB rev 1.3. BNO NRST only goes to jumper JP3 + R15, not to
// the ESP, so the firmware can't hardware-reset the chip (-1).
#define BNO086_IF1_INT_PIN    21  // U8.24 U0TXD/GPIO21 -> U6.14 H_INTN
#define BNO086_IF1_RESET_PIN  -1

// Interface 2 = PCB rev 1.4. INT moved to GPIO0; GPIO20/21 now go to J1
// (UART0 flasher). BNO NRST is on the BOOT net with GPIO9, R12 pull-up, JP1
// and J1 pin 1, so entering download mode also resets the BNO. GPIO9 is the
// ESP's boot strap: the firmware only pulls it low (open-drain) and never
// drives it high.
#define BNO086_IF2_INT_PIN     0  // U8.4 GPIO0 -> U6.14 H_INTN
#define BNO086_IF2_RESET_PIN   9  // U8.15 GPIO9/BOOT -> U6.11 NRST

// ---------------------------------------------------------------------------
// Configurable parameters — stored in NVS; these are the compile-time defaults
// ---------------------------------------------------------------------------
#define DEVICE_DEFAULT_NAME     "NoName"
#define DEVICE_NAME_MAX_LEN     20
