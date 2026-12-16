"""Capture and openJII upload for calibration-spec-par-as7343.ipynb.

The notebook calls get_session() and four Session methods: connect(), measure_loop(),
sync_openjii() and close(). Everything else lives here, so the notebook stays short
enough for an operator to run without reading code.

Instruments
-----------
* miniPAR (ESP32-C3, USB CDC, firmware in ../../Firmware). Read through the firmware's
  JSON mode: one frame returns the counts, the channel names and the saturation verdict
  of the same reading, plus the settings that produced it.
* PAR sensor on the custom TIA: a MicroPython REPL that answers getPAR().
* LR1-B reference spectrometer: USB HID, driven by lr1b.py. Optional.

Measurement
-----------
1. Auto-gain. miniPAR exposure is fixed at ATIME 89 / ASTEP 599 (150 ms per cycle, full
   scale 54 000); only the gain register moves, aiming the AS7343 flicker photodiode (fd_*)
   at 80 % of full scale. The LR1-B exposure is tuned with lr1b.autogain to half of its
   16-bit range.
2. Stability gate. Every instrument is sampled together until the last STABLE_WINDOW
   samples of every miniPAR and of the PAR sensor stay within the tolerance, peak to
   peak. The LR1-B is read in each sample and its last spectrum saved, but it does not
   gate: at long exposures its frames vary 1-2 % while the light holds steady.
3. Gain step. Each miniPAR is read once more one gain step lower and the ratio is saved:
   the steps are not exactly x2 (about 3 % off between 4x and 8x on the bench).
4. Only a stable, unsaturated measurement is written: one JSON record under
   data/measurements/ and one CSV row per miniPAR.

openJII
-------
Records are uploaded as JSON to one upload table per record schema, all in one experiment,
authenticated with a personal API key kept in the OS keychain (Windows Credential Manager). The routes and
error codes follow the open-jii repo at origin/main of 26 Nov 2026.
"""

from __future__ import annotations

import importlib.util as _ilu

_REQUIRED = {'serial': 'pyserial', 'numpy': 'numpy', 'pandas': 'pandas',
             'matplotlib': 'matplotlib'}
_MISSING = [pip for module, pip in _REQUIRED.items() if _ilu.find_spec(module) is None]
if _MISSING:
    raise ImportError(
        f"Missing Python package(s): {', '.join(_MISSING)}. Run  %pip install -r "
        "requirements.txt  in a new cell, restart the kernel, then run the Settings cell again.")

import csv
import getpass
import json
import logging
import math
import os
import re
import time
import uuid
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import serial
from serial.tools import list_ports

try:
    import lr1b
    from lr1b import LR1B
    LR1B_IMPORT_ERROR = None
except Exception as exc:                     # hidapi missing, or lr1b.py not alongside
    lr1b, LR1B, LR1B_IMPORT_ERROR = None, None, exc

try:
    import requests
except ImportError:
    requests = None

try:
    import keyring
except ImportError:
    keyring = None


# =========================================================================================
# Settings
# =========================================================================================

BAUD_RATE = 115200
PRODUCT_NAME = 'MiniPAR'                     # Firmware/include/app/device_config.h
FRAME_FOOTER = '7A1E3AA1'                    # DEVICE_FRAME_FOOTER, ends every JSON reply

# miniPAR exposure. 90 x 600 steps of 2.78 us = 150.1 ms per cycle: a whole number of lamp
# flicker periods at 100 Hz and at 120 Hz. The AS7343 runs 3 cycles per read (18-channel
# SMUX), about 450 ms, inside the firmware's 1 s read timeout. Exposure does not change
# which light saturates (counts and full scale grow together), it only adds resolution:
# with fd near full scale f1_405 gets 12 counts in 50 ms and 36 in 150 ms.
ATIME = 89
ASTEP = 599
START_GAIN = 6                               # 32x; only used for the first measurement
MAX_GAIN = {'AS7343': 12, 'AS7341': 10}      # register limits, commands.cpp
TICK_MS = 2.78e-3

# miniPAR auto-gain: aim the gain reference at GAIN_TARGET of full scale. On the AS7343
# the reference is the fd_* output, the flicker photodiode, which reads about 26x the clear
# channel and so sets the highest usable gain. It must not saturate: on the bench an fd
# overload of 3.7x raised fz_450 by 10 %, nir by 160 % and f1_405 by 210 %. A sensor without
# it (the AS7341) uses its brightest channel. Gain steps are about x2, so the reference
# lands between about 48 % and 95 % (GAIN_CLIP_FRACTION or above counts as clipped).
GAIN_TARGET = 0.8
GAIN_REF_PREFIX = 'fd_'
GAIN_CLIP_FRACTION = 0.95                    # at or above this, treat the reading as clipped
GAIN_NOISE_COUNTS = 30                       # below this the peak is noise, not signal
GAIN_DOWN_STEPS = 4                          # after a clipped reading (x1/16)
GAIN_UP_STEPS = 5                            # after a reading in the noise (x32)
GAIN_MAX_READS = 8
# A saturated AS7343 channel stops one count short of full scale (17 999 of 18 000).
SATURATED_FRACTION = 0.99

# The firmware's bring-up names for outputs 5 and 6 of each cycle are wrong. The AS7343
# datasheet (DS001046 v6-00, CFG20 auto_smux) lists them as 2xVIS, both clear photodiodes
# as one value, and FD, the flicker photodiode.
CHANNEL_RENAMES = {'AS7343': {'vis_tl_': 'clear_', 'vis_br_': 'fd_'}}

# Coverage of the dataset, in umol m-2 s-1. The bands between COVERAGE_RANGE are listed as
# missing until they hold COVERAGE_GOAL measurements.
PAR_BANDS = (0, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 1500, 2300)
COVERAGE_RANGE = (2, 2300)
COVERAGE_GOAL = 10

# Stability gate
STABLE_WINDOW = 4
STABLE_TIMEOUT_S = 60.0
SETTLE_S = 0.10
SATURATION_RETRIES = 1                       # re-gain and retry once if something clips
# A relative tolerance cannot settle near darkness, where a count is a large fraction of
# the signal. A window whose peak-to-peak stays under these floors counts as steady. They
# are guesses at the noise of each sum, not measured values.
TIA_ABS_FLOOR = 0.05                         # PAR units
SPEC_ABS_FLOOR_PER_CHANNEL = 2.0             # miniPAR channel sum: counts x channels

# LR1-B
LR1B_FULL_SCALE = 65535
LR1B_TARGET_FRACTION = 0.5
LR1B_TOLERANCE = 0.25                        # peak accepted between 37.5 % and 62.5 %
LR1B_EXPOSURE_MIN_MS = 0.01
LR1B_EXPOSURE_MAX_MS = 2000.0

# Storage
HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / 'data'
RECORD_SUBDIR = 'measurements'
CSV_PENDING_NAME = 'csv_pending.json'        # records whose CSV rows could not be written yet
# 2: channels clear_*/fd_* (were vis_tl_*/vis_br_*), 150 ms exposure, gain_step added.
SCHEMA = 'minipar-capture/2'

# openJII
OPENJII_API_URL = 'https://api.openjii.org'
OPENJII_WEB_URL = 'https://openjii.org/en-US/platform'
OPENJII_EXPERIMENT_ID = '540abd14-c1bb-4b27-917a-9ba2510ba95c'
OPENJII_TABLE_NAME = 'miniqin_as7343_calibration'
# Records of an older schema keep going to the table that already holds their kind.
OPENJII_OLD_TABLES = {'minipar-capture/1': 'minipar_as7343_calibration'}
OPENJII_BATCH_SIZE = 40                      # about 3 MB per upload
KEYRING_SERVICE, KEYRING_USER = 'openjii', 'api-key'   # same entry as the get-data tool


# =========================================================================================
# Errors
# =========================================================================================

class InstrumentError(RuntimeError):
    """An instrument did not answer as expected. The message says what to do."""


class ReplyLost(InstrumentError):
    """A miniPAR reply did not arrive whole. Asking again is safe and usually works."""


class MeasurementRefused(RuntimeError):
    """The light is outside what an instrument can measure."""


class OpenJIIError(RuntimeError):
    """openJII could not be reached or refused a request. The message says what to do."""


class KeyRejected(OpenJIIError):
    """openJII answered 401: the API key is missing, expired or revoked."""


# =========================================================================================
# Sensor arithmetic
# =========================================================================================

def gain_multiplier(gain_reg):
    """AS7341/AS7343 GAIN register to multiplier: 0 is 0.5x, n is 2**(n-1)."""
    gain_reg = int(gain_reg)
    return 0.5 if gain_reg == 0 else float(1 << (gain_reg - 1))


def integration_time_ms(atime, astep):
    return (int(atime) + 1) * (int(astep) + 1) * TICK_MS


def full_scale_counts(atime, astep):
    """ADC full scale for this exposure, as spectrometerGetFullScale() computes it."""
    return min(0xFFFF, (int(atime) + 1) * (int(astep) + 1))


_WAVELENGTH_RE = re.compile(r'_(\d{3,4})$')
_NIR_NM = {'AS7343': 855, 'AS7341': 910}


def channel_wavelength(name, model=''):
    """Centre wavelength in nm from a firmware channel name ('f3_475' -> 475), else None."""
    match = _WAVELENGTH_RE.search(name)
    if match:
        return int(match.group(1))
    if name == 'nir':
        return _NIR_NM.get(model)
    return None


# =========================================================================================
# Finding the instruments
# =========================================================================================

def _read_until_quiet(ser, quiet_s=0.35, max_s=2.5):
    """Everything the port sends until it has been silent for `quiet_s`."""
    chunks, deadline, last = [], time.monotonic() + max_s, time.monotonic()
    while time.monotonic() < deadline:
        data = ser.read_all()
        if data:
            chunks.append(data)
            last = time.monotonic()
        elif time.monotonic() - last >= quiet_s:
            break
        time.sleep(0.05)
    return b''.join(chunks).decode(errors='ignore')


def _port_sort_key(port):
    match = re.search(r'(\d+)$', port)
    return (port[:match.start()] if match else port, int(match.group(1)) if match else -1)


def list_serial_ports():
    """USB serial ports. Bluetooth and legacy ports are skipped: opening one can hang."""
    infos = list(list_ports.comports())
    usb = [info.device for info in infos if info.vid is not None]
    return sorted(usb or [info.device for info in infos], key=_port_sort_key)


PORT_BUSY = object()          # probe result: another program holds the port


def _port_busy(exc):
    text = str(exc).lower()
    return any(s in text for s in ('access is denied', 'permission', 'busy', 'in use'))


def probe_minipar(port, timeout=2.0):
    """Firmware banner if `port` is a miniPAR, PORT_BUSY if another program holds it,
    else None.

    CRLF, not bare LF: the miniPAR firmware drops '\\r', but MicroPython's readline only
    accepts '\\r' as Enter, so a bare LF strands 'hello' in the TIA's line buffer.
    """
    try:
        with serial.Serial(port, baudrate=BAUD_RATE, timeout=timeout) as ser:
            ser.dtr = False          # keep the ESP32-C3 out of its ROM downloader
            ser.rts = False
            time.sleep(0.6)
            ser.reset_input_buffer()
            ser.write(b'hello\r\n')
            ser.flush()
            time.sleep(0.4)
            text = _read_until_quiet(ser)
            banner = next((line.strip() for line in text.splitlines()
                           if line.startswith(PRODUCT_NAME)), None)
            if banner is None:
                ser.dtr = True       # a MicroPython board reads deasserted DTR as 'gone'
                ser.rts = True
                time.sleep(0.2)
            return banner
    except (OSError, serial.SerialException) as exc:
        return PORT_BUSY if _port_busy(exc) else None


