#include <Preferences.h>
#include <ctype.h>
#include <string.h>
#include "app/board_config.h"
#include "app/device_config.h"

namespace {

constexpr const char *kPrefsNamespace = "board";
constexpr const char *kKeyTag         = "tag";
constexpr const char *kKeyInterface   = "if";

// Pin map per firmware interface; the index is the interface number.
constexpr BoardPins kPins[] = {
  {-1, -1},                                     // 0: not used
  {BNO086_IF1_INT_PIN, BNO086_IF1_RESET_PIN},   // 1: PCB rev 1.3
  {BNO086_IF2_INT_PIN, BNO086_IF2_RESET_PIN},   // 2: PCB rev 1.4
};
constexpr long kHighestKnownInterface = sizeof(kPins) / sizeof(kPins[0]) - 1;

char    s_tag[kBoardTagMaxLen + 1] = "";
uint8_t s_interface = kBoardInterfaceDefault;
bool    s_stored    = false;

bool validTag(const char *tag) {
  const size_t n = strlen(tag);
  if (n == 0 || n > kBoardTagMaxLen) return false;
  for (size_t i = 0; i < n; i++) {
    const unsigned char c = tag[i];
    if (!(isalnum(c) || c == '.' || c == '-' || c == '_')) return false;
  }
  return true;
}

} // namespace

void boardLoad() {
  Preferences prefs;
  // Read-only open fails quietly on a unit that never stored a board; the
  // isKey() calls then return false and the defaults stay.
  prefs.begin(kPrefsNamespace, true);
  s_stored = prefs.isKey(kKeyInterface);
  s_interface = s_stored ? prefs.getUChar(kKeyInterface, kBoardInterfaceDefault)
                         : kBoardInterfaceDefault;
  if (prefs.isKey(kKeyTag)) {
    prefs.getString(kKeyTag, s_tag, sizeof(s_tag));
  } else {
    s_tag[0] = '\0';
  }
  prefs.end();
}

void boardPrintBanner() {
  Serial.print(F("Board "));
  Serial.print(s_tag[0] ? s_tag : "not set");
  Serial.print(F(", interface "));
  Serial.print(s_interface);
  if (!s_stored) Serial.print(F(" (default)"));
  if (!boardInterfaceKnown()) Serial.print(F(" unknown to this firmware: BNO pins left alone"));
  Serial.println();
}

const char *boardTag() { return s_tag; }
uint8_t boardInterface() { return s_interface; }
bool boardInterfaceStored() { return s_stored; }
bool boardInterfaceIsKnown(long interface) {
  return interface >= 1 && interface <= kHighestKnownInterface;
}
bool boardInterfaceKnown() { return boardInterfaceIsKnown(s_interface); }

const BoardPins *boardPins() {
  return boardInterfaceKnown() ? &kPins[s_interface] : nullptr;
}

BoardSetResult boardSet(const char *tag, long interface) {
  if (!tag || !validTag(tag)) return BoardSetResult::BadTag;
  if (interface < 1 || interface > 255) return BoardSetResult::BadInterface;

  Preferences prefs;
  if (!prefs.begin(kPrefsNamespace, false)) return BoardSetResult::StoreFailed;
  const bool ok = prefs.putString(kKeyTag, tag) > 0 &&
                  prefs.putUChar(kKeyInterface, static_cast<uint8_t>(interface)) > 0;
  prefs.end();
  return ok ? BoardSetResult::Ok : BoardSetResult::StoreFailed;
}

const char *boardSetResultKey(BoardSetResult result) {
  switch (result) {
  case BoardSetResult::Ok:           return "ok";
  case BoardSetResult::BadTag:       return "bad_tag";
  case BoardSetResult::BadInterface: return "bad_interface";
  case BoardSetResult::StoreFailed:  return "store_failed";
  }
  return "unknown";
}
