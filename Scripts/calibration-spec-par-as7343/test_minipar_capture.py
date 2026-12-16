"""Tests for minipar_capture.py. No hardware and no network: run  pytest  in this folder.

FakeFirmware answers bytes the way Firmware/src/main.cpp and commands.cpp do, so the
miniPAR tests exercise the real frame parser. FakeApi follows the openJII backend's upload
routes (open-jii origin/main, 26 Nov 2026).
"""

import functools
import json
import math
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import matplotlib

matplotlib.use('Agg')

import lr1b  # noqa: E402
import minipar_capture as cap  # noqa: E402

# As the firmware names them, and as the capture script saves them.
FIRMWARE_NAMES = ['fz_450', 'fy_555', 'fxl_600', 'nir', 'vis_tl_0', 'vis_br_0', 'f2_425',
                  'f3_475', 'f4_515', 'f6_640', 'vis_tl_1', 'vis_br_1', 'f1_405', 'f7_690',
                  'f8_745', 'f5_550', 'vis_tl_2', 'vis_br_2']
AS7343_NAMES = ['fz_450', 'fy_555', 'fxl_600', 'nir', 'clear_0', 'fd_0', 'f2_425',
                'f3_475', 'f4_515', 'f6_640', 'clear_1', 'fd_1', 'f1_405', 'f7_690',
                'f8_745', 'f5_550', 'clear_2', 'fd_2']
AS7341_NAMES = ['f1_415', 'f2_445', 'f3_480', 'f4_515', 'f5_555', 'f6_590', 'f7_630',
                'f8_680', 'clear', 'nir']


@pytest.fixture(autouse=True)
def fast_minipar(monkeypatch):
    monkeypatch.setattr(cap.MiniPar, 'QUIET_S', 0.0)
    monkeypatch.setattr(cap.MiniPar, 'HANDSHAKE_WAIT_S', 0.0)
    monkeypatch.setattr(cap, 'SETTLE_S', 0.0)


# =========================================================================================
# A miniPAR on the other end of the cable
# =========================================================================================

class FakeFirmware:
    """Serial-port stand-in answering in LINE and JSON mode like the miniPAR firmware.

    Like the AS7343 on firmware 1.06, its saturation flag describes the reading before, and
    a saturated channel stops one count short of full scale.
    """

    def __init__(self, model='AS7343', light=50.0, mac='3C:DC:75:0C:04:F4', firmware='1.06',
                 has_sat=True, noise_lines=False, analog_limit=None, spec_error=None,
                 gain_error=None, stall_at=()):
        self.model = model
        self.names = FIRMWARE_NAMES if model == 'AS7343' else AS7341_NAMES
        self.gain_error = gain_error or {}  # gain register -> real gain / nominal gain
        self.flag_before = 'none'           # what the next spec_raw reports
        self.stall_at, self.frames = set(stall_at), 0   # JSON replies that get stuck halfway
        self._stuck = b''
        self.shape = np.linspace(0.3, 1.0, len(self.names))   # brightest channel = 1.0
        self.light = light                  # counts per (gain x ms) on the brightest channel
        self.analog_limit = analog_limit    # light x gain above which ASAT fires
        self.mac, self.firmware, self.has_sat = mac, firmware, has_sat
        self.noise_lines, self.spec_error = noise_lines, spec_error
        self.gain, self.atime, self.astep = 1, 29, 599
        self.max_gain = 12 if model == 'AS7343' else 10
        self.timeout, self.dtr, self.rts = 0.1, False, False
        self.labels_seen = []
        self._tx = bytearray()
        self._reset()

    # -- serial API used by MiniPar --
    def write(self, data):
        for c in data.decode():
            self._feed(c)
        return len(data)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        return len(self._tx)

    def read(self, n=1):
        if not self._tx:
            time.sleep(0.001)
            return b''
        out = bytes(self._tx[:n])
        del self._tx[:n]
        return out

    def read_all(self):
        out = bytes(self._tx)
        self._tx.clear()
        return out

    def reset_input_buffer(self):
        self._tx.clear()

    def close(self):
        pass

    # -- the firmware's main loop --
    def _reset(self):
        self._rx, self._mode, self._brace, self._bracket = '', None, 0, 0
        self._in_string, self._prev = False, ''

    def _feed(self, c):
        if c == '\r':
            return
        self._rx += c
        if self._mode is None:
            stripped = self._rx.lstrip()
            if stripped:
                self._mode = 'json' if stripped[0] in '{[' else 'line'
        if self._mode == 'line':
            if c == '\n':
                cmd = self._rx.strip()
                if cmd:
                    self._tx += self._stuck + self._line(cmd).encode()
                    self._stuck = b''
                self._tx += b'\r\n'
                self._reset()
        elif self._mode == 'json':
            if c == '"' and self._prev != '\\':
                self._in_string = not self._in_string
            if not self._in_string:
                self._brace += {'{': 1, '}': -1}.get(c, 0)
                self._bracket += {'[': 1, ']': -1}.get(c, 0)
            self._prev = c
            if not self._in_string and self._brace == 0 and self._bracket == 0:
                reply = self._json(self._rx.strip()).encode()
                self.frames += 1
                self._tx += self._stuck
                self._stuck = b''
                if self.frames in self.stall_at:
                    reply, self._stuck = reply[:200], reply[200:]
                self._tx += reply
                self._reset()

    def _line(self, cmd):
        if cmd == 'hello':
            return f'MiniPAR,1.1,{self.firmware}'
        return 'error:unknown_command'

    def _json(self, text):
        doc = json.loads(text)
        labels = [s['label'] for obj in doc for s in obj['set']]
        outputs = []
        for label in labels:
            self.labels_seen.append(label)
            if label == 'spec_raw' and self.noise_lines:
                outputs.append('[as7343-debug] STATUS2=0x44 AVALID\r\n' + self._run(label))
            else:
                outputs.append(self._run(label))
        head = ('{"device_name":"MiniPAR","device_version":"1.1","device_id":"' + self.mac
                + '","device_battery":"NaN","device_firmware":' + self.firmware
                + ',"sample":[{"protocol_id":"NaN","set":[')
        return head + ','.join(outputs) + ']}]}7A1E3AA1\n'

    def reading(self):
        tint_ms = (self.atime + 1) * (self.astep + 1) * 2.78e-3
        fs = min(65535, (self.atime + 1) * (self.astep + 1))
        gain_x = cap.gain_multiplier(self.gain) * self.gain_error.get(self.gain, 1.0)
        top = fs - 1 if self.model == 'AS7343' else fs
        counts = np.minimum(np.round(self.light * self.shape * gain_x * tint_ms), top).astype(int)
        analog = self.analog_limit is not None and self.light * gain_x > self.analog_limit
        if self.model == 'AS7343' and counts.max() >= top:
            analog = True
        mask = 0
        digital = False
        if self.model == 'AS7341':
            for i, value in enumerate(counts):
                if value >= fs:
                    mask |= 1 << i
            digital = mask != 0
        kind = 'both' if analog and digital else 'analog' if analog else (
            'digital' if digital else 'none')
        return counts, f'0x{mask:04X}', kind, fs

    def _run(self, label):
        if label == 'hello':
            return '{"device":"MiniPAR","version":"1.1"}'
        if label == 'spec_raw':
            if self.spec_error:
                return '{"spectrometer":{"error":"' + self.spec_error + '"}}'
            counts, mask, kind, _ = self.reading()
            if self.model == 'AS7343':
                kind, self.flag_before = self.flag_before, kind
            channels = ','.join(f'"{n}":{int(v)}' for n, v in zip(self.names, counts))
            return ('{"spectrometer":{"model":"' + self.model + '","channels":{' + channels
                    + '},"saturated":' + ('true' if kind != 'none' else 'false')
                    + ',"sat_mask":"' + mask + '","sat_kind":"' + kind + '"}}')
        if label == 'spec_status':
            return ('{"spectrometer_status":{"model":"' + self.model + '","available":true,'
                    f'"atime":{self.atime},"astep":{self.astep},"gain":{self.gain}' + '}}')
        if label == 'spec_sat':
            if not self.has_sat:
                return '{"error":"unknown_command"}'
            _, mask, kind, fs = self.reading()
            return ('{"spectrometer_saturation":{"saturated":'
                    + ('true' if kind != 'none' else 'false') + ',"sat_mask":"' + mask
                    + '","sat_kind":"' + kind + f'","full_scale":{fs}' + '}}')
        if label.startswith('spec_set_gain'):
            value = int(label.split(',')[1])
            if not 0 <= value <= self.max_gain:
                return ('{"spectrometer_config":{"error":"gain_out_of_range_0_'
                        f'{self.max_gain}"' + '}}')
            self.gain = value
        elif label.startswith('spec_set_atime'):
            self.atime = int(label.split(',')[1])
        elif label.startswith('spec_set_astep'):
            self.astep = int(label.split(',')[1])
        else:
            return '{"error":"unknown_command"}'
        return json.dumps({'spectrometer_config': {'atime': self.atime, 'astep': self.astep,
                                                   'gain': self.gain}}, separators=(',', ':'))