def _first_float(text):
    for line in text.splitlines():
        token = line.replace('>>>', '').replace('getPAR()', '').strip()
        if token:
            try:
                return float(token)
            except ValueError:
                continue
    return None


def probe_tia(port, timeout=2.0, attempts=2):
    """True if `port` answers getPAR() with a number."""
    for _ in range(attempts):
        try:
            with serial.Serial(port, baudrate=BAUD_RATE, timeout=timeout) as ser:
                ser.dtr = True
                ser.rts = True
                ser.reset_input_buffer()
                ser.reset_output_buffer()
                time.sleep(0.8)
                ser.write(b'getPAR()\r\n')
                ser.flush()
                time.sleep(0.5)
                if _first_float(_read_until_quiet(ser)) is not None:
                    return True
        except (OSError, serial.SerialException):
            return False
    return False


def _parallel(fn, items):
    """{item: fn(item)}, run concurrently; an exception becomes the value."""
    items = list(items)
    if not items:
        return {}
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        futures = {item: pool.submit(fn, item) for item in items}
    out = {}
    for item, future in futures.items():
        try:
            out[item] = future.result()
        except Exception as exc:
            out[item] = exc
    return out


# =========================================================================================
# miniPAR
# =========================================================================================

_FRAME_START = '{"device_name"'
# Bring-up prints such as "[as7343-init] CFG20 ..." or "[spectrometer-debug] ..." are
# println'd mid-frame when they fire (after a reboot, or with -DDEBUG=1).
_FIRMWARE_NOISE_RE = re.compile(r'\[[a-z0-9_]+-[a-z]+\][^\n]*\n?')
_MAC_RE = re.compile(r'^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$')


def parse_frame(text, n_expected):
    """Split a JSON-mode reply into (header, [one output per command]).

    The firmware answers `[{"set":[{"label":...},...]}]` with
    `{"device_name":..,"device_id":<MAC>,"device_firmware":..,"sample":[{"protocol_id":..,
    "set":[<out 1>,<out 2>,...]}]}7A1E3AA1` (commands.cpp, handleJsonProtocol).
    """
    start = text.find(_FRAME_START)
    end = text.find(FRAME_FOOTER, start + 1) if start >= 0 else -1
    if start < 0 or end < 0:
        raise ReplyLost('incomplete reply')
    body = _FIRMWARE_NOISE_RE.sub('', text[start:end]).replace('\r', '').replace('\n', '')
    try:
        data = json.loads(body)
        outputs = data['sample'][0]['set']
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ReplyLost(f'unreadable reply ({exc})') from None
    if len(outputs) != n_expected:
        raise InstrumentError(f'expected {n_expected} answers, got {len(outputs)}')
    header = {key: value for key, value in data.items() if key != 'sample'}
    return header, outputs


@dataclass
class MiniParReading:
    """One spectral reading with the settings that produced it."""

    names: list
    counts: np.ndarray
    model: str
    sat_kind: str
    sat_mask: str
    gain: int
    atime: int
    astep: int

    @property
    def full_scale(self):
        return full_scale_counts(self.atime, self.astep)

    @property
    def peak(self):
        return float(self.counts.max()) if self.counts.size else 0.0

    @property
    def peak_fraction(self):
        return self.peak / self.full_scale if self.full_scale else 0.0

    @property
    def gain_ref_name(self):
        """'fd' when the reading has fd_* outputs, else 'peak'."""
        return GAIN_REF_PREFIX.rstrip('_') if any(n.startswith(GAIN_REF_PREFIX) for n in self.names) \
            else 'peak'

    @property
    def gain_ref(self):
        """The counts auto-gain aims at GAIN_TARGET: the largest fd_*, else the peak."""
        ref = [c for n, c in zip(self.names, self.counts) if n.startswith(GAIN_REF_PREFIX)]
        return float(max(ref)) if ref else self.peak

    @property
    def gain_ref_fraction(self):
        return self.gain_ref / self.full_scale if self.full_scale else 0.0

    @property
    def total(self):
        return float(self.counts.sum())

    @property
    def clipped(self):
        """Firmware flag (analog on the AS7343), or a channel at full scale (digital).

        The counts matter: the AS7343 flag arrives one reading late, so the first
        saturated reading after a good one says 'none' (seen on firmware 1.06).
        """
        return self.sat_kind != 'none' or self.peak_fraction >= SATURATED_FRACTION


def channel_name(name, model=''):
    """What the channel is, from the name the firmware gives it ('vis_br_0' -> 'fd_0')."""
    for old, new in CHANNEL_RENAMES.get(model, {}).items():
        if name.startswith(old):
            return new + name[len(old):]
    return name


def _answer(output, key, who):
    """The dict under `key` in one command's answer, or an InstrumentError naming the problem."""
    if not isinstance(output, dict):
        raise InstrumentError(f'{who}: unexpected answer {output!r}')
    if output.get('error') == 'unknown_command':
        raise InstrumentError(f'{who}: the firmware does not know this command')
    value = output.get(key)
    if value is None:
        inner = next(iter(output.values()), None)
        if isinstance(inner, dict) and 'error' in inner:
            raise InstrumentError(f'{who}: the sensor reported "{inner["error"]}"')
        raise InstrumentError(f'{who}: unexpected answer {output!r}')
    if isinstance(value, dict) and 'error' in value:
        raise InstrumentError(f'{who}: the sensor reported "{value["error"]}"')
    return value


class MiniPar:
    """Persistent connection to one miniPAR."""

    QUIET_S = 0.3            # class attributes so the tests can shorten them
    HANDSHAKE_WAIT_S = 0.3
    OPEN_WAIT_S = 0.3
    STALL_S = 2.0            # silence that means the rest of a reply is stuck; a read takes 0.5 s
    RETRIES = 2              # resync and ask again, then reopen the port and ask again

    def __init__(self, port, ser=None):
        self.port = port
        self.label = f'miniPAR_{port}'
        self.reopenable = ser is None
        self.lost_replies = 0
        self.ser = self._open_port() if ser is None else ser
        try:
            self.ser.write(b'\r\n')  # finish any partial line in the firmware buffer
            self.ser.flush()
            self._drain()
            self.banner = self._handshake()
            if not self.banner:
                raise InstrumentError(f'{port} did not answer as a miniPAR')
            parts = [p.strip() for p in self.banner.split(',')]
            self.firmware = parts[2] if len(parts) > 2 else ''
            header, outputs = self.query(['spec_status'])
            self._update_status(_answer(outputs[0], 'spectrometer_status', port))
            self.device_id = str(header.get('device_id', ''))
            if _MAC_RE.match(self.device_id):
                self.mac = self.device_id.upper().replace('-', ':')
                self.label = f'miniPAR_{self.mac.replace(":", "")}'
            else:
                self.mac = None
        except Exception:
            self.close()
            raise

    def __repr__(self):
        return f'<{self.label} on {self.port}>'

    @property
    def max_gain(self):
        return MAX_GAIN.get(self.model, 10)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    # -- transport ------------------------------------------------------------------------

    def _open_port(self):
        ser = serial.Serial(self.port, baudrate=BAUD_RATE, timeout=0.1)
        ser.dtr = False              # keep the ESP32-C3 out of its ROM downloader
        ser.rts = False
        time.sleep(self.OPEN_WAIT_S)
        return ser

    def _drain(self, max_s=4.0):
        deadline, last = time.monotonic() + max_s, time.monotonic()
        while time.monotonic() < deadline:
            if self.ser.read_all():
                last = time.monotonic()
            elif time.monotonic() - last >= self.QUIET_S:
                return
            time.sleep(0.02)

    def _handshake(self, attempts=4):
        for _ in range(attempts):
            self._drain()
            self.ser.write(b'hello\n')
            self.ser.flush()
            time.sleep(self.HANDSHAKE_WAIT_S)
            for line in self.ser.read_all().decode(errors='ignore').splitlines():
                if line.startswith(PRODUCT_NAME):
                    return line.strip()
        return None

    def _read_until(self, marker, timeout):
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        buf = bytearray()
        while True:
            waiting = self.ser.in_waiting
            chunk = self.ser.read(waiting if waiting else 1)
            if chunk:
                buf += chunk
                last = time.monotonic()
                if marker in buf:
                    return buf.decode(errors='ignore')
            elif time.monotonic() - last > self.STALL_S or time.monotonic() > deadline:
                raise ReplyLost(f'{self.label} on {self.port} stopped in the middle of an '
                                'answer' if buf else
                                f'{self.label} on {self.port} did not answer')

    def _resync(self, reopen):
        """Get the miniPAR and this computer back in step after a lost reply."""
        try:
            if reopen and self.reopenable:
                self.ser.close()
                self.ser = self._open_port()
            self._handshake()
            self._drain()
        except (OSError, serial.SerialException) as exc:
            raise InstrumentError(
                f'{self.label} on {self.port} stopped answering ({exc}). Check its USB cable, '
                'then run the Connect cell again.') from None

    def query(self, labels, timeout=None):
        """Run `labels` as one JSON-mode frame; returns (header, [answer per label]).

        About one reply in 90 gets stuck halfway in the miniPAR's USB output (measured on
        firmware 1.06) and only leaves with the next one, after which every answer is one
        behind. So a lost reply is followed by a resync and the same question again. All
        commands used here set an absolute value or read, so repeating them is harmless.
        """
        for attempt in range(self.RETRIES + 1):
            try:
                return self._query_once(labels, timeout)
            except ReplyLost:
                self.lost_replies += 1
                if attempt == self.RETRIES:
                    raise
                self._resync(reopen=attempt > 0)

    def _query_once(self, labels, timeout=None):
        frame = json.dumps([{'set': [{'label': label} for label in labels]}],
                           separators=(',', ':'))
        timeout = 3.0 + 1.2 * len(labels) if timeout is None else timeout
        try:
            self.ser.reset_input_buffer()
            self.ser.write(frame.encode())
            self.ser.flush()
            text = self._read_until(FRAME_FOOTER.encode(), timeout)
        except (OSError, serial.SerialException) as exc:
            raise InstrumentError(
                f'{self.label} on {self.port} stopped answering ({exc}). Check its USB cable, '
                'then run the Connect cell again.') from None
        try:
            return parse_frame(text, len(labels))
        except InstrumentError as exc:
            raise type(exc)(f'{self.label}: {exc}') from None

    # -- commands -------------------------------------------------------------------------

    def _update_status(self, status):
        self.model = str(status.get('model', ''))
        self.available = bool(status.get('available'))
        self.gain = int(status.get('gain', -1))
        self.atime = int(status.get('atime', -1))
        self.astep = int(status.get('astep', -1))

    def _reading(self, spec_out, status_out):
        spec = _answer(spec_out, 'spectrometer', self.label)
        status = _answer(status_out, 'spectrometer_status', self.label)
        channels = spec.get('channels') or {}
        if not channels:
            raise InstrumentError(f'{self.label}: the reading has no channels')
        model = str(spec.get('model', self.model))
        return MiniParReading(
            names=[channel_name(name, model) for name in channels],
            counts=np.array([float(v) for v in channels.values()]),
            model=model, sat_kind=str(spec.get('sat_kind', 'none')),
            sat_mask=str(spec.get('sat_mask', '')), gain=int(status['gain']),
            atime=int(status['atime']), astep=int(status['astep']))

    def configure(self, atime, astep, gain):
        """Set the exposure and gain, then check the saturation-reporting firmware is there.

        Returns the firmware's full scale. Raises InstrumentError if `spec_sat` is unknown
        (old firmware) or the firmware's full scale disagrees with full_scale_counts().
        """
        _, outputs = self.query([f'spec_set_atime,{int(atime)}', f'spec_set_astep,{int(astep)}',
                                 f'spec_set_gain,{int(gain)}', 'spec_status', 'spec_sat'])
        for output in outputs[:3]:
            _answer(output, 'spectrometer_config', self.label)
        self._update_status(_answer(outputs[3], 'spectrometer_status', self.label))
        if (self.atime, self.astep, self.gain) != (int(atime), int(astep), int(gain)):
            raise InstrumentError(f'{self.label}: settings not applied, device reports '
                                  f'atime={self.atime} astep={self.astep} gain={self.gain}')
        if outputs[4].get('error') == 'unknown_command':
            raise InstrumentError(f'{self.label}: firmware {self.firmware} does not report '
                                  'saturation. Flash the current miniPAR firmware.')
        sat = _answer(outputs[4], 'spectrometer_saturation', self.label)
        expected = full_scale_counts(atime, astep)
        if int(sat.get('full_scale', -1)) != expected:
            raise InstrumentError(f'{self.label}: firmware full scale {sat.get("full_scale")} '
                                  f'differs from the expected {expected}')
        return expected

    def sample(self):
        _, outputs = self.query(['spec_raw', 'spec_status'])
        return self._reading(outputs[0], outputs[1])

    def set_gain_and_sample(self, gain):
        """Set the gain and read twice; the second reading is returned.

        The AS7343 saturation flag describes the reading before. Straight after a gain
        change it therefore still reports the old gain: a single read here made auto-gain
        refuse ordinary light as 'Too bright' at 0.5x.
        """
        _, outputs = self.query([f'spec_set_gain,{int(gain)}', 'spec_raw', 'spec_raw',
                                 'spec_status'])
        _answer(outputs[0], 'spectrometer_config', self.label)
        reading = self._reading(outputs[2], outputs[3])
        if reading.gain != int(gain):
            raise InstrumentError(f'{self.label}: asked for gain {gain}, device reports '
                                  f'{reading.gain}')
        self.gain = reading.gain
        return reading


