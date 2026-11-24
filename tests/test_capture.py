"""Hardware-free tests for realtime_capture.py and the calibration helpers.

Run from the CNAP directory:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

from collections import deque
import csv
import json
import math
import os
from pathlib import Path
import signal
import sys
import tempfile
import time as real_time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cnap_calibration  # noqa: E402
import realtime_capture as rc  # noqa: E402
import recalibrate_beats  # noqa: E402


class FakeTime:
    """Virtual clock: sleep() advances time instantly."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def monotonic_ns(self) -> int:
        return int(self.t * 1e9)

    def time_ns(self) -> int:
        return int((1_700_000_000.0 + self.t) * 1e9)

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def strftime(self, fmt, t=None):
        return real_time.strftime(fmt, t if t is not None else real_time.localtime())

    def localtime(self, *a):
        return real_time.localtime(*a)


class FakeSummary:
    def __init__(self) -> None:
        self.vendor_id = 0
        self.product_id = 0
        self.manufacturer = "fake"
        self.product = "fake"
        self.serial_number = None
        self.identity = 0
        self.bus = None
        self.address = None


class FakeDevice:
    """Synthetic CNAP outputs: pulsatile waveform on ch2, step SYS on ch1, DIA on ch0."""

    ADC_CHANNEL_COUNT = 6

    def __init__(self, clock: FakeTime, *, hr_bpm: float = 72.0, flat_window=(None, None),
                 sigterm_after_reads: int | None = None, signal_to_send=signal.SIGTERM,
                 timeout_reads=(), invalid_reads=(), extra_signal_reads=()) -> None:
        self.clock = clock
        self.start = clock.t
        self.period = 60.0 / hr_bpm
        self.flat_window = flat_window
        self.sigterm_after_reads = sigterm_after_reads
        self.signal_to_send = signal_to_send
        self.timeout_reads = set(timeout_reads)
        self.invalid_reads = set(invalid_reads)
        self.extra_signal_reads = set(extra_signal_reads)
        self.reads = 0
        self.sys_raw = 530
        self.dia_raw = 410

    def summary(self):
        from dataclasses import make_dataclass
        fields = ["vendor_id", "product_id", "manufacturer", "product", "serial_number", "identity", "bus", "address"]
        cls = make_dataclass("S", fields)
        s = FakeSummary()
        return cls(*[getattr(s, f) for f in fields])

    def read_scan(self, channels):
        self.reads += 1
        if self.sigterm_after_reads is not None and self.reads == self.sigterm_after_reads:
            os.kill(os.getpid(), self.signal_to_send)
        if self.reads in self.extra_signal_reads:
            os.kill(os.getpid(), self.signal_to_send)
        if self.reads in self.timeout_reads:
            raise OSError("[Errno 60] Operation timed out")
        t = self.clock.t - self.start
        lo, hi = self.flat_window
        flat = lo is not None and lo <= t < hi
        phase = (t % self.period) / self.period
        pulse = math.exp(-((phase - 0.15) ** 2) / 0.004)
        bp = 330 if flat else int(round(330 + 90 * pulse))
        if self.reads in self.invalid_reads:
            bp = 2000
        values = {0: self.dia_raw, 1: self.sys_raw, 2: bp, 3: 1020, 4: 1020, 5: 1020}
        return [values[c] for c in channels]


def write_calibration(path: Path, payload: dict) -> Path:
    payload.setdefault("valid_from", "2020-01-01")
    payload.setdefault("valid_until", "2099-12-31")
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


SYS_POINTS = {"channel_index": 1, "points": [{"raw": 410, "mmhg": 70}, {"raw": 530, "mmhg": 115}]}
DIA_POINTS = {"channel_index": 0, "points": [{"raw": 410, "mmhg": 70}, {"raw": 530, "mmhg": 115}]}


SYS_DIA_ARGS = [
    "--bp-wave-index", "2", "--sys-index", "1", "--dia-index", "0",
    "--map-index", "3", "--co-index", "4", "--mean-source", "sys-dia",
    "--pressure-full-scale-mmhg", "250", "--status-interval", "0",
]


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