def make_minipar(**kwargs):
    firmware = FakeFirmware(**kwargs)
    return cap.MiniPar('COM9', ser=firmware), firmware


# =========================================================================================
# miniPAR protocol
# =========================================================================================

def test_identity_and_configure_as7343():
    dev, fw = make_minipar()
    assert dev.banner == 'MiniPAR,1.1,1.06'
    assert dev.firmware == '1.06'
    assert dev.label == 'miniPAR_3CDC750C04F4'
    assert dev.mac == '3C:DC:75:0C:04:F4'
    assert dev.model == 'AS7343' and dev.max_gain == 12
    assert dev.configure(29, 599, 6) == 18000
    assert (dev.atime, dev.astep, dev.gain) == (29, 599, 6)
    assert (fw.atime, fw.astep, fw.gain) == (29, 599, 6)


def test_sample_reads_18_named_channels_through_debug_noise():
    dev, _ = make_minipar(noise_lines=True, light=5.0)
    dev.configure(29, 599, 6)
    reading = dev.sample()
    assert reading.names == AS7343_NAMES
    assert reading.counts.shape == (18,)
    assert reading.full_scale == 18000
    assert reading.sat_kind == 'none' and not reading.clipped
    # brightest channel: 5 counts/(gain ms) x 32 x 50.04 ms
    assert reading.peak == pytest.approx(round(5 * 32 * 50.04), abs=1)


def test_as7341_ten_channels_and_digital_flag():
    dev, _ = make_minipar(model='AS7341', light=5000.0)
    dev.configure(29, 599, 6)
    reading = dev.sample()
    assert reading.names == AS7341_NAMES
    assert reading.sat_kind == 'digital' and reading.sat_mask != '0x0000'
    assert reading.clipped


def test_reply_stuck_halfway_is_asked_again(monkeypatch):
    monkeypatch.setattr(cap.MiniPar, 'STALL_S', 0.05)
    dev, fw = make_minipar(light=5.0)
    dev.configure(29, 599, 6)
    fw.stall_at = {fw.frames + 1, fw.frames + 4}
    readings = [dev.sample() for _ in range(5)]
    assert dev.lost_replies == 2
    assert all(np.array_equal(r.counts, readings[0].counts) for r in readings)
    assert all(r.gain == 6 for r in readings)


def test_miniPAR_that_stays_silent_is_an_error(monkeypatch):
    monkeypatch.setattr(cap.MiniPar, 'STALL_S', 0.02)
    dev, fw = make_minipar()
    monkeypatch.setattr(fw, '_json', lambda text: '')
    with pytest.raises(cap.InstrumentError, match='did not answer'):
        dev.sample()
    assert dev.lost_replies == cap.MiniPar.RETRIES + 1


def test_old_firmware_without_spec_sat_is_refused():
    dev, _ = make_minipar(has_sat=False)
    with pytest.raises(cap.InstrumentError, match='does not report saturation'):
        dev.configure(29, 599, 6)


def test_sensor_error_is_reported():
    dev, _ = make_minipar(spec_error='read_failed')
    with pytest.raises(cap.InstrumentError, match='read_failed'):
        dev.sample()