# =========================================================================================
# PAR sensor (TIA) and LR1-B
# =========================================================================================

class TiaRef:
    """Persistent connection to the PAR sensor on the custom TIA (a MicroPython REPL)."""

    label = 'PAR sensor'

    def __init__(self, port, timeout=2.0):
        self.port = port
        self.ser = serial.Serial(port, baudrate=BAUD_RATE, timeout=timeout)
        self.ser.dtr = True
        self.ser.rts = True
        time.sleep(0.8)
        self.ser.reset_input_buffer()

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def par(self, max_lines=8, attempts=2):
        seen = []
        try:
            for _ in range(attempts):
                self.ser.reset_input_buffer()
                self.ser.write(b'getPAR()\r\n')
                self.ser.flush()
                for _ in range(max_lines):
                    raw = self.ser.readline()
                    if not raw:
                        break
                    line = raw.decode(errors='ignore').strip()
                    if not line:
                        continue
                    seen.append(line)
                    token = line.replace('>>>', '').replace('getPAR()', '').strip()
                    if token:
                        try:
                            return float(token)
                        except ValueError:
                            continue
        except (OSError, serial.SerialException) as exc:
            raise InstrumentError(f'The PAR sensor on {self.port} stopped answering ({exc}). '
                                  'Check its USB cable, then run the Connect cell again.') from None
        raise InstrumentError(f'The PAR sensor on {self.port} gave no number (saw {seen!r}). '
                              'Run the Connect cell again.')


class Lr1bRef:
    """The LR1-B, with its exposure held between auto-gains."""

    label = 'LR1-B'
    # lr1b.read_spectrum: "the first frame after an idle period or an exposure change
    # carries accumulated charge and reads high". Samples that follow each other closely
    # skip the flush frame; one after a longer pause takes it.
    FLUSH_AFTER_IDLE_S = 0.5

    def __init__(self):
        # lr1b warns on every connect when the flash calibration does not split into
        # exactly 3 blocks. On unit N 3163 the PRNU and irradiance blocks run together,
        # so the operator would see a red warning each time. Only the wavelength block
        # is used here and wavelength_range checks it; the calibration text saved with
        # each record still says 'irradiance cal: no'.
        level = lr1b.LOGGER.level
        lr1b.LOGGER.setLevel(logging.ERROR)
        try:
            self.spec = LR1B.discover(full_scale=LR1B_FULL_SCALE)
        finally:
            lr1b.LOGGER.setLevel(level)
        self.exposure_ms = float(self.spec.parameters.exposure_time_ms)
        self._last_read_end = 0.0

    @property
    def serial_no(self):
        return self.spec.serial_no

    @property
    def calibration_text(self):
        return str(self.spec.calibration) if self.spec.calibration is not None else ''

    @property
    def wavelength_range(self):
        """(min, max) nm from the factory calibration, or None if it could not be read.

        Without it lr1b falls back to pixel indices, which must never be saved as nm.
        """
        cal = self.spec.calibration
        if cal is None or cal.wavelengths.size < lr1b.N_EFFECTIVE_PIXELS:
            return None
        return float(cal.wavelengths.min()), float(cal.wavelengths.max())

    def close(self):
        try:
            self.spec.close()
        except Exception:
            pass

    def autogain(self):
        try:
            result = lr1b.autogain(
                self.spec, target_counts=LR1B_TARGET_FRACTION * LR1B_FULL_SCALE,
                tolerance=LR1B_TOLERANCE, start_exposure_ms=self.exposure_ms,
                exposure_min_ms=LR1B_EXPOSURE_MIN_MS, exposure_max_ms=LR1B_EXPOSURE_MAX_MS,
                verbose=False)
        except lr1b.SpectrometerError as exc:
            raise InstrumentError(f'LR1-B: {exc}. Run the Connect cell again.') from None
        self.exposure_ms = result.exposure_ms
        self._last_read_end = time.monotonic()
        return result

    def read(self):
        """One spectrum at the held exposure, with a flush frame first after a pause."""
        idle = time.monotonic() - self._last_read_end
        flush = idle > max(self.FLUSH_AFTER_IDLE_S, self.exposure_ms / 1000.0)
        try:
            spectrum = self.spec.read_spectrum(self.exposure_ms, discard_first=flush)
        except lr1b.SpectrometerError as exc:
            raise InstrumentError(f'LR1-B: {exc}. Run the Connect cell again.') from None
        self._last_read_end = time.monotonic()
        return spectrum


# =========================================================================================
# miniPAR auto-gain
# =========================================================================================

@dataclass
class GainResult:
    label: str
    gain: int
    reading: MiniParReading
    reads: int
    # 'dim': below target at the highest gain. 'capped': below target because the next
    # gain up saturates early (analog). 'bright': above target at the lowest gain.
    limit: str = ''


def _gain_clipped(reading):
    """Saturated, or any channel (not only the gain reference) near full scale."""
    return reading.sat_kind != 'none' or reading.peak_fraction >= GAIN_CLIP_FRACTION


def _ideal_gain(reading):
    """The gain that puts the gain reference at GAIN_TARGET, if the response is x2 per step."""
    if reading.gain_ref_fraction <= 0:
        return reading.gain + GAIN_UP_STEPS
    return reading.gain + round(math.log2(GAIN_TARGET / reading.gain_ref_fraction))


def autogain_minipar(dev, start_gain):
    """Move only the gain until the gain reference (fd) sits near GAIN_TARGET.

    Below the 16-bit cap, counts / full scale depend on light x gain and not on the
    exposure, so the gain is the lever. One gain step is x2, so a single correction of
    round(log2(target / fraction)) lands the reference within a factor sqrt(2) of the
    target; the result is the unclipped gain closest to it.

    A clipped gain becomes a ceiling that every later step stays under. The AS7343 can
    flag analog saturation at counts far below full scale, and without the ceiling the
    search would bounce back down and settle at a few percent of range.
    """
    max_gain = dev.max_gain
    gain = min(max(int(start_gain), 0), max_gain)
    ceiling = max_gain + 1                  # lowest gain known to clip
    seen = {}
    reads = 0
    current = None                          # the gain the device is set to
    for _ in range(GAIN_MAX_READS):
        reading = dev.set_gain_and_sample(gain)
        reads += 1
        current = gain
        seen[gain] = reading
        if _gain_clipped(reading):
            if gain == 0:
                raise MeasurementRefused(
                    f'Too bright for {dev.label}, even at the lowest gain (0.5x): '
                    f'{reading.names[int(np.argmax(reading.counts))]} reads '
                    f'{reading.peak_fraction:.0%} of full scale. Dim the light or put a '
                    'neutral-density filter over the sensors.')
            ceiling = min(ceiling, gain)
            best = _best_gain(seen)
            nxt = _ideal_gain(seen[best]) if best is not None else gain - GAIN_DOWN_STEPS
        elif reading.gain_ref < GAIN_NOISE_COUNTS:
            nxt = gain + GAIN_UP_STEPS
        else:
            nxt = _ideal_gain(reading)
        nxt = max(0, min(nxt, ceiling - 1, max_gain))
        if nxt == gain or nxt in seen:
            break
        gain = nxt

    best = _best_gain(seen)
    if best is None:                        # every gain tried clipped; ceiling rules out 0
        raise MeasurementRefused(f'{dev.label}: could not find a gain that does not saturate.')
    reading = seen[best]
    if best != current:
        reading = dev.set_gain_and_sample(best)
        reads += 1
    return GainResult(dev.label, best, reading, reads, _gain_limit(reading, max_gain, ceiling))


def measure_gain_step(dev, counts):
    """The real size of one gain step, from a reading one step away under the same light.

    `counts` are the channel medians of the stable window, in the order of the reading. The
    neighbour is read and then the original gain again; the two readings at the original
    gain are averaged so a slow change of the light cancels. Returns what goes into the
    record, or None if it could not be measured: this never costs a measurement.
    """
    gain = dev.gain
    other = gain - 1 if gain > 0 else gain + 1
    try:
        low = dev.set_gain_and_sample(other)
        back = dev.set_gain_and_sample(gain)
    except InstrumentError:
        return None
    if low.clipped or back.clipped:         # gain 0 with the reference above half of range
        return None
    here = (np.asarray(counts, dtype=float) + back.counts) / 2
    expected = gain_multiplier(gain) / gain_multiplier(other)

    def ratio(prefix):
        mask = np.array([n.startswith(prefix) for n in low.names])
        top, bottom = float(here[mask].sum()), float(low.counts[mask].sum())
        return round(top / bottom / expected, 5) if bottom > 0 else None

    total = float(np.sum(counts))
    return {'gain': other, 'gain_x': gain_multiplier(other),
            'ratio_fd': ratio(GAIN_REF_PREFIX), 'ratio_clear': ratio('clear_'),
            'drift': _finite_or_none(back.total / total - 1 if total > 0 else None, 5),
            'channels': {name: float(v) for name, v in zip(low.names, low.counts)}}


