#pragma once

#include <Arduino.h>

// Which board this unit is, stored in NVS at bring-up:
//
//   set_board,miniPar-rev1.4,2
//
// The tag is the hardware release (miniPar-rev1.4, later miniPar-rev1.4.1 for a
// parts-only change). The firmware interface number says which pin map the
// board needs; it changes only when a chip or connector moves to another ESP
// pin. The firmware picks pins by the interface alone, never by the tag.
//
// Nothing stored: interface 2 (PCB rev 1.4), the current board. Rev 1.3 units
// mostly have no BNO fitted; on one that does, store interface 1
// (set_board,miniPar-rev1.3,1). An interface this firmware doesn't know (a
// newer board running older firmware): the board-specific pins are left alone
// and the BNO is not started.

constexpr uint8_t kBoardInterfaceDefault = 2;
constexpr size_t  kBoardTagMaxLen        = 31;

// The pins that differ between interfaces. -1 = not wired to the ESP.
struct BoardPins {
  int8_t bno_int;   // BNO H_INTN
  int8_t bno_reset; // BNO NRST; pulled low open-drain only (it can be a boot strap)
};

// Reads tag and interface from NVS. Call once in setup(), before initBno086().
void boardLoad();
// One line for the boot log, e.g. "Board miniPar-rev1.4, interface 2".
void boardPrintBanner();

// The values read at boot; set_board changes them only after a reboot.
const char *boardTag();         // "" when none is stored
uint8_t boardInterface();
bool boardInterfaceStored();    // false: running on the default
bool boardInterfaceKnown();     // this firmware has a pin map for it
const BoardPins *boardPins();   // nullptr when the interface is unknown

// Validates and stores tag and interface for the next boot. Tag: 1-31 chars of
// A-Z a-z 0-9 . - _ ; interface: 1-255.
enum class BoardSetResult : uint8_t { Ok, BadTag, BadInterface, StoreFailed };
BoardSetResult boardSet(const char *tag, long interface);
const char *boardSetResultKey(BoardSetResult result);
// True when `interface` has a pin map in this firmware.
bool boardInterfaceIsKnown(long interface);