def test_parse_frame_rejects_incomplete_and_wrong_count():
    with pytest.raises(cap.InstrumentError, match='incomplete'):
        cap.parse_frame('{"device_name":"MiniPAR","sample":[{"set":[{}]}]}', 1)
    text = '{"device_name":"MiniPAR","sample":[{"set":[{},{}]}]}7A1E3AA1\n'
    with pytest.raises(cap.InstrumentError, match='expected 1'):
        cap.parse_frame(text, 1)
    header, outputs = cap.parse_frame('Ready\r\n' + text, 2)
    assert header == {'device_name': 'MiniPAR'} and outputs == [{}, {}]


def test_gain_out_of_range_is_an_error():
    dev, _ = make_minipar()
    with pytest.raises(cap.InstrumentError, match='gain_out_of_range'):
        dev.set_gain_and_sample(13)


def test_channel_wavelengths():
    assert cap.channel_wavelength('f3_475') == 475
    assert cap.channel_wavelength('fxl_600') == 600
    assert cap.channel_wavelength('nir', 'AS7343') == 855
    assert cap.channel_wavelength('clear_0') is None and cap.channel_wavelength('fd_0') is None
    assert cap.channel_wavelength('clear') is None


def test_firmware_names_are_replaced_by_what_the_channels_are():
    assert [cap.channel_name(n, 'AS7343') for n in FIRMWARE_NAMES] == AS7343_NAMES
    assert [cap.channel_name(n, 'AS7343') for n in AS7343_NAMES] == AS7343_NAMES
    assert [cap.channel_name(n, 'AS7341') for n in AS7341_NAMES] == AS7341_NAMES


def test_first_saturated_reading_counts_as_clipped_without_its_flag():
    dev, fw = make_minipar(light=50.0)
    dev.configure(29, 599, 0)
    assert not dev.sample().clipped
    fw.gain = 12
    reading = dev.sample()
    assert reading.sat_kind == 'none' and reading.peak == reading.full_scale - 1
    assert reading.clipped


# =========================================================================================
# Auto-gain
# =========================================================================================

TINT_MS = 30 * 600 * 2.78e-3
FS = 18000


@pytest.mark.parametrize('light', np.logspace(-3, 3, 19))
def test_autogain_lands_in_band_from_every_start(light):
    for start in range(0, 13):
        dev, _ = make_minipar(light=light)
        dev.configure(29, 599, start)
        if light * 0.5 * TINT_MS >= 0.95 * FS:
            with pytest.raises(cap.MeasurementRefused, match='Too bright'):
                cap.autogain_minipar(dev, start)
            continue
        result = cap.autogain_minipar(dev, start)
        fraction = result.reading.gain_ref_fraction
        assert result.reads <= cap.GAIN_MAX_READS + 1
        assert result.reading.gain == result.gain == dev.gain
        assert result.reading.peak_fraction < cap.GAIN_CLIP_FRACTION
        if result.limit == 'dim':
            assert result.gain == 12 and fraction < 0.57
        else:
            # the unclipped gain nearest 80 %: 57-95 %, or 47-57 % when one step up clips
            assert 0.47 <= fraction < 0.95, (light, start, result)
            assert result.limit == ''


def test_autogain_ignores_the_flag_of_the_reading_before():
    # The failure in daylight: the light saturates the gain in use, auto-gain drops to 0.5x,
    # and the reading there, at 1.4 % of range, still carries the old flag.
    light = 0.0144 * FS / (0.5 * TINT_MS)       # 92 % of range at 32x
    for start in (0, 1, 2, 3, 4):
        dev, fw = make_minipar(light=light)
        dev.configure(29, 599, 10)
        dev.sample()
        assert fw.flag_before == 'analog'
        result = cap.autogain_minipar(dev, start)
        assert result.gain == 6 and result.limit == '', (start, result)


@pytest.mark.parametrize('start', range(13))
def test_autogain_gain_does_not_depend_on_where_it_starts(start):
    dev, _ = make_minipar(light=10.4)
    dev.configure(29, 599, start)
    assert cap.autogain_minipar(dev, start).gain == 6


def test_gain_step_finds_the_real_gain():
    # Registers 3 and below read 3 % more than nominal, as on the bench.
    dev, _ = make_minipar(light=30.0, gain_error={g: 1.03 for g in range(4)})
    dev.configure(89, 599, 4)
    step = cap.measure_gain_step(dev, dev.sample().counts)
    assert step['gain'] == 3 and step['gain_x'] == 4.0 and dev.gain == 4
    assert step['ratio_fd'] == pytest.approx(1 / 1.03, abs=1e-3)
    assert step['ratio_clear'] == pytest.approx(1 / 1.03, abs=1e-3)
    assert step['drift'] == 0 and list(step['channels']) == AS7343_NAMES


def test_gain_step_cancels_a_slow_drift():
    dev = FakeDev('a', lambda n: 20.0 * (1 + 0.005 * n))
    dev.set_gain_and_sample(5)
    step = cap.measure_gain_step(dev, dev.sample().counts)
    assert step['ratio_fd'] == pytest.approx(1.0, abs=1e-3)
    assert step['drift'] == pytest.approx(0.01, abs=1e-3)


def test_gain_step_at_the_lowest_gain_goes_up_or_is_left_out():
    for fraction, expected in ((0.3, 1), (0.7, None)):
        dev, _ = make_minipar(light=fraction * FS / (0.5 * TINT_MS))
        dev.configure(29, 599, 0)
        step = cap.measure_gain_step(dev, dev.sample().counts)
        assert (step and step['gain']) == expected and dev.gain == 0


def test_autogain_steps_below_analog_saturation():
    # ASAT fires above light x gain = 400 while the counts are still mid-scale.
    dev, _ = make_minipar(light=50.0, analog_limit=400.0)
    dev.configure(29, 599, 12)
    result = cap.autogain_minipar(dev, 12)
    assert result.reading.sat_kind == 'none'
    assert 50.0 * cap.gain_multiplier(result.gain) <= 400.0


def test_autogain_from_previous_gain_takes_one_read():
    dev, _ = make_minipar(light=20.0)
    first = cap.autogain_minipar(dev, 6)
    again = cap.autogain_minipar(dev, first.gain)
    assert again.reads == 1 and again.gain == first.gain