def _best_gain(seen):
    """The unclipped gain whose reference is closest to the target; in darkness, the highest."""
    usable = [g for g, r in seen.items() if not _gain_clipped(r)]
    if not usable:
        return None

    def distance(g):
        fraction = seen[g].gain_ref_fraction
        return abs(math.log2(fraction / GAIN_TARGET)) if fraction > 0 else math.inf

    return min(usable, key=lambda g: (distance(g), -g))


def _gain_limit(reading, max_gain, ceiling):
    low, high = GAIN_TARGET / math.sqrt(2), GAIN_TARGET * math.sqrt(2)
    fraction = reading.gain_ref_fraction
    if fraction < low and reading.gain >= max_gain:
        return 'dim'
    # Capped only when the next gain clipped although its counts, x2, would still have
    # been below full scale: an early analog clip. A normal x2 step past full scale with
    # the reference at 47-57 % is not reported.
    if (fraction < low and reading.gain == ceiling - 1
            and 2 * reading.peak_fraction < GAIN_CLIP_FRACTION):
        return 'capped'
    if reading.gain <= 0 and fraction > high:
        return 'bright'
    return ''


# =========================================================================================
# Stability gate
# =========================================================================================

def _spread(values, abs_floor):
    """(peak-to-peak relative to the window mean, whether it is within the absolute floor)."""
    a = np.asarray(values, dtype=float)
    ptp = float(np.ptp(a))
    mean = float(np.mean(np.abs(a)))
    return (ptp / mean if mean > 1e-12 else math.inf), ptp <= abs_floor


@dataclass
class StabilityResult:
    stable: bool
    clipped_by: str | None
    n_samples: int
    elapsed_s: float
    window: int
    spreads: dict                     # instrument name -> relative spread (inf: window not full)
    within: dict                      # checked instrument name -> bool (no LR1-B)
    minipar_window: dict              # label -> [MiniParReading]
    tia_window: list
    lr1b_last: object                 # lr1b.Spectrum or None
    histories: dict                   # instrument name -> [total per sample]


def _gather(futures):
    """Wait for every future, then raise the first error. No instrument is left mid-command."""
    results, errors = {}, []
    for key, future in futures.items():
        try:
            results[key] = future.result()
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise errors[0]
    return results


def wait_for_stability(devices, tia, lr1b_ref, tol, window=None, timeout_s=None,
                       settle_s=None, on_sample=None):
    """Sample every instrument together until every miniPAR and the PAR sensor hold within
    `tol` over `window` samples.

    The LR1-B is read in each sample, so its last spectrum belongs to the window, and its
    spread is reported, but it does not gate. Stops early, with `clipped_by` set, the
    moment a miniPAR or the LR1-B clips.
    """
    window = STABLE_WINDOW if window is None else window
    timeout_s = STABLE_TIMEOUT_S if timeout_s is None else timeout_s
    settle_s = SETTLE_S if settle_s is None else settle_s
    expected = {d.label: (d.gain, d.atime, d.astep) for d in devices}
    dev_hist = {d.label: deque(maxlen=window) for d in devices}
    histories = {d.label: [] for d in devices}
    tia_hist = deque(maxlen=window)
    lr1b_hist = deque(maxlen=window)
    if tia is not None:
        histories[TiaRef.label] = []
    if lr1b_ref is not None:
        histories[Lr1bRef.label] = []
    spreads = {name: math.inf for name in histories}
    within = {name: False for name in histories if name != Lr1bRef.label}
    lr1b_last, clipped_by, stable, n = None, None, False, 0
    t0 = time.monotonic()

    workers = max(1, len(devices) + (tia is not None) + (lr1b_ref is not None))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            # Everything is submitted before anything is awaited, so one sample describes
            # one moment of light rather than a sweep.
            futures = {}
            if tia is not None:
                futures[TiaRef.label] = pool.submit(tia.par)
            if lr1b_ref is not None:
                futures[Lr1bRef.label] = pool.submit(lr1b_ref.read)
            for dev in devices:
                futures[dev.label] = pool.submit(dev.sample)
            results = _gather(futures)
            n += 1

            for dev in devices:
                reading = results[dev.label]
                if (reading.gain, reading.atime, reading.astep) != expected[dev.label]:
                    raise InstrumentError(
                        f'{dev.label}: settings changed during the measurement (the miniPAR '
                        'may have restarted). Run the Connect cell again.')
                dev_hist[dev.label].append(reading)
                histories[dev.label].append(reading.total)
                if reading.clipped and clipped_by is None:
                    clipped_by = dev.label
            if tia is not None:
                value = float(results[TiaRef.label])
                tia_hist.append(value)
                histories[TiaRef.label].append(value)
            if lr1b_ref is not None:
                spectrum = results[Lr1bRef.label]
                lr1b_last = spectrum
                total = float(np.sum(spectrum.counts))
                lr1b_hist.append(total)
                histories[Lr1bRef.label].append(total)
                if spectrum.is_saturated and clipped_by is None:
                    clipped_by = Lr1bRef.label
            elapsed = time.monotonic() - t0

            if clipped_by is not None:
                break
            if n >= window:
                for dev in devices:
                    readings = dev_hist[dev.label]
                    floor = SPEC_ABS_FLOOR_PER_CHANNEL * readings[-1].counts.size
                    rel, flat = _spread([r.total for r in readings], floor)
                    spreads[dev.label], within[dev.label] = rel, rel <= tol or flat
                if tia is not None:
                    rel, flat = _spread(tia_hist, TIA_ABS_FLOOR)
                    spreads[TiaRef.label], within[TiaRef.label] = rel, rel <= tol or flat
                if lr1b_ref is not None:            # reported and saved, not checked
                    spreads[Lr1bRef.label] = _spread(lr1b_hist, 0.0)[0]
                stable = all(within.values())
            if on_sample is not None:
                on_sample(n, elapsed, dict(spreads), dict(within))
            if stable or elapsed > timeout_s:
                break
            time.sleep(settle_s)

    return StabilityResult(
        stable=stable, clipped_by=clipped_by, n_samples=n,
        elapsed_s=round(time.monotonic() - t0, 2), window=window, spreads=spreads,
        within=within, minipar_window={k: list(v) for k, v in dev_hist.items()},
        tia_window=list(tia_hist), lr1b_last=lr1b_last, histories=histories)


# =========================================================================================
# Records and storage
# =========================================================================================