class CalibrationTests(unittest.TestCase):
    def test_two_point_fit_is_exact(self):
        cal = cnap_calibration.fit_points([{"raw": 410, "mmhg": 70}, {"raw": 530, "mmhg": 115}], "sys", 1)
        self.assertAlmostEqual(cal.convert(410), 70.0)
        self.assertAlmostEqual(cal.convert(530), 115.0)
        self.assertIsNone(cal.max_abs_residual_mmhg)

    def test_least_squares_reports_residual(self):
        cal = cnap_calibration.fit_points(
            [{"raw": 400, "mmhg": 60}, {"raw": 500, "mmhg": 100}, {"raw": 600, "mmhg": 141}], "sys", 1
        )
        self.assertAlmostEqual(cal.scale_mmhg_per_raw, 0.405, places=6)
        self.assertGreater(cal.max_abs_residual_mmhg, 0.0)

    def test_rejects_bad_input(self):
        bad = [
            ([{"raw": 400, "mmhg": 60}], "at least 2"),
            ([{"raw": 400, "mmhg": 60}, {"raw": 400, "mmhg": 80}], "distinct"),
            ([{"raw": 400, "mmhg": 100}, {"raw": 500, "mmhg": 60}], "positive"),
            ([{"raw": 400, "mmhg": 60}, {"raw": 401, "mmhg": 100}], "span"),
            ([{"raw": 2000, "mmhg": 60}, {"raw": 500, "mmhg": 100}], "outside"),
            ([{"raw": 400, "mmhg": float("nan")}, {"raw": 500, "mmhg": 100}], "finite"),
        ]
        for points, message in bad:
            with self.subTest(message=message):
                with self.assertRaisesRegex(cnap_calibration.CalibrationError, message):
                    cnap_calibration.fit_points(points, "sys", 1)

    def test_load_rejects_unknown_channel_and_mixed_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_calibration(Path(tmp) / "c.json", {"channels": {"sbp": {"channel_index": 1, "points": []}}})
            with self.assertRaisesRegex(cnap_calibration.CalibrationError, "unknown channel"):
                cnap_calibration.load_calibration(path)
            path = write_calibration(
                Path(tmp) / "d.json",
                {"channels": {"sys": {"channel_index": 1, "points": [], "scale_mmhg_per_raw": 0.3, "offset_mmhg": 0}}},
            )
            with self.assertRaisesRegex(cnap_calibration.CalibrationError, "either"):
                cnap_calibration.load_calibration(path)
            path = write_calibration(Path(tmp) / "e.json", {"channels": {"sys": {
                "points": [{"raw": 410, "mmhg": 70}, {"raw": 530, "mmhg": 115}]}}})
            with self.assertRaisesRegex(cnap_calibration.CalibrationError, "channel_index"):
                cnap_calibration.load_calibration(path)

    def test_date_range(self):
        from datetime import date
        with tempfile.TemporaryDirectory() as tmp:
            path = write_calibration(Path(tmp) / "c.json", {"valid_from": "2026-12-01", "valid_until": "2026-12-31",
                                                            "channels": {"sys": SYS_POINTS}})
            cal = cnap_calibration.load_calibration(path)
            cal.check_date(date(2026, 12, 15))
            with self.assertRaisesRegex(cnap_calibration.CalibrationError, "before valid_from"):
                cal.check_date(date(2026, 7, 1))