def test_autogain_stops_at_highest_gain_below_an_early_analog_clip():
    # ASAT fires at gain 10 (512x) while the counts would be only 32 % of range. The
    # search must end at gain 9 (16 %), not fall back to the 4 % reading at gain 7.
    dev, _ = make_minipar(light=0.225, analog_limit=100.0)
    result = cap.autogain_minipar(dev, 6)
    assert result.gain == 9 and dev.gain == 9
    assert result.reading.sat_kind == 'none'
    assert result.limit == 'capped'
    assert 0.15 < result.reading.peak_fraction < 0.17


def test_autogain_in_darkness_ends_at_the_highest_gain():
    dev, _ = make_minipar(light=0.0)
    result = cap.autogain_minipar(dev, 6)
    assert result.gain == 12 and result.limit == 'dim' and dev.gain == 12


def test_gain_reference_is_fd_when_present():
    # A filter channel brighter than fd does not move the target, only the clip check.
    names = ['f1_405', 'clear_0', 'fd_0', 'fd_1']
    reading = cap.MiniParReading(names, np.array([9000.0, 300.0, 4000.0, 4100.0]), 'AS7343',
                                 'none', '0x0000', 9, 29, 599)
    assert reading.gain_ref_name == 'fd'
    assert reading.gain_ref == 4100.0
    assert reading.gain_ref_fraction == pytest.approx(4100 / 18000)
    assert reading.peak_fraction == pytest.approx(0.5)
    as7341 = cap.MiniParReading(AS7341_NAMES, np.linspace(100.0, 1000.0, 10), 'AS7341',
                                'none', '0x0000', 5, 29, 599)
    assert as7341.gain_ref_name == 'peak' and as7341.gain_ref == 1000.0


def test_autogain_aims_fd_at_80_percent_like_the_bench():
    # The bench run: fd at 42 % of range at 256x. One step up puts it at 84 %.
    dev, _ = make_minipar(light=0.42 * 18000 / (256 * TINT_MS))
    result = cap.autogain_minipar(dev, 9)
    assert result.gain == 10
    assert 0.8 < result.reading.gain_ref_fraction < 0.9


# =========================================================================================
# LR1-B wrapper and port probing
# =========================================================================================

class FakeLr1bDevice:
    """Just enough of lr1b.LR1B for Lr1bRef."""

    def __init__(self, calibration):
        self.calibration = calibration
        self.serial_no = 'ASQ_TEST'
        self.discards = []

    def read_spectrum(self, exposure_ms, discard_first=True):
        self.discards.append(discard_first)
        return make_spectrum(30000.0, exposure_ms)


def make_lr1b_ref(calibration):
    ref = cap.Lr1bRef.__new__(cap.Lr1bRef)
    ref.spec = FakeLr1bDevice(calibration)
    ref.exposure_ms = 10.0
    ref._last_read_end = 0.0
    return ref


def test_lr1b_without_wavelength_calibration_is_detected():
    assert make_lr1b_ref(None).wavelength_range is None
    short = SimpleNamespace(wavelengths=np.arange(100.0))
    assert make_lr1b_ref(short).wavelength_range is None
    full = SimpleNamespace(wavelengths=np.linspace(1017.5, 296.9, 3648))
    assert make_lr1b_ref(full).wavelength_range == pytest.approx((296.9, 1017.5))


def test_lr1b_flushes_only_after_a_pause(monkeypatch):
    monkeypatch.setattr(cap.Lr1bRef, 'FLUSH_AFTER_IDLE_S', 0.05)
    ref = make_lr1b_ref(None)
    ref.read()                      # first read: idle since start-up
    ref.read()                      # straight after
    time.sleep(0.08)
    ref.read()                      # after a pause
    assert ref.spec.discards == [True, False, True]


def test_busy_port_is_recognised():
    # pyserial's messages on Windows for a port held by another program, and for a gone one
    assert cap._port_busy("could not open port 'COM67': PermissionError(13, 'Access is "
                          "denied.', None, 5)")
    assert not cap._port_busy("could not open port 'COM9': FileNotFoundError(2, 'The system "
                              "cannot find the file specified.', None, 2)")


# =========================================================================================
# Stability gate and measure_once
# =========================================================================================

class FakeDev:
    """A miniPAR without the protocol: counts follow light(n) x gain."""

    def __init__(self, label, light, max_gain=12):
        self.label, self.port, self.mac, self.firmware = label, 'COM1', None, '1.06'
        self.model = 'AS7343'
        self.light = light              # callable: sample index -> light
        self.max_gain = max_gain
        self.gain, self.atime, self.astep = 6, 29, 599
        self.n = 0
        self.change_settings_at = None

    def _reading(self):
        self.n += 1
        gain_x = cap.gain_multiplier(self.gain)
        shape = np.linspace(0.3, 1.0, 18)
        counts = np.minimum(np.round(self.light(self.n) * shape * gain_x * TINT_MS), FS)
        gain = self.gain
        if self.change_settings_at is not None and self.n >= self.change_settings_at:
            gain = 1
        return cap.MiniParReading(AS7343_NAMES, counts, 'AS7343', 'none', '0x0000', gain,
                                  self.atime, self.astep)

    def sample(self):
        return self._reading()

    def set_gain_and_sample(self, gain):
        self.gain = gain
        return self._reading()

    def close(self):
        pass


class FakeTia:
    label = 'PAR sensor'

    def __init__(self, value=lambda n: 100.0):
        self.value, self.n = value, 0

    def par(self):
        self.n += 1
        return self.value(self.n)

    def close(self):
        pass


def make_spectrum(level, exposure_ms=100.0, saturate=False):
    wl = np.linspace(1017.5, 296.9, 3648)          # device order is descending
    raw = 6000 + level * np.exp(-((wl - 450) / 60) ** 2)
    if saturate:
        raw[100] = 65535
    return lr1b.Spectrum(wavelengths=wl, raw=raw, exposure_ms=exposure_ms, dark_offset=6000.0)


class FakeLr1b:
    label = 'LR1-B'
    serial_no = 'ASQ_TEST'
    calibration_text = 'LR2B4.0 c.N 3163'

    def __init__(self, level=lambda n: 30000.0, saturate_at=()):
        self.level, self.saturate_at, self.n = level, set(saturate_at), 0
        self.exposure_ms = 100.0

    def autogain(self):
        return SimpleNamespace(exposure_ms=self.exposure_ms,
                               spectrum=make_spectrum(30000.0, self.exposure_ms))

    def read(self):
        self.n += 1
        return make_spectrum(self.level(self.n), self.exposure_ms,
                             saturate=self.n in self.saturate_at)

    def close(self):
        pass