def _clean(obj):
    """JSON-safe copy: numpy types to Python, NaN and inf to None."""
    if isinstance(obj, dict):
        return {str(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return _clean(obj.tolist())
    if isinstance(obj, np.generic):
        return _clean(obj.item())
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return obj


def _finite_or_none(value, digits=None):
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    return round(value, digits) if digits is not None else value


def window_median(readings):
    """Median counts per channel over the readings of one stability window."""
    return np.median(np.vstack([r.counts for r in readings]), axis=0)


def build_record(stab, devices, lr1b_ref, stable_tol, note, measurement, gain_steps=None):
    """The complete description of one measurement: what is saved and what goes to openJII.

    `gain_steps` maps a miniPAR label to measure_gain_step()'s result.
    """
    gain_steps = gain_steps or {}
    by_label = {d.label: d for d in devices}
    minipars = []
    for label, readings in stab.minipar_window.items():
        if not readings:
            continue
        dev, last = by_label[label], readings[-1]
        median = window_median(readings)
        peak = float(median.max())
        ref = MiniParReading(last.names, median, last.model, last.sat_kind, last.sat_mask,
                             last.gain, last.atime, last.astep)
        minipars.append({
            'label': label, 'mac': getattr(dev, 'mac', None), 'port': getattr(dev, 'port', ''),
            'firmware': getattr(dev, 'firmware', ''), 'sensor': last.model,
            'gain': last.gain, 'gain_x': gain_multiplier(last.gain), 'atime': last.atime,
            'astep': last.astep, 'tint_ms': round(integration_time_ms(last.atime, last.astep), 3),
            'full_scale': last.full_scale, 'peak_counts': peak,
            'peak_fraction': round(peak / last.full_scale, 4) if last.full_scale else None,
            'gain_target': GAIN_TARGET, 'gain_ref': ref.gain_ref_name,
            'gain_ref_fraction': round(ref.gain_ref_fraction, 4),
            'sat_kind': last.sat_kind, 'sat_mask': last.sat_mask,
            'spread': _finite_or_none(stab.spreads.get(label), 5),
            'gain_step': gain_steps.get(label),
            'channels': {name: float(v) for name, v in zip(last.names, median)},
        })

    tia_par = float(np.median(stab.tia_window)) if stab.tia_window else None
    record = {
        'schema': SCHEMA,
        'measurement_uid': str(uuid.uuid4()),
        'measurement': int(measurement),
        'timestamp': datetime.now().astimezone().isoformat(timespec='seconds'),
        'note': note,
        'stable_tol': stable_tol,
        'stable_window': stab.window,
        'stability_checked': list(stab.within),     # the LR1-B is saved but not checked
        'stable': stab.stable,
        'n_samples': stab.n_samples,
        'elapsed_s': stab.elapsed_s,
        'tia_par': tia_par,
        'tia_spread': _finite_or_none(stab.spreads.get(TiaRef.label), 5),
    }
    spectrum = stab.lr1b_last
    if spectrum is not None and lr1b_ref is not None:
        srt = spectrum.sorted()
        record.update({
            'lr1b_serial': lr1b_ref.serial_no,
            'lr1b_calibration': lr1b_ref.calibration_text,
            'lr1b_exposure_ms': float(spectrum.exposure_ms),
            'lr1b_peak_counts': round(spectrum.peak, 1),
            'lr1b_peak_nm': round(spectrum.peak_wavelength, 2),
            'lr1b_raw_peak': round(spectrum.raw_peak, 1),
            'lr1b_peak_fraction': round(spectrum.raw_peak / spectrum.full_scale, 4),
            'lr1b_dark_offset': round(float(spectrum.dark_offset), 1),
            'lr1b_n_saturated': int(spectrum.n_saturated),
            'lr1b_spread': _finite_or_none(stab.spreads.get(Lr1bRef.label), 5),
            'lr1b_wavelengths_nm': [round(float(w), 3) for w in srt.wavelengths],
            'lr1b_counts': [round(float(c), 1) for c in srt.counts],
        })
    else:
        record.update({key: None for key in (
            'lr1b_serial', 'lr1b_calibration', 'lr1b_exposure_ms', 'lr1b_peak_counts',
            'lr1b_peak_nm', 'lr1b_raw_peak', 'lr1b_peak_fraction', 'lr1b_dark_offset',
            'lr1b_n_saturated', 'lr1b_spread')})
        record.update({'lr1b_wavelengths_nm': [], 'lr1b_counts': []})
    record['minipars'] = minipars
    return _clean(record)


_RECORD_NAME_RE = re.compile(r'_(\d+)\.json$')


def record_dir(data_dir):
    return Path(data_dir) / RECORD_SUBDIR


def next_measurement_number(data_dir):
    numbers = [int(m.group(1)) for p in record_dir(data_dir).glob('*.json')
               if (m := _RECORD_NAME_RE.search(p.name))]
    return max(numbers, default=0) + 1


def _write_json_atomic(path, obj, compact=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as handle:
        if compact:
            json.dump(obj, handle, separators=(',', ':'))
        else:
            json.dump(obj, handle, indent=1)
        handle.write('\n')
    os.replace(tmp, path)


def save_record(record, data_dir):
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    path = record_dir(data_dir) / f'{stamp}_{record["measurement"]:05d}.json'
    _write_json_atomic(path, record)
    return path


def load_records(data_dir):
    """Every saved record, oldest first. A file that cannot be read is skipped with a note."""
    records = []
    for path in sorted(record_dir(data_dir).glob('*.json')):
        try:
            with open(path, encoding='utf-8') as handle:
                record = json.load(handle)
            if record.get('measurement_uid'):
                records.append(record)
        except (OSError, ValueError) as exc:
            print(f'Skipped {path.name}: {exc}')
    records.sort(key=lambda r: r.get('measurement', 0))
    return records


def par_coverage(pars):
    """[(low, high, count)] per PAR band; the last band has no upper end."""
    edges = list(PAR_BANDS) + [math.inf]
    values = [float(v) for v in pars if v is not None and math.isfinite(float(v))]
    return [(lo, hi, sum(lo <= v < hi for v in values)) for lo, hi in zip(edges, edges[1:])]


def coverage_text(pars):
    """Two lines for the operator: measurements per PAR band, and the bands still short."""
    def name(lo, hi):
        return f'{lo:g}-{hi:g}' if math.isfinite(hi) else f'>{lo:g}'

    bands = par_coverage(pars)
    text = 'Measurements per PAR band (umol m-2 s-1): ' + ', '.join(
        f'{name(lo, hi)}: {n}' for lo, hi, n in bands)
    short = [name(lo, hi) for lo, hi, n in bands
             if lo >= COVERAGE_RANGE[0] and hi <= COVERAGE_RANGE[1] and n < COVERAGE_GOAL]
    return text + '\n' + (f'Fewer than {COVERAGE_GOAL} in: {", ".join(short)}.' if short else
                          f'Every band from {COVERAGE_RANGE[0]} to {COVERAGE_RANGE[1]} has at '
                          f'least {COVERAGE_GOAL}.')


CSV_COLUMNS = ['measurement', 'measurement_uid', 'timestamp', 'note', 'stable_tol',
               'tia_par', 'lr1b_exposure_ms', 'lr1b_peak_counts', 'lr1b_peak_nm',
               'lr1b_peak_fraction', 'miniPAR', 'mac', 'port', 'firmware', 'sensor', 'gain',
               'gain_x', 'atime', 'astep', 'tint_ms', 'full_scale', 'peak_fraction',
               'gain_target', 'gain_ref_fraction', 'sat_kind', 'sat_mask', 'spread',
               'gain_step_ratio', 'record_file']


def _csv_header(path):
    try:
        with open(path, newline='', encoding='utf-8') as handle:
            return next(csv.reader(handle), [])
    except OSError:
        return []


def _csv_path(data_dir, sensor, header):
    """measurements_<sensor>_<n>ch.csv; a new suffix if an existing file has other columns."""
    base = f'measurements_{sensor or "unknown"}_{len(header) - len(CSV_COLUMNS)}ch'
    for index in range(1, 100):
        path = Path(data_dir) / (f'{base}.csv' if index == 1 else f'{base}_{index}.csv')
        if not path.exists() or _csv_header(path) == header:
            return path
    raise RuntimeError(f'Too many CSV variants of {base} in {data_dir}')


def append_csv(record, data_dir, record_file):
    """One row per miniPAR, for Excel and pandas. Returns the CSV paths written."""
    written = []
    for mp in record['minipars']:
        names = list(mp['channels'])
        header = CSV_COLUMNS + names
        path = _csv_path(data_dir, mp['sensor'], header)
        row = {
            'measurement': record['measurement'], 'measurement_uid': record['measurement_uid'],
            'timestamp': record['timestamp'], 'note': record['note'],
            'stable_tol': record['stable_tol'], 'tia_par': record['tia_par'],
            'lr1b_exposure_ms': record['lr1b_exposure_ms'],
            'lr1b_peak_counts': record['lr1b_peak_counts'],
            'lr1b_peak_nm': record['lr1b_peak_nm'],
            'lr1b_peak_fraction': record['lr1b_peak_fraction'], 'miniPAR': mp['label'],
            'mac': mp['mac'], 'port': mp['port'], 'firmware': mp['firmware'],
            'sensor': mp['sensor'], 'gain': mp['gain'], 'gain_x': mp['gain_x'],
            'atime': mp['atime'], 'astep': mp['astep'], 'tint_ms': mp['tint_ms'],
            'full_scale': mp['full_scale'], 'peak_fraction': mp['peak_fraction'],
            'gain_target': mp.get('gain_target'),             # absent in older records
            'gain_ref_fraction': mp.get('gain_ref_fraction'),
            'sat_kind': mp['sat_kind'], 'sat_mask': mp['sat_mask'], 'spread': mp['spread'],
            'gain_step_ratio': (mp.get('gain_step') or {}).get('ratio_fd'),
            'record_file': record_file,
        }
        row.update(mp['channels'])
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with open(path, 'a', newline='', encoding='utf-8') as handle:
            writer = csv.DictWriter(handle, fieldnames=header)
            if new:
                writer.writeheader()
            writer.writerow(row)
        if path not in written:
            written.append(path)
    return written


# =========================================================================================
# Display helpers
# =========================================================================================

def _display(obj):
    try:
        from IPython import get_ipython
        from IPython.display import display
        if get_ipython() is not None:
            # Table cells carry instructions; pandas would cut them at 50 characters.
            with pd.option_context('display.max_colwidth', None, 'display.width', 250):
                display(obj)
            return
    except ImportError:
        pass
    with pd.option_context('display.max_colwidth', None, 'display.width', 250):
        print(obj)


def _clear_output():
    try:
        from IPython import get_ipython
        from IPython.display import clear_output
        if get_ipython() is not None:
            clear_output(wait=True)
    except ImportError:
        pass


class _StatusLine:
    """One line of output that is rewritten in place in a notebook, printed elsewhere."""

    def __init__(self, text=''):
        self._handle = None
        try:
            from IPython import get_ipython
            from IPython.display import Pretty, display
            if get_ipython() is not None:
                self._pretty = Pretty
                self._handle = display(Pretty(text), display_id=True)
        except ImportError:
            pass
        if self._handle is None and text:
            print(text)

    def __call__(self, text):
        if self._handle is not None:
            self._handle.update(self._pretty(text))
        else:
            print(text)


def _short(name):
    """'miniPAR_3CDC750C04F4' -> 'miniPAR 04F4'; other names unchanged."""
    if name.startswith('miniPAR_') and len(name) > 12:
        return f'miniPAR {name[-4:]}'
    return name


def _format_progress(n, elapsed, spreads, within, window, tol):
    if n < window:
        return f'Measuring: sample {n} of {window} ({elapsed:.0f} s)'
    waiting = [f'{_short(name)} {spreads[name] * 100:.2f} %'
               for name, ok in within.items() if not ok]
    if not waiting:
        return f'Measuring: all steady after {n} samples ({elapsed:.0f} s)'
    return (f'Measuring: sample {n}, {elapsed:.0f} s. Still changing more than '
            f'{tol * 100:g} %: {", ".join(waiting)}')


# =========================================================================================
# Plots
# =========================================================================================

SURFACE, INK, INK_MUTED, GRID, BAND = '#ffffff', '#1b1b1b', '#6b6b6b', '#e6e6e6', '#dcdcdc'
# Okabe-Ito, fixed order, each hue paired with its own marker. The first three pass the
# colour-blind and contrast checks on white.
DEVICE_COLOURS = ['#0072B2', '#D55E00', '#009E73', '#CC79A7', '#56B4E9', '#E69F00']
DEVICE_MARKERS = ['o', 's', '^', 'D', 'v', 'P']
LR1B_COLOUR = '#7a3fb8'


def _style(ax):
    ax.set_facecolor(SURFACE)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ('top', 'right'):
        ax.spines[side].set_visible(False)
    for side in ('left', 'bottom'):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=INK_MUTED, labelsize=9)
    ax.xaxis.label.set_color(INK_MUTED)
    ax.yaxis.label.set_color(INK_MUTED)
    ax.title.set_color(INK)


def _device_style(index):
    slot = index % len(DEVICE_COLOURS)
    return DEVICE_COLOURS[slot], DEVICE_MARKERS[slot]


# AS7343 broadband filters. A line through them and the narrow F1-F8 zigzags (FY 555 nm
# reads 4x F5 550 nm under white light), so they are drawn as open markers off the line.
_BROAD_CHANNEL_RE = re.compile(r'^(fz|fy|fxl)_')


def _plot_minipars(record, order, ax):
    """Basic counts (counts per gain x ms) against channel wavelength, one line per miniPAR."""
    drawn, broad_drawn = 0, False
    for mp in record['minipars']:
        colour, marker = _device_style(order.get(mp['label'], 0))
        divisor = mp['gain_x'] * mp['tint_ms']
        narrow, broad = [], []
        for name, value in mp['channels'].items():
            nm = channel_wavelength(name, mp['sensor'])
            if nm is not None:
                (broad if _BROAD_CHANNEL_RE.match(name) else narrow).append((nm, value / divisor))
        if not narrow and not broad:
            continue
        label = _short(mp['label'])
        if narrow:
            narrow.sort()
            ax.plot([p[0] for p in narrow], [p[1] for p in narrow], linewidth=2, marker=marker,
                    markersize=6, color=colour, label=label)
        if broad:
            broad.sort()
            ax.plot([p[0] for p in broad], [p[1] for p in broad], linestyle='none',
                    marker=marker, markersize=8, markerfacecolor='none', markeredgewidth=1.6,
                    color=colour, label=None if narrow else label)
            broad_drawn = True
        drawn += 1
    ax.set_xlabel('channel wavelength (nm)')
    ax.set_ylabel('counts / (gain x ms)')
    ax.set_title('miniPAR channels' + (', open: broad FZ FY FXL' if broad_drawn else ''),
                 fontsize=11, loc='left')
    if drawn > 1:
        ax.legend(frameon=False, fontsize=8, labelcolor=INK)
    _style(ax)


def _plot_lr1b(record, ax):
    if not record.get('lr1b_counts'):
        ax.text(0.5, 0.5, 'no LR1-B connected', ha='center', va='center',
                transform=ax.transAxes, color=INK_MUTED)
        ax.set_axis_off()
        return
    wl = np.asarray(record['lr1b_wavelengths_nm'])
    counts = np.asarray(record['lr1b_counts'])
    ax.axvspan(400, 700, color=GRID, alpha=0.6, lw=0, zorder=0)
    ax.plot(wl, counts, linewidth=1.3, color=DEVICE_COLOURS[0], zorder=2)
    ax.set_xlim(wl.min(), wl.max())
    ax.set_xlabel('wavelength (nm), PAR band shaded')
    ax.set_ylabel('counts above baseline')
    ax.set_title(f"LR1-B at {record['lr1b_exposure_ms']:g} ms, peak "
                 f"{record['lr1b_peak_fraction']:.0%} of range", fontsize=11, loc='left')
    _style(ax)


def _plot_convergence(stab, tol, order, ax):
    """Each instrument's samples as % deviation from its last sample."""
    def deviation(seq):
        a = np.asarray(seq, dtype=float)
        return (a / a[-1] - 1.0) * 100 if len(a) and abs(a[-1]) > 1e-12 else a * 0.0

    n = stab.n_samples
    kept = min(stab.window, n)
    if kept > 1:
        ax.axvspan(n - kept + 1, n, color=BAND, alpha=0.55, zorder=0,
                   label=f'last {kept} samples')
    ax.axhspan(-tol * 100, tol * 100, color=DEVICE_COLOURS[0], alpha=0.07, zorder=0,
               label=f'limit +/-{tol * 100:g} %')
    for name, series in stab.histories.items():
        if not series:
            continue
        x = np.arange(1, len(series) + 1)
        if name == TiaRef.label:
            ax.plot(x, deviation(series), linewidth=2.2, linestyle=(0, (6, 3)), color=INK,
                    label=name, zorder=4)
        elif name == Lr1bRef.label:
            ax.plot(x, deviation(series), linewidth=2.2, linestyle=(0, (2, 2)),
                    color=LR1B_COLOUR, label=f'{name} (not checked)', zorder=4)
        else:
            colour, marker = _device_style(order.get(name, 0))
            ax.plot(x, deviation(series), linewidth=1.7, marker=marker, markersize=5,
                    color=colour, label=_short(name), zorder=3)
    ax.axhline(0.0, color=GRID, linewidth=1.0, zorder=1)
    ax.set_xlabel('sample')
    ax.set_ylabel('change from last sample (%)')
    ax.set_xticks(np.arange(1, n + 1, max(1, n // 10)))
    ax.set_title(f"Settling: {'steady' if stab.stable else 'NOT steady'} after {n} samples "
                 f'({stab.elapsed_s:.0f} s)', fontsize=11, loc='left')
    ax.legend(frameon=False, fontsize=7, labelcolor=INK, ncol=2)
    _style(ax)


def show_plots(record, stab, tol, device_order):
    import matplotlib.pyplot as plt
    order = {label: i for i, label in enumerate(device_order)}
    fig, axes = plt.subplots(1, 3, figsize=(17, 4.6),
                             gridspec_kw={'width_ratios': [1.1, 1.3, 1.1]})
    _plot_minipars(record, order, axes[0])
    _plot_lr1b(record, axes[1])
    _plot_convergence(stab, tol, order, axes[2])
    fig.patch.set_facecolor(SURFACE)
    fig.tight_layout()
    _display(fig)
    plt.close(fig)
    return fig


def summary_table(record, stab, tol, limits=None):
    """One row per instrument: setting, signal, how much it varied, and a verdict."""
    limits = limits or {}
    header = f'Varied (limit {tol * 100:g} %)'

    def varied(name):
        rel = stab.spreads.get(name, math.inf)
        return '-' if not math.isfinite(rel) else f'{rel * 100:.2f} %'

    def verdict(name, saturated=False):
        if saturated or stab.clipped_by == name:
            return 'saturated'
        if stab.n_samples >= stab.window and not stab.within.get(name, True):
            return 'still changing'
        return 'OK'

    rows = []
    for mp in record['minipars']:
        status = verdict(mp['label'], mp['sat_kind'] != 'none')
        if status == 'OK' and limits.get(mp['label']) == 'dim':
            status = 'OK, dim (highest gain)'
        elif status == 'OK' and limits.get(mp['label']) == 'capped':
            status = 'OK, low signal (a higher gain saturates)'
        if mp.get('gain_ref') == GAIN_REF_PREFIX.rstrip('_'):
            signal = f"{mp['gain_ref']} {mp['gain_ref_fraction']:.0%} of range"
        else:
            signal = f"peak {mp['peak_fraction']:.0%} of range"
        rows.append({'Instrument': mp['label'], 'Setting': f"gain {mp['gain_x']:g}x",
                     'Signal': signal, header: varied(mp['label']), 'Status': status})
    if record['tia_par'] is not None:
        rows.append({'Instrument': TiaRef.label, 'Setting': '',
                     'Signal': f"{record['tia_par']:.2f} umol m-2 s-1",
                     header: varied(TiaRef.label), 'Status': verdict(TiaRef.label)})
    if record['lr1b_exposure_ms'] is not None:
        status = verdict(Lr1bRef.label)
        if status == 'OK':
            status = 'OK, not in the stability check'
        rows.append({'Instrument': Lr1bRef.label,
                     'Setting': f"{record['lr1b_exposure_ms']:g} ms",
                     'Signal': f"peak {record['lr1b_peak_fraction']:.0%} of range at "
                               f"{record['lr1b_peak_nm']:.0f} nm",
                     header: varied(Lr1bRef.label), 'Status': status})
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).set_index('Instrument')


# =========================================================================================
# openJII
# =========================================================================================

_IN_FLIGHT = {'receiving', 'queued', 'pending', 'running'}
_DELIVERED = {'sent', 'processing', 'completed'}
# Failures after which the same measurements are sent again: the transfer broke, so no
# rows were written. A run that failed `not_queryable` or `unknown` may have written rows
# that show up later (open-jii experiment-data-uploads.repository.ts), and `no_files` /
# `no_rows` would fail again on the same file, so those are reported, not resent.
_RESEND_AFTER = {'transfer_interrupted', 'UPLOAD_TRANSFER_INTERRUPTED'}


def table_for(record):
    """The openJII table a record belongs to, from its schema."""
    return OPENJII_OLD_TABLES.get(record.get('schema'), OPENJII_TABLE_NAME)


def records_by_table(records):
    """{table name: its records}, older tables first."""
    tables = {name: [] for name in (*OPENJII_OLD_TABLES.values(), OPENJII_TABLE_NAME)}
    for record in records:
        tables[table_for(record)].append(record)
    return {name: group for name, group in tables.items() if group}


def sync_state_path(data_dir, table_name=OPENJII_TABLE_NAME):
    """One sync file per experiment and table, so changing either starts a fresh record."""
    return Path(data_dir) / f'openjii_sync_{table_name}_{OPENJII_EXPERIMENT_ID[:8]}.json'


def load_sync_state(data_dir, table_name=OPENJII_TABLE_NAME):
    path = sync_state_path(data_dir, table_name)
    if not path.exists():
        return {'experiment_id': OPENJII_EXPERIMENT_ID, 'table_name': table_name,
                'upload_table_id': None, 'uploads': []}
    with open(path, encoding='utf-8') as handle:
        return json.load(handle)


def save_sync_state(state, data_dir, table_name=OPENJII_TABLE_NAME):
    _write_json_atomic(sync_state_path(data_dir, table_name), state, compact=False)


def _resendable(entry):
    return entry.get('status') == 'failed' and entry.get('error_code') in _RESEND_AFTER


def _completed_recently(upload, hours=1.0):
    """True if openJII finished this upload less than `hours` ago (its table may not be listed yet)."""
    try:
        done = datetime.fromisoformat(str(upload.get('completedAt')).replace('Z', '+00:00'))
    except ValueError:
        return False
    if done.tzinfo is None:
        done = done.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - done).total_seconds() < hours * 3600


def not_in_openjii(records, state):
    """Records not part of an upload that openJII accepted."""
    delivered = {uid for u in state.get('uploads', []) if u.get('status') in _DELIVERED
                 for uid in u.get('measurement_uids', [])}
    return [r for r in records if r['measurement_uid'] not in delivered]


def _error_info(resp):
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        message = body.get('message')
        if isinstance(message, list):
            message = '; '.join(map(str, message))
        return body.get('code'), str(message or resp.text[:200])
    return None, resp.text[:200]


class OpenJII:
    """The few openJII routes the sync needs, authenticated with a personal API key."""

    def __init__(self, api_key, api_url=OPENJII_API_URL, experiment_id=OPENJII_EXPERIMENT_ID,
                 http=None):
        if http is None:
            if requests is None:
                raise OpenJIIError('The requests package is missing. Run  %pip install -r '
                                   'requirements.txt  in a new cell and restart the kernel.')
            http = requests.Session()
        self.http = http
        self.base = f'{api_url.rstrip("/")}/api/v1/experiments/{experiment_id}'
        self.headers = {'x-api-key': api_key}
        self.key_accepted = False

    def _call(self, method, path, timeout=(10, 60), **kwargs):
        try:
            resp = self.http.request(method, self.base + path, headers=self.headers,
                                     timeout=timeout, **kwargs)
        except OSError as exc:     # requests' exceptions derive from IOError
            raise OpenJIIError(f'Could not reach openJII ({exc.__class__.__name__}). Check '
                               'the internet connection and run this cell again.') from None
        if resp.status_code == 401:
            raise KeyRejected('openJII did not accept the API key.')
        self.key_accepted = True
        return resp

    def _get_json(self, path, params=None):
        resp = self._call('GET', path, params=params)
        if resp.status_code in (403, 404):
            raise OpenJIIError(
                'Your openJII account cannot open the experiment '
                f'{OPENJII_WEB_URL}/experiments/{OPENJII_EXPERIMENT_ID}. Ask an experiment '
                'admin to add you as a member, then run this cell again.')
        if resp.status_code != 200:
            _, message = _error_info(resp)
            raise OpenJIIError(f'openJII answered {resp.status_code} on {path}: {message}')
        return resp.json()

    def tables(self):
        return self._get_json('/tables')

    def uploads(self, table_name):
        return self._get_json('/data/uploads', params={'uploadTableName': table_name})

    def upload(self, upload_id, target, filename, payload):
        """POST one JSON file. Text fields go before the file: the server reads them first."""
        fields = {'uploadId': upload_id, 'sourceKind': 'json', **target}
        files = {'files': (filename, payload, 'application/json')}
        return self._call('POST', '/data/uploads', data=fields, files=files, timeout=(10, 300))


_TABLE_BUSY = ('openJII is still creating the table from an earlier upload. Run this cell '
               'again in a few minutes to send the rest.')


def run_sync(client, records, state, save_state, out=print, table_name=OPENJII_TABLE_NAME,
             batch_size=OPENJII_BATCH_SIZE):
    """Upload every record openJII does not have yet. Returns a summary dict.

    An upload's id and its measurements go into the sync state before it is sent, so a
    reply that never arrives is resent under the same id next time and the server
    refuses it (409 UPLOAD_ID_TAKEN) if it already has it. An upload whose transfer broke
    gives its measurements back to the queue under a new id; other failures are reported.
    """
    uploads = state.setdefault('uploads', [])

    tables = client.tables()
    listed = next((t for t in tables if t.get('tableType') == 'upload'
                   and t.get('displayName') == table_name), None)
    server_uploads = client.uploads(table_name).get('uploads', [])
    by_server_id = {u.get('uploadId'): u for u in server_uploads}

    for entry in uploads:
        server = by_server_id.get(entry.get('upload_id'))
        if server is None:
            continue
        status = server.get('status')
        entry['server_status'] = status
        entry['row_count'] = server.get('rowCount')
        entry['error_code'] = server.get('errorCode')
        entry['status'] = {'completed': 'completed', 'failed': 'failed'}.get(status, 'processing')

    # Which table. Only what openJII lists now counts: a remembered id can belong to a
    # table whose first upload failed, and would then be refused forever.
    if listed:
        table_id = listed.get('identifier')
    elif any(u.get('status') in _IN_FLIGHT for u in server_uploads) or any(
            u.get('status') == 'completed' and _completed_recently(u) for u in server_uploads):
        save_state(state)
        out(_TABLE_BUSY)
        return _sync_summary(records, state, 0, 0, out)
    else:
        table_id = None
    state['upload_table_id'] = table_id
    save_state(state)

    by_uid = {r['measurement_uid']: r for r in records}
    claimed = {uid for u in uploads if not _resendable(u)
               for uid in u.get('measurement_uids', [])}
    fresh = [r['measurement_uid'] for r in records if r['measurement_uid'] not in claimed]
    resend = [u for u in uploads if u.get('status') == 'sending']
    creating = table_id is None

    def next_entry():
        if resend:
            return resend.pop(0)
        if not fresh:
            return None
        batch, fresh[:] = fresh[:batch_size], fresh[batch_size:]
        entry = {'upload_id': str(uuid.uuid4()), 'measurement_uids': batch,
                 'measurements': [by_uid[uid]['measurement'] for uid in batch],
                 'created_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                 'status': 'sending'}
        uploads.append(entry)
        save_state(state)
        return entry

    sent_uploads = sent_measurements = 0
    while (entry := next_entry()) is not None:
        payload_records = [by_uid[uid] for uid in entry['measurement_uids'] if uid in by_uid]
        if not payload_records:
            entry['status'] = 'failed'
            entry['error_code'] = 'local_files_missing'
            save_state(state)
            continue
        target = ({'targetKind': 'existing', 'uploadTableId': table_id} if table_id
                  else {'targetKind': 'new', 'targetName': table_name})
        numbers = [r['measurement'] for r in payload_records]
        filename = f'{table_name}_m{min(numbers):05d}-m{max(numbers):05d}.json'
        payload = json.dumps(payload_records, separators=(',', ':')).encode('utf-8')
        resp = client.upload(entry['upload_id'], target, filename, payload)
        code, message = _error_info(resp)

        if resp.status_code == 201:
            data = resp.json()
            server_id = data.get('uploadId')
            if server_id and server_id != entry['upload_id']:
                # A server without client upload ids made its own; follow that one.
                entry['client_upload_id'] = entry['upload_id']
                entry['upload_id'] = server_id
            entry['status'] = 'sent'
            entry['sent_at'] = datetime.now().astimezone().isoformat(timespec='seconds')
            if data.get('uploadTableId'):
                table_id = state['upload_table_id'] = data['uploadTableId']
            save_state(state)
            sent_uploads += 1
            sent_measurements += len(payload_records)
            if creating:
                out(f'Created the table {table_name} in openJII with the first '
                    f'{len(payload_records)} measurement(s).')
                if fresh or resend:
                    out(_TABLE_BUSY)
                break
            continue
        if resp.status_code == 409 and code == 'UPLOAD_ID_TAKEN':
            entry['status'] = 'sent'          # openJII already has this upload
            save_state(state)
            continue
        if resp.status_code == 409 and code == 'UPLOAD_TABLE_NAME_TAKEN':
            if message.startswith('Another upload'):
                out(_TABLE_BUSY)
            else:
                out(f'openJII says: {message} This computer cannot find that table, so '
                    'nothing more was sent. Ask the person who maintains this notebook to '
                    "check the experiment's Data tab; the measurements stay saved here.")
        elif resp.status_code == 409:
            entry['status'] = 'failed'
            entry['error_code'] = code or 'conflict'
            save_state(state)
            out(f'openJII stopped the upload: {message} Run this cell again.')
        elif resp.status_code == 403 and target['targetKind'] == 'new':
            out(f'The table {table_name} does not exist in the experiment yet, and creating it '
                'needs an experiment admin. Ask an admin to run this cell once, then run it '
                'again yourself.')
        elif resp.status_code == 404:
            out(f'openJII could not find the table ({message}). Run this cell again.')
        elif resp.status_code == 429:
            out('openJII is limiting requests from this key. Wait a minute and run this cell '
                'again.')
        else:
            out(f'openJII refused the upload ({resp.status_code}): {message}')
        break

    return _sync_summary(records, state, sent_uploads, sent_measurements, out)


def _sync_summary(records, state, sent_uploads, sent_measurements, out):
    uploads = state.get('uploads', [])
    counts = Counter(u.get('status') for u in uploads)
    left = len(not_in_openjii(records, state))
    if sent_uploads:
        out(f'Sent {sent_measurements} measurement(s) in {sent_uploads} upload(s).')
    out(f'Not in openJII yet: {left} of {len(records)} measurement(s).')
    if uploads:
        processing = counts.get('sent', 0) + counts.get('processing', 0)
        resent = [u for u in uploads if _resendable(u)]
        stuck = [u for u in uploads if u.get('status') == 'failed' and not _resendable(u)]
        line = (f"Uploads so far: {counts.get('completed', 0)} finished, {processing} still "
                'processing')
        if resent:
            line += f', {len(resent)} interrupted (their measurements are sent again)'
        out(line + '.')
        if stuck:
            codes = ', '.join(sorted({u.get('error_code') or 'unknown' for u in stuck}))
            n_stuck = sum(len(u.get('measurement_uids', [])) for u in stuck)
            out(f'{len(stuck)} upload(s) with {n_stuck} measurement(s) failed inside openJII '
                f'({codes}). They are not sent again, because openJII may already hold their '
                'rows or could not read the file. Ask the person who maintains this notebook '
                "to check the experiment's Data tab; the measurements stay saved here.")
    out('Uploaded rows appear in the Data tab a few minutes after an upload: '
        f'{OPENJII_WEB_URL}/experiments/{OPENJII_EXPERIMENT_ID}')
    return {'sent_uploads': sent_uploads, 'sent_measurements': sent_measurements, 'left': left,
            'statuses': dict(counts)}


def _keyring_get():
    if keyring is None:
        return None
    try:
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:
        return None


def _keyring_set(key):
    if keyring is None:
        return False
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
        return True
    except Exception:
        return False


def _keyring_delete():
    if keyring is None:
        return
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:
        pass


def _ask_key():
    print('Paste your openJII API key in the box and press Enter. Create one in openJII under '
          f'Account > API keys: {OPENJII_WEB_URL}/account/api-keys')
    return getpass.getpass('openJII API key: ').strip()


# =========================================================================================
# Session: what the notebook cells call
# =========================================================================================

@dataclass
class Outcome:
    saved: bool
    reason: str = ''
    record: dict | None = None
    stability: StabilityResult | None = None
    path: Path | None = None
    limits: dict = field(default_factory=dict)
    csv_note: str = ''


class Session:
    """The instruments, opened once and kept open, plus the measure and sync steps."""

    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = Path(data_dir)
        self.devices, self.tia, self.lr1b = [], None, None
        self.ready = False
        self._gains = {}                    # label -> gain of the previous measurement
        self.saved_this_session = 0
        self._pars = []                     # tia_par of every saved measurement

    # -- status ---------------------------------------------------------------------------

    def describe(self):
        records = load_records(self.data_dir)
        self._pars = [r.get('tia_par') for r in records]
        left = 0
        for table, group in records_by_table(records).items():
            try:
                left += len(not_in_openjii(group, load_sync_state(self.data_dir, table)))
            except (OSError, ValueError):
                left += len(group)
        print(f'Code loaded. Data folder: {self.data_dir}')
        print(f'{len(records)} measurement(s) saved so far, {left} not in openJII yet.')
        if records:
            print(coverage_text(self._pars))
        if LR1B is None:
            print(f'Warning: the LR1-B driver could not load ({LR1B_IMPORT_ERROR}). Install '
                  'hidapi with  %pip install hidapi  and restart the kernel to use the LR1-B.')
        if requests is None:
            print('Warning: the requests package is missing, so the openJII cell will not '
                  'work. Run  %pip install -r requirements.txt  and restart the kernel.')
        elif keyring is None:
            print('Note: the keyring package is missing, so the openJII cell will ask for the '
                  'API key every session.')
        if self.ready:
            print(f'Connected: {len(self.devices)} miniPAR(s), PAR sensor '
                  f'{"yes" if self.tia else "no"}, LR1-B {"yes" if self.lr1b else "no"}.')

    # -- connect / close ------------------------------------------------------------------

    def close(self, quiet=False):
        for link in list(self.devices) + [x for x in (self.tia, self.lr1b) if x is not None]:
            link.close()
        self.devices, self.tia, self.lr1b = [], None, None
        self.ready = False
        if not quiet:
            print('Disconnected. The ports and the LR1-B are free for other programs.')

    @staticmethod
    def _open_minipar(port):
        dev = MiniPar(port)
        try:
            dev.configure(ATIME, ASTEP, START_GAIN)
        except Exception:
            dev.close()
            raise
        return dev

    def connect(self):
        self.close(quiet=True)
        print('Looking for the instruments. This takes about 10 seconds...')
        ports = list_serial_ports()
        banners = _parallel(probe_minipar, ports)
        minipar_ports = [p for p in ports if isinstance(banners.get(p), str)]
        busy = [p for p in ports if banners.get(p) is PORT_BUSY]
        others = [p for p in ports if p not in minipar_ports and p not in busy]
        tia_found = _parallel(probe_tia, others)
        tia_port = next((p for p in others if tia_found.get(p) is True), None)

        lr1b_found = []
        if LR1B is not None:
            try:
                lr1b_found = LR1B.list_devices()
            except Exception:
                lr1b_found = []

        with ThreadPoolExecutor(max_workers=len(minipar_ports) + 2) as pool:
            minipar_futures = {p: pool.submit(self._open_minipar, p) for p in minipar_ports}
            tia_future = pool.submit(TiaRef, tia_port) if tia_port else None
            lr1b_future = pool.submit(Lr1bRef) if lr1b_found else None

        rows, problems, warnings = [], [], []
        opened = []
        for port, future in minipar_futures.items():
            try:
                dev = future.result()
            except Exception as exc:
                rows.append({'Instrument': f'miniPAR on {port}', 'Port': port,
                             'Details': banners[port], 'Status': f'problem: {exc}'})
                problems.append(port)
                continue
            opened.append(dev)

        labels = [d.label for d in opened]
        for dev in opened:
            if labels.count(dev.label) > 1:
                dev.label = f'{dev.label}_{dev.port}'
        self.devices = sorted(opened, key=lambda d: d.label)
        for dev in self.devices:
            details = (f'{dev.model}, firmware {dev.firmware}, '
                       f'gain {gain_multiplier(dev.gain):g}x, full scale '
                       f'{full_scale_counts(dev.atime, dev.astep)}')
            status = 'OK'
            if dev.model != 'AS7343':
                status = f'OK, but this is an {dev.model} sensor, not an AS7343'
                warnings.append(f'{dev.label} has an {dev.model}; its data is saved with its '
                                'own channel names.')
            rows.append({'Instrument': dev.label, 'Port': dev.port, 'Details': details,
                         'Status': status})

        if tia_future is not None:
            try:
                self.tia = tia_future.result()
                value = self.tia.par()
                rows.append({'Instrument': TiaRef.label, 'Port': tia_port,
                             'Details': f'reads {value:.2f}', 'Status': 'OK'})
            except Exception as exc:
                if self.tia is not None:
                    self.tia.close()
                self.tia = None
                rows.append({'Instrument': TiaRef.label, 'Port': tia_port, 'Details': '',
                             'Status': f'found but not answering: {exc}. Unplug it, plug it '
                                       'back in and run this cell again.'})
                problems.append(TiaRef.label)
        else:
            rows.append({'Instrument': TiaRef.label, 'Port': '-', 'Details': '',
                         'Status': 'not found: check its USB cable'})
            warnings.append('No PAR sensor: measurements are saved without the PAR value.')

        if lr1b_future is not None:
            try:
                self.lr1b = lr1b_future.result()
            except Exception as exc:
                rows.append({'Instrument': Lr1bRef.label, 'Port': 'USB', 'Details': '',
                             'Status': f'found but could not open: {exc}. Close the ASEQ '
                                       'program and run this cell again.'})
                problems.append(Lr1bRef.label)
            if self.lr1b is not None:
                span = self.lr1b.wavelength_range
                if span is None:
                    self.lr1b.close()
                    self.lr1b = None
                    rows.append({'Instrument': Lr1bRef.label, 'Port': 'USB', 'Details': '',
                                 'Status': 'problem: its wavelength calibration could not be '
                                           'read. Unplug the LR1-B, plug it back in and run '
                                           'this cell again.'})
                    problems.append(Lr1bRef.label)
                else:
                    rows.append({'Instrument': Lr1bRef.label, 'Port': 'USB',
                                 'Details': f'serial {self.lr1b.serial_no}, '
                                            f'{span[0]:.0f}-{span[1]:.0f} nm', 'Status': 'OK'})
        elif LR1B is None:
            rows.append({'Instrument': Lr1bRef.label, 'Port': '-', 'Details': '',
                         'Status': 'driver missing: %pip install hidapi, restart the kernel'})
            warnings.append('No LR1-B: measurements are saved without a reference spectrum.')
        else:
            rows.append({'Instrument': Lr1bRef.label, 'Port': '-', 'Details': '',
                         'Status': 'not found: check its USB cable and close the ASEQ program'})
            warnings.append('No LR1-B: measurements are saved without a reference spectrum.')

        for port in busy:
            rows.append({'Instrument': f'device on {port}', 'Port': port, 'Details': '',
                         'Status': 'in use by another program. If it is one of these '
                                   'instruments, close other notebooks and serial monitors, '
                                   'then run this cell again.'})

        _display(pd.DataFrame(rows).set_index('Instrument'))
        if 0 < len(self.devices) < 3:
            warnings.append(f'Only {len(self.devices)} miniPAR(s) found, 3 expected.'
                            + (' A port in use by another program may be one of them.'
                               if busy else ''))
        for line in warnings:
            print(f'Warning: {line}')
        if not self.devices and not problems:
            if busy:
                print('No miniPAR found, and some ports are in use by another program (see '
                      'the table). Close other notebooks and serial monitors, then run this '
                      'cell again.')
            else:
                print('No miniPAR found. Check the USB hub and cables, then run this cell '
                      'again.')
        if problems or not self.devices:
            print('Not ready: fix the problems above, then run this cell again.')
            self.close(quiet=True)
            return
        self.ready = True
        self._gains = {d.label: d.gain for d in self.devices}
        print(f'Ready: {len(self.devices)} miniPAR(s), PAR sensor '
              f'{"yes" if self.tia else "no"}, LR1-B {"yes" if self.lr1b else "no"}. '
              'Go to the Measure cell.')

    # -- measure --------------------------------------------------------------------------

    def _autogain_all(self):
        """Gain every miniPAR and expose the LR1-B, concurrently. Returns {label: limit}."""
        with ThreadPoolExecutor(max_workers=len(self.devices) + 1) as pool:
            futures = {d.label: pool.submit(autogain_minipar, d,
                                            self._gains.get(d.label, START_GAIN))
                       for d in self.devices}
            if self.lr1b is not None:
                futures[Lr1bRef.label] = pool.submit(self.lr1b.autogain)
        results = _gather(futures)
        limits = {}
        for dev in self.devices:
            result = results[dev.label]
            self._gains[dev.label] = result.gain
            limits[dev.label] = result.limit
        if self.lr1b is not None:
            spectrum = results[Lr1bRef.label].spectrum
            if spectrum.is_saturated:
                raise MeasurementRefused(
                    'Too bright for the LR1-B, even at its shortest exposure. Dim the light '
                    'or attenuate the LR1-B input.')
        return limits

    def _gain_steps(self, stab):
        """{label: measure_gain_step()} for every miniPAR, read concurrently."""
        with ThreadPoolExecutor(max_workers=len(self.devices)) as pool:
            return _gather({d.label: pool.submit(measure_gain_step, d,
                                                 window_median(stab.minipar_window[d.label]))
                            for d in self.devices})

    def measure_once(self, stable_tol, note='', status=print):
        stab, limits = None, {}
        for attempt in range(1 + SATURATION_RETRIES):
            status('Adjusting gains...' if attempt == 0 else
                   f'{_short(stab.clipped_by)} saturated, adjusting gains again...')
            limits = self._autogain_all()
            stab = wait_for_stability(
                self.devices, self.tia, self.lr1b, stable_tol,
                on_sample=lambda n, t, s, w: status(
                    _format_progress(n, t, s, w, STABLE_WINDOW, stable_tol)))
            if stab.clipped_by is None:
                break

        gain_steps = {}
        if stab.stable and stab.clipped_by is None:
            status('Stable. Measuring the gain step...')
            gain_steps = self._gain_steps(stab)
        measurement = next_measurement_number(self.data_dir)
        record = build_record(stab, self.devices, self.lr1b, stable_tol, note, measurement,
                              gain_steps)
        if stab.clipped_by is not None:
            return Outcome(False, f'{stab.clipped_by} saturated twice: the light got brighter '
                                  'during the measurement. Type y to try again.',
                           record, stab, limits=limits)
        if not stab.stable:
            changing = [f'{name} {stab.spreads[name] * 100:.2f} %'
                        for name, ok in stab.within.items() if not ok]
            return Outcome(False, f'still changing after {stab.elapsed_s:.0f} s: '
                                  f'{", ".join(changing)} (limit {stable_tol * 100:g} %). '
                                  'Wait until the light is steady, then type y again.',
                           record, stab, limits=limits)
        path = save_record(record, self.data_dir)
        self.saved_this_session += 1
        self._pars.append(record['tia_par'])
        csv_note = self._write_csv(record, path.name)
        return Outcome(True, '', record, stab, path, limits, csv_note)

    def _write_csv(self, record, record_file):
        """Add the CSV rows of this record and of any that are still waiting.

        A CSV open in Excel is locked. The JSON record is the measurement; the CSV is a
        convenience, so its rows wait in csv_pending.json and are added at the next
        measurement that can write. Returns a warning for the operator, or ''.
        """
        pending_path = self.data_dir / CSV_PENDING_NAME
        try:
            pending = json.loads(pending_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pending = []
        queue = [name for name in pending if name != record_file] + [record_file]
        done, error = 0, None
        for name in queue:
            try:
                rec = record if name == record_file else json.loads(
                    (record_dir(self.data_dir) / name).read_text(encoding='utf-8'))
            except (OSError, ValueError):
                done += 1                     # the record is gone: nothing to add
                continue
            try:
                append_csv(rec, self.data_dir, name)
            except OSError as exc:
                error = exc
                break
            done += 1
        remaining = queue[done:]
        try:
            if remaining:
                _write_json_atomic(pending_path, remaining, compact=False)
            elif pending_path.exists():
                pending_path.unlink()
        except OSError:
            pass
        if error is None:
            return ''
        return (f'The CSV could not be written ({error.__class__.__name__}); it may be open in '
                'Excel. The measurement is saved in its JSON file, and its CSV row is added '
                'at the next measurement once the CSV is closed.')

    def measure_loop(self, stable_tol=0.01, note=''):
        if not self.ready:
            print('Not connected. Run the Connect cell first.')
            return
        try:
            stable_tol = float(stable_tol)
        except (TypeError, ValueError):
            stable_tol = math.nan
        if not 0 < stable_tol < 0.5:
            print('STABLE_TOL must be a number between 0 and 0.5 (0.01 means 1 %). Change it '
                  'in the Settings cell and run that cell again.')
            return
        note = '' if note is None else str(note)
        print('Type y and press Enter to measure. Type anything else to stop.')
        print('In VS Code the typing box is at the top of the window.')
        while True:
            try:
                key = input('y + Enter = measure, anything else = stop: ')
            except (EOFError, KeyboardInterrupt):
                key = ''
            if key.strip().lower() != 'y':
                break
            _clear_output()
            status = _StatusLine('Starting...')
            try:
                outcome = self.measure_once(stable_tol, note, status)
            except KeyboardInterrupt:
                print('Interrupted: this measurement was not saved.')
                break
            except MeasurementRefused as exc:
                status('Not saved.')
                print(f'Not saved. {exc}')
                continue
            except (InstrumentError, OSError) as exc:
                status('Measurement failed.')
                print(f'Measurement failed: {exc}')
                continue
            status('Done.' if outcome.saved else 'Not saved.')
            self._report(outcome, stable_tol)
        print(f'Stopped. {self.saved_this_session} measurement(s) saved in this session. '
              'The instruments are still connected; run the Measure cell to continue, or '
              'the openJII cell to upload.')

    def _report(self, outcome, stable_tol):
        if outcome.record is not None and outcome.stability is not None:
            _display(summary_table(outcome.record, outcome.stability, stable_tol,
                                   outcome.limits))
            show_plots(outcome.record, outcome.stability, stable_tol,
                       [d.label for d in self.devices])
        if outcome.saved:
            print(f"Saved measurement {outcome.record['measurement']} "
                  f'({RECORD_SUBDIR}/{outcome.path.name}).')
            print(coverage_text(self._pars))
            if outcome.csv_note:
                print(f'Warning: {outcome.csv_note}')
        else:
            print(f'Not saved: {outcome.reason}')

    # -- openJII --------------------------------------------------------------------------

    def sync_openjii(self):
        if requests is None:
            print('The requests package is missing. Run  %pip install -r requirements.txt  in '
                  'a new cell, restart the kernel, then run this cell again.')
            return
        records = load_records(self.data_dir)
        if not records:
            print('No measurements saved yet, nothing to send.')
            return
        work = []                           # (table, its records, its sync state)
        for table, group in records_by_table(records).items():
            state = load_sync_state(self.data_dir, table)
            if not_in_openjii(group, state) or any(
                    u.get('status') in ('sent', 'processing', 'sending')
                    for u in state.get('uploads', [])):
                work.append((table, group, state))
        if not work:
            print(f'All {len(records)} measurement(s) are already in openJII.')
            return

        key, typed = _keyring_get(), False
        if not key:
            key, typed = _ask_key(), True
        for _ in range(2):
            if not key:
                print('No key given, nothing was sent.')
                return
            client = OpenJII(key)
            try:
                for table, group, state in work:
                    print(f'Table {table}:')
                    run_sync(client, group, state,
                             lambda s, name=table: save_sync_state(s, self.data_dir, name),
                             out=print, table_name=table)
            except KeyRejected:
                if typed:
                    print('openJII refused this key: it may be mistyped, expired or revoked. '
                          f'Make a new one at {OPENJII_WEB_URL}/account/api-keys and run this '
                          'cell again.')
                    return
                _keyring_delete()
                print('openJII refused the stored key (expired or revoked).')
                key, typed = _ask_key(), True
                continue
            except OpenJIIError as exc:
                print(exc)
            if typed and client.key_accepted:
                if _keyring_set(key):
                    print('The key is stored in Windows Credential Manager; you will not be '
                          'asked again on this computer.')
                else:
                    print('The key could not be stored, so it will be asked again next session.')
            return


_SESSION = None


def get_session(data_dir=DATA_DIR):
    """The one Session of this kernel. Running the Settings cell again keeps it, and its
    open ports, instead of opening a second set."""
    global _SESSION
    if _SESSION is None:
        _SESSION = Session(data_dir)
    _SESSION.describe()
    return _SESSION