class BeatLogicTests(unittest.TestCase):
    def test_interval_excludes_previous_peak(self):
        history = deque({"sample_index": i} for i in range(10))
        picked = rc.samples_for_interval(history, start_sample_index=3, end_sample_index=6)
        self.assertEqual([s["sample_index"] for s in picked], [4, 5, 6])

    def test_flat_map_blanks_reconstructed_values(self):
        flat = deque([98.18] * 20)
        self.assertEqual(rc.judge_map_state(flat, min_beats=10, max_sd_mmhg=0.5), "flat")
        self.assertEqual(rc.judge_map_state(deque([98.0] * 5), min_beats=10, max_sd_mmhg=0.5), "pending")
        moving = deque([90.0 + (i % 5) for i in range(20)])
        self.assertEqual(rc.judge_map_state(moving, min_beats=10, max_sd_mmhg=0.5), "ok")
        result = rc.beat_pressure_values(
            mean_source="map", bp_interval_values=[80.0, 120.0], map_value_for_row=98.18,
            sys_direct_for_row=None, dia_direct_for_row=None, map_state="flat",
        )
        self.assertEqual(result, (None, None, None, None, "map-flat"))

    def test_peak_requires_consecutive_samples(self):
        history = deque([
            {"sample_index": 7, "bp_raw": 400},
            {"sample_index": 9, "bp_raw": 420},
            {"sample_index": 10, "bp_raw": 410},
        ])
        raw = deque([330, 420] * 10)
        self.assertIsNone(rc.detect_stream_peak(
            history, raw, last_peak_sample_index=None, min_interval_s=0.4,
            sample_rate_hz=100, min_std_raw=1, min_range_raw=1))
        history[0]["sample_index"] = 8
        self.assertIsNotNone(rc.detect_stream_peak(
            history, raw, last_peak_sample_index=None, min_interval_s=0.4,
            sample_rate_hz=100, min_std_raw=1, min_range_raw=1))

    def test_implausible_sys_dia_is_blanked(self):
        result = rc.beat_pressure_values(
            mean_source="sys-dia", bp_interval_values=[80.0, 120.0], map_value_for_row=None,
            sys_direct_for_row=70.0, dia_direct_for_row=115.0, map_state="ok",
        )
        self.assertEqual(result, (None, None, None, None, "sys-dia-invalid"))

    def test_diagnose_volts_follow_offset_binary(self):
        self.assertAlmostEqual(rc.adc_volts_from_raw(512), 0.0)
        self.assertAlmostEqual(rc.adc_volts_from_raw(0), -2.5)