def make_session(tmp_path, devices=None, tia=None, lr=None):
    session = cap.Session(tmp_path)
    session.devices = devices if devices is not None else [
        FakeDev(f'miniPAR_3CDC750C0{i}F4', lambda n: 20.0) for i in range(3)]
    session.tia = tia if tia is not None else FakeTia()
    session.lr1b = lr if lr is not None else FakeLr1b()
    session.ready = True
    return session


def test_steady_light_is_stable_after_one_window():
    devs = [FakeDev('a', lambda n: 5.0)]
    stab = cap.wait_for_stability(devs, FakeTia(), FakeLr1b(), 0.01, timeout_s=2)
    assert stab.stable and stab.n_samples == cap.STABLE_WINDOW
    assert stab.clipped_by is None
    assert set(stab.spreads) == {'a', 'PAR sensor', 'LR1-B'}
    assert set(stab.within) == {'a', 'PAR sensor'}


def test_varying_lr1b_does_not_hold_up_the_measurement():
    lr = FakeLr1b(level=lambda n: 30000.0 * (1 + 0.02 * (n % 2)))   # flickers by 2 %
    stab = cap.wait_for_stability([FakeDev('a', lambda n: 5.0)], FakeTia(), lr, 0.01,
                                  timeout_s=2)
    assert stab.stable and stab.n_samples == cap.STABLE_WINDOW
    assert 'LR1-B' not in stab.within
    assert stab.spreads['LR1-B'] > 0.01             # still measured and reported


def test_lr1b_saturation_stops_the_window():
    lr = FakeLr1b(saturate_at={2})
    stab = cap.wait_for_stability([FakeDev('a', lambda n: 5.0)], None, lr, 0.01,
                                  timeout_s=2)
    assert stab.clipped_by == 'LR1-B' and stab.n_samples == 2


def test_darkness_counts_as_steady():
    devs = [FakeDev('a', lambda n: 0.0)]
    stab = cap.wait_for_stability(devs, FakeTia(lambda n: 0.01 * (n % 2)), None, 0.01,
                                  timeout_s=2)
    assert stab.stable and stab.n_samples == cap.STABLE_WINDOW


def test_settings_change_mid_window_is_an_error():
    dev = FakeDev('a', lambda n: 5.0)
    dev.change_settings_at = 3
    with pytest.raises(cap.InstrumentError, match='settings changed'):
        cap.wait_for_stability([dev], None, None, 0.01, timeout_s=2)


def test_measure_once_saves_record_and_csv(tmp_path):
    session = make_session(tmp_path)
    outcome = session.measure_once(0.02, note='LED panel 50 %', status=lambda s: None)
    assert outcome.saved, outcome.reason
    record = json.loads(outcome.path.read_text(encoding='utf-8'))
    assert record['stable_tol'] == 0.02
    assert record['note'] == 'LED panel 50 %'
    assert record['measurement'] == 1 and record['stable'] is True
    assert record['tia_par'] == 100.0
    assert len(record['lr1b_counts']) == 3648 == len(record['lr1b_wavelengths_nm'])
    assert record['lr1b_wavelengths_nm'][0] < record['lr1b_wavelengths_nm'][-1]
    assert len(record['minipars']) == 3
    assert record['stability_checked'] == [d.label for d in session.devices] + ['PAR sensor']
    assert record['lr1b_spread'] is not None
    mp = record['minipars'][0]
    assert list(mp['channels']) == AS7343_NAMES
    assert record['schema'] == 'minipar-capture/2'
    assert mp['gain_target'] == 0.8 and mp['gain_ref'] == 'fd'
    assert mp['gain_step']['gain'] == mp['gain'] - 1
    assert mp['gain_step']['ratio_fd'] == pytest.approx(1.0, abs=1e-3)
    assert 0.47 <= mp['gain_ref_fraction'] < 0.95
    csv_path = tmp_path / 'measurements_AS7343_18ch.csv'
    lines = csv_path.read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1 + 3
    assert lines[0].startswith('measurement,measurement_uid,timestamp,note,stable_tol')
    assert 'LED panel 50 %' in lines[1] and ',0.02,' in lines[1]

    second = session.measure_once(0.02, status=lambda s: None)
    assert second.record['measurement'] == 2


def test_failed_gain_step_does_not_cost_the_measurement(tmp_path, monkeypatch):
    session = make_session(tmp_path)

    def broken(self, gain):
        if self.n > 3:                              # after auto-gain
            raise cap.InstrumentError('no answer')
        return FakeDev._reading(self)

    for dev in session.devices:
        monkeypatch.setattr(dev, 'set_gain_and_sample', functools.partial(broken, dev))
        dev.gain, session._gains[dev.label] = 4, 4
    outcome = session.measure_once(0.01, status=lambda s: None)
    assert outcome.saved and outcome.record['minipars'][0]['gain_step'] is None


def test_coverage_lists_the_bands_still_short(tmp_path, capsys):
    assert [n for _, _, n in cap.par_coverage([1.9, 2.0, 300.0, 5000.0, None])] == \
        [1, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1]
    text = cap.coverage_text([300.0] * cap.COVERAGE_GOAL)
    assert '250-500: 10' in text and '250-500' not in text.splitlines()[1]
    assert '1500-2300' in text.splitlines()[1] and '0-2' not in text.splitlines()[1].split()
    session = make_session(tmp_path)
    session._report(session.measure_once(0.01, status=lambda s: None), 0.01)
    assert '100-250: 1' in capsys.readouterr().out


def test_measure_once_retries_once_after_saturation(tmp_path):
    lr = FakeLr1b(saturate_at={2})
    session = make_session(tmp_path, lr=lr)
    outcome = session.measure_once(0.01, status=lambda s: None)
    assert outcome.saved
    lr_twice = FakeLr1b(saturate_at=set(range(1, 100)))
    session = make_session(tmp_path / 'b', lr=lr_twice)
    outcome = session.measure_once(0.01, status=lambda s: None)
    assert not outcome.saved and 'saturated twice' in outcome.reason
    assert not (tmp_path / 'b' / cap.RECORD_SUBDIR).exists()


