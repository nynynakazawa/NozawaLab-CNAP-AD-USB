"""Tests for calibration_helper.py using the simulated device from test_capture."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import calibration_helper as ch  # noqa: E402
import realtime_capture as rc  # noqa: E402
import test_capture as tc  # noqa: E402

# Known linear truth used to generate the "screen" values.
SYS_SCALE, SYS_OFFSET = 0.375, -82.33
DIA_SCALE, DIA_OFFSET = 0.300, -56.0
# (start of level in seconds since device start, sys_raw, dia_raw)
LEVELS = [(0, 500, 400), (15, 530, 415), (30, 560, 430), (45, 620, 470)]


def level_at(elapsed: float) -> tuple[int, int]:
    current = LEVELS[0]
    for level in LEVELS:
        if elapsed >= level[0]:
            current = level
    return current[1], current[2]


class SteppedDevice(tc.FakeDevice):
    swap = False

    def read_scan(self, channels):
        sys_raw, dia_raw = level_at(self.clock.t - self.start)
        self.sys_raw, self.dia_raw = (dia_raw, sys_raw) if self.swap else (sys_raw, dia_raw)
        return super().read_scan(channels)


def epoch_ns_at(clock_start: float, elapsed: float) -> int:
    # FakeTime.time_ns = (1.7e9 + t) s, with t starting at clock_start.
    return int((1_700_000_000.0 + clock_start + elapsed) * 1e9)


def screen_for(elapsed: float, *, sys_error: float = 0.0) -> tuple[float, float]:
    sys_raw, dia_raw = level_at(elapsed)
    return round(SYS_SCALE * sys_raw + SYS_OFFSET + sys_error, 1), round(DIA_SCALE * dia_raw + DIA_OFFSET, 1)


def write_marks(path: Path, clock_start: float, entries: list[tuple[float, float, float, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=ch.MARK_FIELDNAMES)
        writer.writeheader()
        for number, (elapsed, sys_value, dia_value, note) in enumerate(entries, start=1):
            ns = epoch_ns_at(clock_start, elapsed)
            writer.writerow({"mark": number, "epoch_ns": ns, "time": ch.iso_from_ns(ns),
                             "screen_sys": sys_value, "screen_dia": dia_value, "note": note})


def standard_marks(*, sys_error_on_first: float = 0.0):
    return [
        (8, *screen_for(8, sys_error=sys_error_on_first), "安静"),
        (22, *screen_for(22), "寒冷"),
        (38, *screen_for(38), "握力"),
        (30, *screen_for(30), "切り替わりの瞬間"),   # straddles a level change
        (53, *screen_for(53), "確認"),
    ]


class HelperTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "CNAP"
        self.root.mkdir()
        self.captures = self.root / "captures"

    def record(self, session: str, extra_args=(), duration="60", device_kwargs=None, swap=False) -> float:
        clock = tc.FakeTime()
        start = clock.t
        args = rc.build_parser().parse_args(
            [*tc.SYS_DIA_ARGS, "--session-id", session, "--duration", duration, "--no-archive", *extra_args]
        )
        device = SteppedDevice(clock, **(device_kwargs or {}))
        device.swap = swap
        # started_at normally comes from the wall clock; tie it to the fake clock.
        with mock.patch.object(rc, "time", clock), \
                mock.patch.object(rc, "iso_now", lambda: rc.iso_from_epoch_ns(clock.time_ns())):
            rc.run_logger(self.root, args, device)
        return start

    def build(self, session: str, *extra: str, out_name: str = "cal.json") -> tuple[int, str]:
        out = io.StringIO()
        args = ch.build_parser().parse_args(
            ["--captures-root", str(self.captures), "build", "--session", session,
             "--out", str(self.base / out_name), *extra]
        )
        with mock.patch("sys.stderr", out):
            code = ch.run_build(args, out=out)
        return code, out.getvalue()

    def verify(self, session: str, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        args = ch.build_parser().parse_args(
            ["--captures-root", str(self.captures), "verify", "--session", session, *extra])
        with mock.patch("sys.stderr", out):
            code = ch.run_verify(args, out=out)
        return code, out.getvalue()


class MarkTests(HelperTestCase):
    def test_mark_records_time_at_enter_and_validates_values(self):
        inputs = iter(["", "120 75 安静", "abc", "", "75 120", "118 72", "", "x", "q"])
        times = iter([1_700_000_010_000_000_000, 1_700_000_020_000_000_000, 1_700_000_030_000_000_000])
        path = ch.marks_path(self.captures, "s")
        out = io.StringIO()
        code = ch.run_mark(path, read_line=lambda _prompt: next(inputs), now_ns=lambda: next(times), out=out)
        self.assertEqual(code, 0)
        self.assertIn("Enter だけを押してください", out.getvalue())
        marks = ch.read_marks(path)
        self.assertEqual([(m["mark"], m["screen_sys"], m["screen_dia"], m["note"]) for m in marks],
                         [(1, 120.0, 75.0, "安静"), (2, 118.0, 72.0, "")])
        self.assertEqual(marks[1]["epoch_ns"], 1_700_000_020_000_000_000)
        inputs = iter(["", "130 80", "q"])
        ch.run_mark(path, read_line=lambda _p: next(inputs), now_ns=lambda: 1_700_000_040_000_000_000,
                    out=io.StringIO())
        self.assertEqual([m["mark"] for m in ch.read_marks(path)], [1, 2, 3])

    def test_torn_last_row_is_rejected_then_repaired(self):
        path = ch.marks_path(self.captures, "s")
        path.parent.mkdir(parents=True)
        path.write_text("mark,epoch_ns,time,screen_sys,screen_dia,note\n"
                        "1,1700000010000000000,t,120,75,安静\n"
                        "2,1700000020000000000,t,118,7", encoding="utf-8")
        with self.assertRaisesRegex(ch.HelperError, "途中で切れています"):
            ch.read_marks(path)
        inputs = iter(["", "130 80", "q"])
        ch.run_mark(path, read_line=lambda _p: next(inputs), now_ns=lambda: 1_700_000_040_000_000_000,
                    out=io.StringIO())
        marks = ch.read_marks(path)
        self.assertEqual([(m["mark"], m["screen_sys"]) for m in marks], [(1, 120.0), (2, 130.0)])
        self.assertTrue(list(path.parent.glob("*.torn-*")))

    def test_torn_header_and_unicode_line_separator(self):
        path = ch.marks_path(self.captures, "s")
        path.parent.mkdir(parents=True)
        path.write_text("mark,epoch_ns,ti", encoding="utf-8")  # header torn by a crash
        inputs = iter(["", "120 75 メモ\u2028続き", "q"])
        code = ch.run_mark(path, read_line=lambda _p: next(inputs), now_ns=lambda: 1_700_000_010_000_000_000,
                           out=io.StringIO())
        self.assertEqual(code, 0)
        marks = ch.read_marks(path)
        self.assertEqual(len(marks), 1)
        self.assertEqual(marks[0]["note"], "メモ\u2028続き")
        # Repairs never overwrite an earlier backup.
        with path.open("ab") as handle:
            handle.write(b"2,17")
        ch.repair_torn_tail(path, io.StringIO())
        with path.open("ab") as handle:
            handle.write(b"3,18")
        ch.repair_torn_tail(path, io.StringIO())
        self.assertEqual(len(list(path.parent.glob("*.torn-*"))), 3)

    def test_duplicate_marks_are_rejected(self):
        path = ch.marks_path(self.captures, "s")
        path.parent.mkdir(parents=True)
        path.write_text("mark,epoch_ns,time,screen_sys,screen_dia,note\n"
                        "1,1700000010000000000,t,120,75,\n"
                        "2,1700000010000000000,t,120,75,\n", encoding="utf-8")
        with self.assertRaisesRegex(ch.HelperError, "同じ時刻"):
            ch.read_marks(path)


class BuildTests(HelperTestCase):
    def test_build_fits_truth_skips_unstable_mark_and_checks_holdout(self):
        start = self.record("calib")
        write_marks(ch.marks_path(self.captures, "calib"), start, standard_marks())
        code, log = self.build("calib", "--check", "5")
        self.assertEqual(code, 0, log)
        self.assertIn("値が動いている", log)
        payload = json.loads((self.base / "cal.json").read_text())
        self.assertEqual(payload["channels"]["sys"]["channel_index"], 1)
        self.assertEqual(payload["channels"]["dia"]["channel_index"], 0)
        self.assertEqual(len(payload["channels"]["sys"]["points"]), 3)
        cal = ch.load_calibration(self.base / "cal.json")
        self.assertAlmostEqual(cal.get("sys").scale_mmhg_per_raw, SYS_SCALE, places=2)
        self.assertAlmostEqual(cal.get("dia").offset_mmhg, DIA_OFFSET, delta=0.5)
        self.assertIn("確認 #5", log)
        self.assertNotIn("差が大きい", log)

    def test_shared_line_needs_only_one_mark_and_a_real_pulse_pressure(self):
        start = self.record("calib")
        write_marks(ch.marks_path(self.captures, "calib"), start, [(8, *screen_for(8), "安静")])
        code, log = self.build("calib")
        self.assertEqual(code, 1)  # one mark is not enough for separate lines
        code, log = self.build("calib", "--shared", "--min-points", "1", "--force", "--overwrite")
        self.assertEqual(code, 0, log)
        self.assertIn("共通の直線", log)
        payload = json.loads((self.base / "cal.json").read_text())
        self.assertEqual(payload["channels"]["sys"]["points"], payload["channels"]["dia"]["points"])
        self.assertEqual(len(payload["channels"]["sys"]["points"]), 2)
        cal = ch.load_calibration(self.base / "cal.json")
        self.assertEqual(cal.get("sys").scale_mmhg_per_raw, cal.get("dia").scale_mmhg_per_raw)
        write_marks(ch.marks_path(self.captures, "calib"), start, [(8, 89, 86, "読み違い")])
        code, log = self.build("calib", "--shared", "--min-points", "1", "--overwrite")
        self.assertEqual(code, 1)
        self.assertIn("差が 3 mmHg", log)
        code, log = self.build("calib", "--min-points", "1")
        self.assertEqual(code, 1)
        self.assertIn("--shared", log)

    def test_build_refuses_too_few_points_large_residual_and_bad_holdout(self):
        start = self.record("calib")
        marks = ch.marks_path(self.captures, "calib")
        write_marks(marks, start, standard_marks()[:2])
        code, log = self.build("calib")
        self.assertEqual(code, 1)
        self.assertIn("2 個しかありません", log)
        write_marks(marks, start, standard_marks(sys_error_on_first=10.0))
        code, log = self.build("calib", "--check", "5")
        self.assertEqual(code, 1)
        self.assertIn("ファイルは書きません", log)
        self.assertFalse((self.base / "cal.json").exists())
        self.assertFalse(list(self.base.glob(".*.partial")))
        self.assertEqual(self.build("calib", "--check", "5", "--force")[0], 0)
        # A holdout that fails the stability test blocks the build.
        write_marks(marks, start, standard_marks())
        code, log = self.build("calib", "--check", "4", out_name="cal2.json")
        self.assertEqual(code, 1)
        self.assertIn("確認用の印 [4]", log)
        self.assertFalse((self.base / "cal2.json").exists())

    def test_build_refuses_unknown_options_channel_conflict_and_existing_output(self):
        start = self.record("calib")
        write_marks(ch.marks_path(self.captures, "calib"), start, standard_marks())
        self.assertEqual(self.build("calib", "--check", "9")[0], 1)
        code, log = self.build("calib", "--sys-index", "0")
        self.assertEqual(code, 1)
        self.assertIn("一致しません", log)
        self.assertEqual(self.build("calib", "--check", "5")[0], 0)
        code, log = self.build("calib", "--check", "5")
        self.assertEqual(code, 1)
        self.assertIn("すでにあります", log)
        self.assertEqual(self.build("calib", "--check", "5", "--overwrite")[0], 0)
        code, log = self.build("calib", out_name="CNAP/captures/calib/calib_raw.csv")
        self.assertEqual(code, 1)
        self.assertIn("入力のファイルと同じ", log)
        for bad in (["--window-s", "0"], ["--window-s", "nan"], ["--tolerance-mmhg", "inf"], ["--min-points", "0"]):
            with self.subTest(bad=bad), mock.patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    ch.build_parser().parse_args(["build", "--session", "s", "--out", "x", *bad])

    def test_marks_from_another_recording_or_stale_json_are_refused(self):
        start = self.record("calib")
        marks = ch.marks_path(self.captures, "calib")
        write_marks(marks, start, [*standard_marks(), (500, 150, 85, "記録の後")])
        code, log = self.build("calib")
        self.assertEqual(code, 1)
        self.assertIn("記録の時間の外", log)
        write_marks(marks, start, standard_marks())
        meta_path = self.captures / "calib" / "calib_beats.json"
        meta = json.loads(meta_path.read_text())
        meta["started_at"] = "2023-11-15T05:00:00.000+09:00"  # an earlier run's JSON
        meta_path.write_text(json.dumps(meta))
        code, log = self.build("calib")
        self.assertEqual(code, 1)
        self.assertIn("ずれています", log)
        meta["status"] = "running"
        meta_path.write_text(json.dumps(meta))
        self.assertIn("正常に終わっていません", self.build("calib")[1])

    def test_errored_capture_and_nan_raw_values_are_refused(self):
        start = self.record("calib")
        write_marks(ch.marks_path(self.captures, "calib"), start, standard_marks())
        raw_path = self.captures / "calib" / "calib_raw.csv"
        text = raw_path.read_text(encoding="utf-8").splitlines(keepends=True)
        header = text[0].rstrip("\n").split(",")
        dia_col = header.index("dia_raw")
        center = epoch_ns_at(start, 53)
        patched = [text[0]]
        for line in text[1:]:
            cells = line.rstrip("\n").split(",")
            if abs(int(cells[1]) - center) < 1e9 and cells[dia_col]:
                cells[dia_col] = "nan"
            patched.append(",".join(cells) + "\n")
        raw_path.write_text("".join(patched), encoding="utf-8")
        code, log = self.build("calib", "--check", "5")
        self.assertEqual(code, 1)
        self.assertIn("確認用の印 [5]", log)
        meta_path = self.captures / "calib" / "calib_beats.json"
        meta = json.loads(meta_path.read_text())
        meta["status"] = "error"
        meta_path.write_text(json.dumps(meta))
        self.assertIn("status が error", self.build("calib")[1])

    def test_close_marks_need_exclude(self):
        start = self.record("calib")
        write_marks(ch.marks_path(self.captures, "calib"), start,
                    [*standard_marks(), (9, *screen_for(9), "同じ場面をもう一度")])
        code, log = self.build("calib", "--check", "5")
        self.assertEqual(code, 1)
        self.assertIn("--exclude", log)
        self.assertEqual(self.build("calib", "--check", "5", "--exclude", "6")[0], 0)

    def test_mark_inside_a_waveform_gap_is_rejected(self):
        # The waveform is flat from 14 s to 34 s. The logger needs a whole
        # activity window (8 s) plus the 1.5 s hold to notice, so recording
        # pauses from about 23.5 s until the pulse returns.
        start = self.record("calib", device_kwargs={"flat_window": (14.0, 34.0)})
        rows = list(csv.DictReader((self.captures / "calib" / "calib_raw.csv").open(encoding="utf-8")))
        gap_ns = epoch_ns_at(start, 28)
        nearest = min(rows, key=lambda r: abs(int(r["epoch_ns"]) - gap_ns))
        self.assertEqual(nearest["recording"], "0")  # the scenario really has a gap at 28 s
        write_marks(ch.marks_path(self.captures, "calib"), start,
                    [(8, *screen_for(8), ""), (28, *screen_for(28), "波形が止まっている間")])
        code, log = self.build("calib")
        self.assertEqual(code, 1)
        self.assertIn("止まっていた", log)

    def test_swapped_cables_are_rejected(self):
        start = self.record("calib", swap=True)
        write_marks(ch.marks_path(self.captures, "calib"), start, standard_marks())
        code, log = self.build("calib")
        self.assertEqual(code, 1)
        self.assertIn("入れ違い", log)


class VerifyTests(HelperTestCase):
    def make_calibration(self) -> Path:
        start = self.record("calib")
        write_marks(ch.marks_path(self.captures, "calib"), start, standard_marks())
        self.assertEqual(self.build("calib", "--check", "5")[0], 0)
        path = self.base / "cal.json"
        payload = json.loads(path.read_text())
        payload["valid_from"] = "2020-01-01"  # FakeTime dates are in 2023
        path.write_text(json.dumps(payload))
        return path

    def test_verify_compares_calibrated_recording_with_screen(self):
        cal = self.make_calibration()
        start = self.record("check", ["--calibration", str(cal)])
        marks = ch.marks_path(self.captures, "check")
        write_marks(marks, start, [(12, *screen_for(12), ""), (50, *screen_for(50), "")])
        code, log = self.verify("check", "--calibration", str(cal))
        self.assertEqual(code, 0, log)
        self.assertIn("外れた点: 0/2", log)
        write_marks(marks, start, [(12, screen_for(12)[0] + 8, screen_for(12)[1], "")])
        code, log = self.verify("check")
        self.assertEqual(code, 1)
        self.assertIn("差が大きい", log)

    def test_verify_refuses_other_calibration_and_uncalibrated_recording(self):
        cal = self.make_calibration()
        start = self.record("check", ["--calibration", str(cal)], duration="20")
        write_marks(ch.marks_path(self.captures, "check"), start, [(12, *screen_for(12), "")])
        other = self.base / "other.json"
        payload = json.loads(cal.read_text())
        payload["description"] = "別の日の校正"
        other.write_text(json.dumps(payload))
        code, log = self.verify("check", "--calibration", str(other))
        self.assertEqual(code, 1)
        self.assertIn("と違います", log)
        start = self.record("plain", duration="20")
        write_marks(ch.marks_path(self.captures, "plain"), start, [(10, *screen_for(10), "")])
        code, log = self.verify("plain")
        self.assertEqual(code, 1)
        self.assertIn("校正ファイルなし", log)

    def test_verify_rejects_edited_csv_and_marks_in_a_pause(self):
        cal = self.make_calibration()
        start = self.record("check", ["--calibration", str(cal)], device_kwargs={"flat_window": (14.0, 34.0)})
        marks = ch.marks_path(self.captures, "check")
        write_marks(marks, start, [(28, *screen_for(28), "波形が止まっている間")])
        code, log = self.verify("check")
        self.assertEqual(code, 1)
        self.assertIn("止まっていた", log)
        write_marks(marks, start, [(8, *screen_for(8), "")])
        self.assertEqual(self.verify("check")[0], 0)
        beats = self.captures / "check" / "check_beats.csv"
        beats.write_text(beats.read_text(encoding="utf-8") + "", encoding="utf-8")
        with beats.open("a", encoding="utf-8") as handle:
            handle.write("\n")
        code, log = self.verify("check")
        self.assertEqual(code, 1)
        self.assertIn("ハッシュが記録の JSON と一致しません", log)
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            ch.build_parser().parse_args(["verify", "--session", "s", "--min-beats", "0"])

    def test_verify_needs_enough_valid_beats(self):
        cal = self.make_calibration()
        start = self.record("check", ["--calibration", str(cal)], duration="30")
        write_marks(ch.marks_path(self.captures, "check"), start, [(12, *screen_for(12), "")])
        code, log = self.verify("check", "--min-beats", "20")
        self.assertEqual(code, 1)
        self.assertIn("有効な拍が", log)


if __name__ == "__main__":
    unittest.main()