class LoggerSimulationTests(unittest.TestCase):
    def run_logger(self, extra_args, device_kwargs=None, duration="40"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "CNAP"
        root.mkdir()
        archive = Path(tmp.name) / "archive"
        clock = FakeTime()
        device = FakeDevice(clock, **(device_kwargs or {}))
        args = rc.build_parser().parse_args(
            [*SYS_DIA_ARGS, "--session-id", "sim", "--duration", duration,
             "--archive-root", str(archive), *extra_args]
        )
        self.last_meta_path = root / "captures" / "sim" / "sim_beats.json"
        with mock.patch.object(rc, "time", clock):
            rc.run_logger(root, args, device)
        session_dir = root / "captures" / "sim"
        beats = read_csv(session_dir / "sim_beats.csv")
        meta = json.loads((session_dir / "sim_beats.json").read_text())
        return beats, meta, session_dir, archive / "sim", root

    def test_segments_numbering_metadata_and_raw_stream(self):
        beats, meta, session_dir, archive_dir, _ = self.run_logger([], {"flat_window": (15.0, 25.0)})
        self.assertGreater(len(beats), 20)
        self.assertEqual(meta["beats_written"], len(beats))
        self.assertEqual(meta["recording_segments"], 2)
        self.assertEqual({b["記録区間"] for b in beats}, {"1", "2"})
        counts = [int(b["計測回数"]) for b in beats]
        self.assertEqual(counts, list(range(1, len(beats) + 1)))
        elapsed = [float(b["経過時間"]) for b in beats]
        self.assertEqual(elapsed, sorted(elapsed))
        self.assertEqual(meta["status"], "completed")
        self.assertIsNotNone(meta["stopped_at"])
        # Channel definitions must survive the final metadata rewrite.
        self.assertEqual(meta["sys_channel"]["index"], 1)
        self.assertEqual(meta["dia_channel"]["index"], 0)
        self.assertIn("conversion_assumptions", meta)
        self.assertIn("250", meta["conversion_assumptions"]["uncalibrated_pressure_formula"])
        hr = [float(b["Beat HR [bpm]"]) for b in beats]
        self.assertTrue(all(abs(v - 72.0) < 2.0 for v in hr), hr[:5])
        raw_rows = read_csv(session_dir / "sim_raw.csv")
        self.assertGreater(len(raw_rows), 3900)
        self.assertEqual({r["recording"] for r in raw_rows}, {"0", "1"})
        for name in ("sim_beats.csv", "sim_beats.json", "sim_raw.csv"):
            self.assertTrue((archive_dir / name).exists(), name)
        self.assertEqual({b["Beat Pressure Conversion"] for b in beats}, {"full_scale"})

    def test_calibration_is_applied_to_sys_dia(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = write_calibration(Path(tmp) / "cal.json", {"channels": {"sys": SYS_POINTS, "dia": DIA_POINTS}})
            beats, meta, *_ = self.run_logger(["--calibration", str(cal)], duration="10")
        self.assertTrue(beats)
        for b in beats:
            self.assertAlmostEqual(float(b["Beat Sys [mmHg]"]), 115.0, places=6)
            self.assertAlmostEqual(float(b["Beat Dia [mmHg]"]), 70.0, places=6)
            self.assertAlmostEqual(float(b["Beat PP [mmHg]"]), 45.0, places=6)
            self.assertEqual(b["Beat Pressure Conversion"], "calibrated")
        self.assertEqual(meta["beat_pressure_conversion"], "calibrated")
        self.assertEqual(meta["calibration"]["channels"]["sys"]["n_points"], 2)
        self.assertEqual(meta["sys_channel"]["conversion"], "calibrated")

    def test_partial_calibration_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cal = write_calibration(Path(tmp) / "cal.json", {"channels": {"sys": SYS_POINTS}})
            with self.assertRaisesRegex(cnap_calibration.CalibrationError, "dia"):
                self.run_logger(["--calibration", str(cal)], duration="5")

    def test_calibration_channel_mismatch_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            swapped = dict(SYS_POINTS, channel_index=0)
            cal = write_calibration(Path(tmp) / "cal.json", {"channels": {"sys": swapped, "dia": DIA_POINTS}})
            with self.assertRaisesRegex(cnap_calibration.CalibrationError, "ch0, but this capture reads 'sys' from ch1"):
                self.run_logger(["--calibration", str(cal)], duration="5")

    def test_sigint_stops_cooperatively(self):
        beats, meta, *_ = self.run_logger(
            [], {"sigterm_after_reads": 3000, "signal_to_send": signal.SIGINT}, duration="0"
        )
        self.assertEqual(meta["stop_reason"], "interrupted")
        self.assertEqual(meta["status"], "completed")
        self.assertEqual(meta["beats_written"], len(beats))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_timeouts_drop_affected_beats_and_respect_duration(self):
        beats, meta, *_ = self.run_logger([], {"timeout_reads": range(1500, 1520)}, duration="30")
        # Each scan tries 1 + --ad-read-retries (3) reads, so 20 failing reads = 5 scan timeouts.
        self.assertEqual(meta["ad_read_timeouts"], 5)
        self.assertEqual(meta["gap_invalidated_intervals"], 1)
        self.assertEqual(meta["beats_written"], len(beats))
        # 20 missing scans (0.2 s) must not appear as a short/long beat.
        hr = [float(b["Beat HR [bpm]"]) for b in beats]
        self.assertTrue(all(abs(v - 72.0) < 2.0 for v in hr))
        # Every read timing out still ends at --duration.
        beats, meta, *_ = self.run_logger([], {"timeout_reads": range(1, 10_000)}, duration="5")
        self.assertEqual(meta["beats_written"], 0)
        self.assertLess(meta["samples_polled"], 1000)

    def test_repeated_sigint_keeps_counts_consistent(self):
        beats, meta, *_ = self.run_logger(
            [], {"sigterm_after_reads": 3000, "signal_to_send": signal.SIGINT,
                 "extra_signal_reads": {3001, 3002}}, duration="0"
        )
        self.assertEqual(meta["stop_reason"], "interrupted")
        self.assertEqual(meta["beats_written"], len(beats))

    def test_invalid_scan_and_recovered_retry_are_gaps(self):
        beats, meta, session_dir, *_ = self.run_logger(
            [], {"invalid_reads": {1500}, "timeout_reads": {2500}}, duration="30")
        self.assertEqual(meta["ad_read_timeouts"], 1)          # the out-of-range scan
        self.assertEqual(meta["ad_recovered_after_retry"], 1)  # timeout then successful retry
        self.assertEqual(meta["beats_written"], len(beats))
        raw_rows = read_csv(session_dir / "sim_raw.csv")
        self.assertEqual(sum(r["ad_timeout"] == "1" for r in raw_rows), 1)
        late = [r for r in raw_rows if r["ad_timeout"] == "2"]
        self.assertEqual(len(late), 1)
        self.assertNotEqual(late[0]["bp_wave_raw"], "")
        self.assertFalse(list(session_dir.parent.parent.rglob(".*.partial")))
        self.assertTrue(all(abs(float(b["Beat HR [bpm]"]) - 72.0) < 2.0 for b in beats))

    def test_initial_archive_failure_still_finalizes_local_json(self):
        real_write_json = rc.write_json

        def flaky(path, payload):
            if "archive" in str(path) and payload.get("status") == "running":
                raise OSError("archive volume unavailable")
            real_write_json(path, payload)

        # The archive is only a mirror: its failure is recorded and recording goes on.
        with mock.patch.object(rc, "write_json", flaky):
            beats, meta, *_ = self.run_logger([], duration="5")
        self.assertTrue(beats)
        self.assertEqual(meta["status"], "completed")
        self.assertIn("archive volume unavailable", meta["archive_error"])

    def test_unavailable_archive_does_not_stop_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not_a_dir"
            blocker.write_text("file where the archive directory should be")
            beats, meta, *_ = self.run_logger(["--archive-root", str(blocker)], duration="10")
        self.assertTrue(beats)
        self.assertEqual(meta["status"], "completed")
        self.assertIn("archive_error", meta)
        self.assertEqual(len(meta["beats_csv_sha256"]), 64)

    def test_short_activity_window_keeps_whole_beats(self):
        beats, meta, *_ = self.run_logger(["--activity-window-s", "1.0"], duration="20")
        self.assertTrue(beats)
        self.assertEqual(meta["dropped_incomplete_beats"], 0)

    def _lock_holder(self, root: Path, *, ignore_sigterm: bool):
        import subprocess
        code = (
            "import fcntl, os, signal, sys, time\n"
            f"signal.signal(signal.SIGTERM, signal.SIG_IGN if {ignore_sigterm} else signal.SIG_DFL)\n"
            "f = open(sys.argv[1], 'a+'); fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
            "f.seek(0); f.truncate(); f.write(str(os.getpid()) + '\\n'); f.flush()\n"
            "print('locked', flush=True); time.sleep(60)\n"
        )
        lock = root / "captures" / rc.LOCK_FILENAME
        lock.parent.mkdir(parents=True, exist_ok=True)
        child = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (child.kill(), child.wait(), child.stdout.close()))
        self.assertEqual(child.stdout.readline().strip(), "locked")
        return child

    def test_take_over_stops_holder_but_never_sigkills(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = self._lock_holder(root, ignore_sigterm=False)
            handle = rc.acquire_capture_lock(root, take_over=True)
            handle.close()
            self.assertIsNotNone(child.wait(timeout=5))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = self._lock_holder(root, ignore_sigterm=True)
            with mock.patch.object(rc, "DEFAULT_TAKEOVER_WAIT_S", 1.0):
                with self.assertRaisesRegex(rc.DeviceBusyError, "kill -9"):
                    rc.acquire_capture_lock(root, take_over=True)
            self.assertIsNone(child.poll())  # still alive: no SIGKILL was sent

    def test_capture_lock_blocks_second_logger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = rc.acquire_capture_lock(root, take_over=False)
            try:
                with self.assertRaisesRegex(rc.DeviceBusyError, "--take-over"):
                    rc.acquire_capture_lock(root, take_over=False)
            finally:
                first.close()
            second = rc.acquire_capture_lock(root, take_over=False)
            second.close()

    def test_sigterm_finalizes_files(self):
        beats, meta, session_dir, archive_dir, _ = self.run_logger(
            [], {"sigterm_after_reads": 3000}, duration="0"
        )
        self.assertEqual(meta["stop_reason"], "terminated:SIGTERM")
        self.assertEqual(meta["beats_written"], len(beats))
        self.assertTrue((archive_dir / "sim_beats.csv").exists())
        archived_meta = json.loads((archive_dir / "sim_beats.json").read_text())
        self.assertEqual(archived_meta["stop_reason"], "terminated:SIGTERM")
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)


class RecalibrateTests(unittest.TestCase):
    FIELDS = ["開始時刻", "BP waveform Raw", "BP waveform [mmHg]", "MAP Raw", "MAP [mmHg]", "SYS Raw", "DIA Raw",
              "Beat Sys [mmHg]", "Beat Mean [mmHg]", "Beat Dia [mmHg]", "Beat PP [mmHg]", "Beat Mean Source",
              "SYS [mmHg]", "DIA [mmHg]"]

    def make_capture(self, tmp: Path, meta: dict | None) -> Path:
        src = tmp / "x_beats.csv"
        with src.open("w", encoding="utf-8", newline="") as h:
            w = csv.DictWriter(h, fieldnames=self.FIELDS)
            w.writeheader()
            base = {"開始時刻": "2026-12-05T10:00:00.000+09:00", "BP waveform Raw": 400,
                    "BP waveform [mmHg]": 97.7, "MAP Raw": 1020, "MAP [mmHg]": 249.3}
            w.writerow({**base, "SYS Raw": 530, "DIA Raw": 410, "Beat Sys [mmHg]": 129.5,
                        "Beat Dia [mmHg]": 100.2, "Beat Mean Source": "sys-dia"})
            w.writerow({**base, "SYS Raw": "", "DIA Raw": "", "Beat Sys [mmHg]": 120,
                        "Beat Dia [mmHg]": 80, "Beat Mean Source": "map"})
            w.writerow({**base, "SYS Raw": 5000, "DIA Raw": -1, "Beat Sys [mmHg]": 1,
                        "Beat Dia [mmHg]": 1, "Beat Mean Source": "sys-dia"})
        if meta is not None:
            src.with_suffix(".json").write_text(json.dumps(meta), encoding="utf-8")
        return src

    def calibration(self, tmp: Path, **extra) -> Path:
        payload = {"valid_from": "2026-12-01", "valid_until": "2026-12-31", "channels": {
            "sys": SYS_POINTS,
            "dia": {"channel_index": 0, "scale_mmhg_per_raw": 0.375, "offset_mmhg": -83.75},
        }}
        payload.update(extra)
        return write_calibration(tmp / "cal.json", payload)

    META = {"started_at": "2026-12-05T10:00:00.000+09:00", "sys_channel": {"index": 1}, "dia_channel": {"index": 0}}

    def test_offline_recalibration_only_touches_valid_sys_dia_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = self.make_capture(tmp, self.META)
            before = src.read_bytes()
            cal = self.calibration(tmp)
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), str(src)]), 0)
            self.assertEqual(src.read_bytes(), before)
            rows = read_csv(tmp / "x_beats_calibrated.csv")
            self.assertAlmostEqual(float(rows[0]["Beat Sys [mmHg]"]), 115.0)
            self.assertAlmostEqual(float(rows[0]["Beat Dia [mmHg]"]), 70.0)
            self.assertAlmostEqual(float(rows[0]["Beat PP [mmHg]"]), 45.0)
            self.assertEqual(rows[0]["Beat Pressure Conversion"], "calibrated-offline")
            # Uncalibrated channels are blanked rather than left in legacy units.
            self.assertEqual(rows[0]["BP waveform [mmHg]"], "")
            self.assertEqual(rows[0]["MAP [mmHg]"], "")
            self.assertEqual(rows[1]["Beat Sys [mmHg]"], "")
            self.assertEqual(rows[1]["MAP [mmHg]"], "")
            self.assertEqual(rows[1]["Beat Mean Source"], "map-not-recalibrated")
            self.assertEqual(rows[2]["Beat Sys [mmHg]"], "")
            self.assertEqual(rows[2]["Beat Mean Source"], "sys-dia-invalid-raw")
            # A second run must not silently replace the output.
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), str(src)]), 1)

    def test_optional_channels_need_verified_wiring_and_pairs_must_be_plausible(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cal = self.calibration(tmp, channels={
                "sys": SYS_POINTS,
                "dia": {"channel_index": 0, "scale_mmhg_per_raw": 0.375, "offset_mmhg": -83.75},
                "map": {"channel_index": 3, "scale_mmhg_per_raw": 0.25, "offset_mmhg": 0.0},
            })
            src = self.make_capture(tmp, self.META)  # no map_channel in metadata
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), str(src)]), 0)
            rows = read_csv(tmp / "x_beats_calibrated.csv")
            self.assertEqual(rows[0]["MAP [mmHg]"], "")
            # A mismatched optional channel blanks that column but keeps SYS/DIA.
            src = self.make_capture(tmp, {**self.META, "map_channel": {"index": 4}})
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), "--overwrite", str(src)]), 0)
            rows = read_csv(tmp / "x_beats_calibrated.csv")
            self.assertEqual(rows[0]["MAP [mmHg]"], "")
            self.assertAlmostEqual(float(rows[0]["Beat Sys [mmHg]"]), 115.0)
            sidecar = json.loads((tmp / "x_beats_calibrated.json").read_text())
            self.assertIn("map", sidecar["optional_channel_notes"])
            import hashlib
            self.assertEqual(sidecar["output_csv_sha256"],
                             hashlib.sha256((tmp / "x_beats_calibrated.csv").read_bytes()).hexdigest())
            self.assertFalse(list(tmp.glob(".*.partial")))
            # A second writer on the same output is refused while the first holds the lock.
            import fcntl
            lock = (tmp / ".x_beats_calibrated.csv.lock").open("a+")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), "--overwrite", str(src)]), 1)
            finally:
                lock.close()
            src = self.make_capture(tmp, {**self.META, "map_channel": {"index": 3}})
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), "--overwrite", str(src)]), 0)
            rows = read_csv(tmp / "x_beats_calibrated.csv")
            self.assertAlmostEqual(float(rows[0]["MAP [mmHg]"]), 255.0)
            # SYS raw below DIA raw converts to SYS < DIA and must be rejected.
            swapped = self.calibration(tmp, channels={
                "sys": {"channel_index": 1, "scale_mmhg_per_raw": 0.375, "offset_mmhg": -150.0},
                "dia": {"channel_index": 0, "scale_mmhg_per_raw": 0.375, "offset_mmhg": -83.75},
            })
            self.assertEqual(recalibrate_beats.main(["--calibration", str(swapped), "--overwrite", str(src)]), 0)
            rows = read_csv(tmp / "x_beats_calibrated.csv")
            self.assertEqual(rows[0]["Beat Mean Source"], "sys-dia-invalid")
            self.assertEqual(rows[0]["Beat Sys [mmHg]"], "")

    def test_refuses_mismatched_or_unknown_wiring_and_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cal = self.calibration(tmp)
            src = self.make_capture(tmp, {**self.META, "sys_channel": {"index": 0}, "dia_channel": {"index": 1}})
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), str(src)]), 1)
            src = self.make_capture(tmp, {"started_at": self.META["started_at"]})
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), str(src)]), 1)
            self.assertEqual(recalibrate_beats.main(
                ["--calibration", str(cal), "--assume-sys-index", "1", "--assume-dia-index", "0", str(src)]), 0)
            src = self.make_capture(tmp, {**self.META, "started_at": "2026-07-01T10:00:00+09:00"})
            self.assertEqual(recalibrate_beats.main(["--calibration", str(cal), "--overwrite", str(src)]), 1)
            undated = tmp / "undated.json"
            payload = json.loads(cal.read_text())
            payload.pop("valid_from"); payload.pop("valid_until")
            undated.write_text(json.dumps(payload), encoding="utf-8")
            src = self.make_capture(tmp, self.META)
            self.assertEqual(recalibrate_beats.main(["--calibration", str(undated), "--overwrite", str(src)]), 1)
            self.assertEqual(recalibrate_beats.main(
                ["--calibration", str(undated), "--allow-undated-calibration", "--overwrite", str(src)]), 0)


if __name__ == "__main__":
    unittest.main()