def test_unstable_measurement_is_not_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, 'STABLE_TIMEOUT_S', 0.2)
    tia = FakeTia(value=lambda n: 100.0 + 5 * (n % 2))
    session = make_session(tmp_path, tia=tia)
    outcome = session.measure_once(0.01, status=lambda s: None)
    assert not outcome.saved
    assert 'PAR sensor' in outcome.reason and 'limit 1 %' in outcome.reason
    assert not (tmp_path / cap.RECORD_SUBDIR).exists()
    assert not list(tmp_path.glob('*.csv'))


def test_too_bright_is_refused(tmp_path):
    devs = [FakeDev('a', lambda n: 1e6)]
    session = make_session(tmp_path, devices=devs)
    with pytest.raises(cap.MeasurementRefused, match='Too bright for a'):
        session.measure_once(0.01, status=lambda s: None)


def test_measure_loop_y_then_stop(tmp_path, monkeypatch, capsys):
    session = make_session(tmp_path)
    answers = iter(['y', 'n'])
    monkeypatch.setattr('builtins.input', lambda prompt='': next(answers))
    session.measure_loop(stable_tol=0.01, note='x')
    out = capsys.readouterr().out
    assert 'Saved measurement 1' in out
    assert '1 measurement(s) saved in this session' in out


def test_locked_csv_keeps_the_measurement_and_catches_up(tmp_path, monkeypatch):
    session = make_session(tmp_path)
    real_append = cap.append_csv
    calls = {'n': 0}

    def locked_once(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 1:
            raise PermissionError(13, 'Permission denied')
        return real_append(*args, **kwargs)

    monkeypatch.setattr(cap, 'append_csv', locked_once)
    first = session.measure_once(0.01, status=lambda s: None)
    assert first.saved and 'open in Excel' in first.csv_note
    assert first.path.exists()
    assert (tmp_path / cap.CSV_PENDING_NAME).exists()
    second = session.measure_once(0.01, status=lambda s: None)
    assert second.saved and second.csv_note == ''
    assert not (tmp_path / cap.CSV_PENDING_NAME).exists()
    rows = (tmp_path / 'measurements_AS7343_18ch.csv').read_text(encoding='utf-8').splitlines()
    measurements = [line.split(',')[0] for line in rows[1:]]
    assert measurements == ['1', '1', '1', '2', '2', '2']


def test_csv_with_other_channels_goes_to_a_new_file(tmp_path):
    record = {'measurement': 1, 'measurement_uid': 'u', 'timestamp': 't', 'note': '',
              'stable_tol': 0.01, 'tia_par': None, 'lr1b_exposure_ms': None,
              'lr1b_peak_counts': None, 'lr1b_peak_nm': None, 'lr1b_peak_fraction': None,
              'minipars': [{'label': 'm', 'mac': None, 'port': 'COM1', 'firmware': '1.06',
                            'sensor': 'AS7343', 'gain': 1, 'gain_x': 1.0, 'atime': 29,
                            'astep': 599, 'tint_ms': 50.04, 'full_scale': 18000,
                            'peak_fraction': 0.5, 'sat_kind': 'none', 'sat_mask': '0x0000',
                            'spread': 0.001, 'channels': {'a_450': 1.0, 'b_500': 2.0}}]}
    first = cap.append_csv(record, tmp_path, 'r1.json')
    record['minipars'][0]['channels'] = {'c_450': 1.0, 'd_500': 2.0}
    second = cap.append_csv(record, tmp_path, 'r2.json')
    assert first[0].name == 'measurements_AS7343_2ch.csv'
    assert second[0].name == 'measurements_AS7343_2ch_2.csv'


def test_plots_and_summary_render(tmp_path):
    session = make_session(tmp_path)
    outcome = session.measure_once(0.01, status=lambda s: None)
    table = cap.summary_table(outcome.record, outcome.stability, 0.01)
    assert list(table.index) == [d.label for d in session.devices] + ['PAR sensor', 'LR1-B']
    assert (table['Status'].iloc[:-1] == 'OK').all()
    assert table.loc['LR1-B', 'Status'] == 'OK, not in the stability check'
    assert table['Signal'].iloc[0].startswith('fd ')
    fig = cap.show_plots(outcome.record, outcome.stability, 0.01,
                         [d.label for d in session.devices])
    assert len(fig.axes) == 3


# =========================================================================================
# openJII
# =========================================================================================

TABLE = 'miniqin_as7343_calibration'


class FakeResp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body) if body is not None else ''

    def json(self):
        if self._body is None:
            raise ValueError('no body')
        return self._body


class FakeApi:
    """The openJII routes the sync uses, with the backend's status codes and error codes."""

    def __init__(self, table_exists=False, can_manage=True, supports_client_id=True):
        self.table_id = str(uuid.uuid4()) if table_exists else None
        self.table_listed = table_exists
        self.can_manage = can_manage
        self.supports_client_id = supports_client_id
        self.records = {}            # upload id -> upload record
        self.rows = {}               # upload id -> rows
        self.valid_keys = {'jii_good'}
        self.drop_reply_once = False
        self.hide_from_list = set()

    def request(self, method, url, headers=None, params=None, data=None, files=None,
                timeout=None):
        if headers.get('x-api-key') not in self.valid_keys:
            return FakeResp(401, {'message': 'Unauthorized'})
        path = url.split('/experiments/', 1)[1].split('/', 1)[1]
        if method == 'GET' and path == 'tables':
            tables = [{'identifier': 'raw_data', 'tableType': 'static', 'displayName': 'raw_data'}]
            if self.table_listed:
                tables.append({'identifier': self.table_id, 'tableType': 'upload',
                               'displayName': TABLE, 'totalRows': 0})
            return FakeResp(200, tables)
        if method == 'GET' and path == 'data/uploads':
            assert params == {'uploadTableName': TABLE}
            listed = [r for k, r in self.records.items() if k not in self.hide_from_list]
            return FakeResp(200, {'uploads': list(reversed(listed))[:50]})
        if method == 'POST' and path == 'data/uploads':
            return self._upload(data, files)
        raise AssertionError(f'unexpected {method} {path}')

    def _upload(self, fields, files):
        assert list(fields)[:2] == ['uploadId', 'sourceKind'] and fields['sourceKind'] == 'json'
        name, payload, mime = files['files']
        assert name.endswith('.json') and mime == 'application/json'
        upload_id = fields['uploadId'] if self.supports_client_id else str(uuid.uuid4())
        if upload_id in self.records:
            return FakeResp(409, {'message': 'This upload id is already in use',
                                  'code': 'UPLOAD_ID_TAKEN'})
        if fields['targetKind'] == 'new':
            if not self.can_manage:
                return FakeResp(403, {'message': 'Creating a new data table requires '
                                                 'experiment management access'})
            creators = [r for r in self.records.values() if r['targetKind'] == 'new']
            if any(r['status'] in cap._IN_FLIGHT for r in creators):
                return FakeResp(409, {'message': 'Another upload is already creating a table '
                                                 f"named '{TABLE}' in this experiment",
                                      'code': 'UPLOAD_TABLE_NAME_TAKEN'})
            # repository: a failed not_queryable/unknown run still holds the name
            held = any(r['status'] == 'failed' and r['errorCode'] in ('not_queryable', 'unknown')
                       for r in creators)
            if self.table_listed or held:
                return FakeResp(409, {'message': f"A table named '{TABLE}' already exists in "
                                                 'this experiment',
                                      'code': 'UPLOAD_TABLE_NAME_TAKEN'})
            self.table_id = str(uuid.uuid4())
        elif fields['uploadTableId'] != self.table_id or not self.table_listed:
            return FakeResp(404, {'message': 'No upload table with id'})
        self.records[upload_id] = {'uploadId': upload_id, 'uploadTableId': self.table_id,
                                   'uploadTableName': TABLE, 'status': 'queued',
                                   'targetKind': fields['targetKind'], 'rowCount': None,
                                   'errorCode': None, 'completedAt': None}
        self.rows[upload_id] = json.loads(payload)
        if self.drop_reply_once:
            self.drop_reply_once = False
            raise ConnectionError('reply lost')
        return FakeResp(201, {'uploadId': upload_id, 'uploadTableId': self.table_id,
                              'uploadTableName': TABLE, 'files': [{'fileName': name,
                                                                   'filePath': '/x'}]})

    def finish(self, status='completed', error_code='no_rows', list_table=True):
        for upload_id, record in self.records.items():
            if record['status'] == 'queued':
                record['status'] = status
                record['rowCount'] = len(self.rows[upload_id]) if status == 'completed' else 0
                record['errorCode'] = None if status == 'completed' else error_code
                record['completedAt'] = (datetime.now(timezone.utc).isoformat()
                                         .replace('+00:00', 'Z'))
        if status == 'completed' and self.table_id and list_table:
            self.table_listed = True

    def received_uids(self, completed_only=True):
        return [row['measurement_uid'] for upload_id, rows in self.rows.items()
                if not completed_only or self.records[upload_id]['status'] == 'completed'
                for row in rows]


def fake_records(n, start=1):
    return [{'measurement_uid': str(uuid.uuid4()), 'measurement': i, 'minipars': [],
             'lr1b_counts': [1.0, 2.0]} for i in range(start, start + n)]


def sync(api, records, state, key='jii_good'):
    lines = []
    client = cap.OpenJII(key, http=api)
    summary = cap.run_sync(client, records, state, lambda s: None, out=lines.append)
    return summary, lines


def test_first_sync_creates_table_then_appends():
    api, records, state = FakeApi(), fake_records(50), {}
    summary, lines = sync(api, records, state)
    assert summary['sent_measurements'] == 40
    assert any('Created the table' in line for line in lines)
    assert any('still creating the table' in line for line in lines)
    summary, lines = sync(api, records, state)            # table not processed yet
    assert summary['sent_measurements'] == 0
    api.finish()
    summary, _ = sync(api, records, state)
    assert summary['sent_measurements'] == 10 and summary['left'] == 0
    api.finish()
    summary, _ = sync(api, records, state)
    assert summary['sent_measurements'] == 0
    assert sorted(api.received_uids()) == sorted(r['measurement_uid'] for r in records)
    assert state['upload_table_id'] == api.table_id


def test_batches_of_forty_into_existing_table():
    api, records, state = FakeApi(table_exists=True), fake_records(85), {}
    summary, _ = sync(api, records, state)
    assert summary['sent_uploads'] == 3
    assert [len(rows) for rows in api.rows.values()] == [40, 40, 5]


def test_lost_reply_is_not_sent_twice():
    api, records, state = FakeApi(table_exists=True), fake_records(5), {}
    api.drop_reply_once = True
    saved = []
    client = cap.OpenJII('jii_good', http=api)
    with pytest.raises(cap.OpenJIIError, match='Could not reach'):
        cap.run_sync(client, records, state, lambda s: saved.append(json.dumps(s)),
                     out=lambda line: None)
    # the id was on disk before the POST went out
    before_post = json.loads(saved[-1])
    assert before_post['uploads'][0]['status'] == 'sending'
    # the server's upload list does not show it yet: resent under the same id, refused
    api.hide_from_list = set(api.records)
    summary, _ = sync(api, records, state)
    assert len(api.rows) == 1
    assert state['uploads'][0]['status'] == 'sent' and summary['left'] == 0


def test_interrupted_upload_is_sent_again_under_a_new_id():
    api, records, state = FakeApi(table_exists=True), fake_records(3), {}
    sync(api, records, state)
    api.finish('failed', error_code='transfer_interrupted')
    summary, lines = sync(api, records, state)
    assert summary['sent_measurements'] == 3
    assert [u['status'] for u in state['uploads']] == ['failed', 'sent']
    assert state['uploads'][0]['upload_id'] != state['uploads'][1]['upload_id']
    api.finish()
    summary, lines = sync(api, records, state)
    assert summary['left'] == 0 and any('1 interrupted' in line for line in lines)


@pytest.mark.parametrize('code', ['not_queryable', 'unknown', 'no_rows', 'no_files'])
def test_other_failures_are_reported_not_resent(code):
    api, records, state = FakeApi(table_exists=True), fake_records(3), {}
    sync(api, records, state)
    api.finish('failed', error_code=code)
    summary, lines = sync(api, records, state)
    assert summary['sent_measurements'] == 0 and len(api.rows) == 1
    assert summary['left'] == 3
    assert any(f'failed inside openJII ({code})' in line for line in lines)


def test_failed_first_upload_does_not_strand_the_sync():
    # The upload that creates the table fails before writing anything: the remembered
    # table id is dead, and the next sync must create the table again, not append to it.
    api, records, state = FakeApi(), fake_records(3), {}
    sync(api, records, state)
    assert state['upload_table_id']
    api.finish('failed', error_code='transfer_interrupted')
    summary, lines = sync(api, records, state)
    assert any('Created the table' in line for line in lines)
    assert summary['sent_measurements'] == 3
    api.finish()
    summary, _ = sync(api, records, state)
    assert summary['left'] == 0 and state['upload_table_id'] == api.table_id


def test_table_name_held_by_a_failed_run_is_explained():
    api, records, state = FakeApi(), fake_records(3), {}
    sync(api, records, state)
    api.finish('failed', error_code='not_queryable')
    more = records + fake_records(2, start=4)
    summary, lines = sync(api, more, state)
    assert summary['sent_measurements'] == 0
    assert any('already exists' in line and 'cannot find that table' in line for line in lines)


def test_completed_but_not_yet_listed_waits():
    api, records, state = FakeApi(), fake_records(45), {}
    sync(api, records, state)
    api.finish('completed', list_table=False)
    summary, lines = sync(api, records, state)
    assert summary['sent_measurements'] == 0
    assert any('still creating the table' in line for line in lines)


def test_create_without_admin_rights_explains():
    api, records, state = FakeApi(can_manage=False), fake_records(2), {}
    summary, lines = sync(api, records, state)
    assert summary['sent_measurements'] == 0
    assert any('needs an experiment admin' in line for line in lines)
    assert state['uploads'][0]['status'] == 'sending'


def test_server_without_client_ids_is_followed():
    api, records, state = FakeApi(table_exists=True, supports_client_id=False), fake_records(2), {}
    sync(api, records, state)
    entry = state['uploads'][0]
    assert entry['upload_id'] in api.records and entry['client_upload_id'] != entry['upload_id']
    api.finish()
    summary, _ = sync(api, records, state)
    assert state['uploads'][0]['status'] == 'completed' and summary['left'] == 0


def test_session_sync_replaces_a_refused_stored_key(tmp_path, monkeypatch, capsys):
    api = FakeApi(table_exists=True)
    store = {'key': 'jii_old'}
    monkeypatch.setattr(cap, 'OpenJII', functools.partial(cap.OpenJII, http=api))
    monkeypatch.setattr(cap, '_keyring_get', lambda: store.get('key'))
    monkeypatch.setattr(cap, '_keyring_set', lambda key: store.update(key=key) or True)
    monkeypatch.setattr(cap, '_keyring_delete', lambda: store.pop('key', None))
    monkeypatch.setattr(cap, '_ask_key', lambda: 'jii_good')
    for record in fake_records(4):
        cap._write_json_atomic(tmp_path / cap.RECORD_SUBDIR /
                               f"20261201_000000_{record['measurement']:05d}.json", record)
    session = cap.Session(tmp_path)
    session.sync_openjii()
    out = capsys.readouterr().out
    assert 'refused the stored key' in out
    assert 'Sent 4 measurement(s) in 1 upload(s)' in out
    assert store['key'] == 'jii_good'
    state = json.loads(cap.sync_state_path(tmp_path).read_text(encoding='utf-8'))
    assert state['uploads'][0]['status'] == 'sent'


def test_records_go_to_the_table_of_their_schema(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(cap, '_keyring_get', lambda: 'jii_good')
    monkeypatch.setattr(cap, 'run_sync', lambda client, records, state, save, out, table_name: (
        sent.append((table_name, [r['measurement'] for r in records])), save(state)))
    for record, schema in zip(fake_records(3), ('minipar-capture/1', 'minipar-capture/2',
                                                'minipar-capture/2')):
        cap._write_json_atomic(tmp_path / cap.RECORD_SUBDIR /
                               f"20261201_000000_{record['measurement']:05d}.json",
                               {**record, 'schema': schema})
    cap.Session(tmp_path).sync_openjii()
    assert sent == [('minipar_as7343_calibration', [1]), ('miniqin_as7343_calibration', [2, 3])]
    for table, _ in sent:
        state = json.loads(cap.sync_state_path(tmp_path, table).read_text(encoding='utf-8'))
        assert state['table_name'] == table


def test_session_sync_with_a_wrong_typed_key(tmp_path, monkeypatch, capsys):
    api = FakeApi(table_exists=True)
    monkeypatch.setattr(cap, 'OpenJII', functools.partial(cap.OpenJII, http=api))
    monkeypatch.setattr(cap, '_keyring_get', lambda: None)
    stored = []
    monkeypatch.setattr(cap, '_keyring_set', lambda key: stored.append(key) or True)
    monkeypatch.setattr(cap, '_ask_key', lambda: 'jii_typo')
    record = fake_records(1)[0]
    cap._write_json_atomic(tmp_path / cap.RECORD_SUBDIR / '20261201_000000_00001.json', record)
    cap.Session(tmp_path).sync_openjii()
    assert 'refused this key' in capsys.readouterr().out
    assert stored == [] and not api.rows


# =========================================================================================
# The notebook
# =========================================================================================

def test_notebook_shape():
    path = Path(__file__).with_name('calibration-spec-par-as7343.ipynb')
    nb = json.loads(path.read_text(encoding='utf-8'))
    cells = nb['cells']
    assert len(cells) == 11
    assert [c['cell_type'] for c in cells] == ['markdown'] + ['markdown', 'code'] * 5
    for cell in cells:
        if cell['cell_type'] == 'code':
            assert cell['outputs'] == [] and cell['execution_count'] is None
            compile(''.join(cell['source']), path.name, 'exec')
    code = '\n'.join(''.join(c['source']) for c in cells if c['cell_type'] == 'code')
    for call in ('cap.get_session()', 'session.connect()', 'session.measure_loop(',
                 'session.sync_openjii()', 'session.close()'):
        assert call in code
