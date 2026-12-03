#!/usr/bin/env python3
"""Helpers for measuring CNAP calibration points against the CNAP screen.

Run alongside realtime_capture.py (which keeps the AD converter to itself):

    # terminal 1: record without calibration (the raw stream is saved by default)
    python realtime_capture.py --session-id calib_20261201 ...

    # terminal 2: press Enter when the screen is stable, then type the values
    python calibration_helper.py mark --session calib_20261201

    # afterwards: build the calibration file from the marks and the raw stream
    python calibration_helper.py build --session calib_20261201 --check 5 \
        --out calibration_20261201.json

    # confirmation recording made with --calibration, with its own marks
    python calibration_helper.py verify --session calibcheck_20261201 \
        --calibration calibration_20261201.json

Marks are stored in captures/<session>/<session>_screen_marks.csv. The mark
time is taken when Enter is pressed (before typing). ``build`` uses the median
raw value over a window centred on each mark (default 5 s, i.e. +-2.5 s), and
``verify`` the median Beat Sys/Dia over the same window.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any, Callable, Iterable

from cnap_calibration import CalibrationError, load_calibration

ROOT = Path(__file__).resolve().parent
MARK_FIELDNAMES = ["mark", "epoch_ns", "time", "screen_sys", "screen_dia", "note"]
DEFAULT_WINDOW_S = 5.0
DEFAULT_MAX_SPREAD_RAW = 10.0
# Each half of the window (before / after the mark) must hold this fraction of
# its expected samples, all from one active recording segment.
MIN_HALF_COVERAGE = 0.8
DEFAULT_MIN_POINTS = 3
DEFAULT_MIN_BEATS = 3
DEFAULT_MAX_RESIDUAL_MMHG = 3.0
DEFAULT_TOLERANCE_MMHG = 5.0
SAMPLE_RATE_HZ = 100.0
RECOMMENDED_SPAN_MMHG = {"sys": 30.0, "dia": 15.0}
PRESSURE_MIN_MMHG = 0.0
PRESSURE_MAX_MMHG = 400.0
# The raw stream starts with the logger; its first sample must be this close to
# the capture JSON's started_at for the two files to count as one recording.
MAX_START_SKEW_S = 30.0


class HelperError(Exception):
    """A user-facing problem; the message is printed and the command fails."""


def session_dir(captures_root: Path, session: str) -> Path:
    return captures_root / session


def marks_path(captures_root: Path, session: str) -> Path:
    return session_dir(captures_root, session) / f"{session}_screen_marks.csv"


def iso_from_ns(epoch_ns: int) -> str:
    return datetime.fromtimestamp(epoch_ns / 1e9).astimezone().isoformat(timespec="milliseconds")


def ns_from_iso(text: str) -> int:
    return int(datetime.fromisoformat(text).astimezone().timestamp() * 1e9)


# --------------------------------------------------------------------------- marks


def parse_values(text: str) -> tuple[float, float, str]:
    parts = text.split(maxsplit=2)
    if len(parts) < 2:
        raise ValueError("SYS と DIA を空白で区切って入力してください（例: 118 72 安静）")
    try:
        sys_value = float(parts[0])
        dia_value = float(parts[1])
    except ValueError as exc:
        raise ValueError("SYS と DIA は数値で入力してください") from exc
    if not (
        math.isfinite(sys_value)
        and math.isfinite(dia_value)
        and PRESSURE_MIN_MMHG < dia_value < sys_value < PRESSURE_MAX_MMHG
    ):
        raise ValueError("0 < DIA < SYS < 400 を満たしません。SYS と DIA の順番を確かめてください")
    note = parts[2].strip() if len(parts) > 2 else ""
    return sys_value, dia_value, note


def _parse_mark_row(row: dict[str, Any], line_no: int) -> dict[str, Any]:
    if None in row or any(row.get(f) is None for f in MARK_FIELDNAMES):
        raise HelperError(f"印ファイルの {line_no} 行目の列の数が合いません")
    try:
        mark = {
            "mark": int(row["mark"]),
            "epoch_ns": int(row["epoch_ns"]),
            "time": row["time"],
            "screen_sys": float(row["screen_sys"]),
            "screen_dia": float(row["screen_dia"]),
            "note": row["note"],
        }
    except ValueError as exc:
        raise HelperError(f"印ファイルの {line_no} 行目が読めません: {exc}") from exc
    if not PRESSURE_MIN_MMHG < mark["screen_dia"] < mark["screen_sys"] < PRESSURE_MAX_MMHG:
        raise HelperError(f"印ファイルの {line_no} 行目の SYS/DIA がありえない値です")
    return mark


def read_marks(path: Path) -> list[dict[str, Any]]:
    """Read and validate marks. Duplicated numbers or times are rejected."""
    if not path.exists():
        return []
    data = path.read_bytes()
    if not data:
        return []
    if not data.endswith(b"\n"):
        raise HelperError(
            f"{path} の最後の行が途中で切れています。`calibration_helper.py mark` を一度起動すると修復します"
        )
    # newline="" semantics: only CR/LF end a record, so a note containing other
    # Unicode line separators stays inside its field.
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != MARK_FIELDNAMES:
            raise HelperError(f"{path} の見出し行が想定と違います")
        marks = [_parse_mark_row(row, line_no) for line_no, row in enumerate(reader, start=2)]
    numbers = [m["mark"] for m in marks]
    if len(set(numbers)) != len(numbers):
        raise HelperError(f"{path} に同じ番号の印があります")
    stamps = [m["epoch_ns"] for m in marks]
    if len(set(stamps)) != len(stamps):
        raise HelperError(f"{path} に同じ時刻の印があります")
    return marks


def repair_torn_tail(path: Path, out: Any) -> None:
    """Drop a last line left unterminated by a crash, keeping a backup of it."""
    if not path.exists():
        return
    data = path.read_bytes()
    if not data or data.endswith(b"\n"):
        return
    cut = data.rfind(b"\n") + 1
    torn = data[cut:]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    for attempt in range(1000):
        backup = path.with_name(f"{path.name}.torn-{stamp}-{attempt}")
        try:
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        break
    else:
        raise HelperError("途中で切れた行の退避先を作れません")
    with os.fdopen(fd, "wb") as handle:
        handle.write(torn)
        handle.flush()
        os.fsync(handle.fileno())
    # Truncate only after the backup is on disk.
    with path.open("r+b") as handle:
        handle.truncate(cut)
        handle.flush()
        os.fsync(handle.fileno())
    print(f"[mark] 途中で切れていた最後の行を外しました（内容は {backup.name} に保存）", file=out)


def run_mark(
    path: Path,
    *,
    read_line: Callable[[str], str] = input,
    now_ns: Callable[[], int] = time.time_ns,
    out: Any = sys.stdout,
) -> int:
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(f".{path.name}.lock").open("a+")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        print(f"[mark] 別の mark が {path.name} に書き込み中です", file=sys.stderr)
        return 1
    try:
        repair_torn_tail(path, out)
        existing = read_marks(path)
        next_mark = max((m["mark"] for m in existing), default=0) + 1
        new_file = not path.exists() or path.stat().st_size == 0
        print(f"[mark] 記録先: {path}", file=out)
        print("[mark] 画面の SYS/DIA が 5 秒以上安定したら Enter。続けて「SYS DIA メモ」を入力。", file=out)
        print("[mark] 値の入力で x を入れるとその印を取り消し、q で終了します。", file=out)
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=MARK_FIELDNAMES)
            if new_file:
                writer.writeheader()
                handle.flush()
                os.fsync(handle.fileno())
            while True:
                try:
                    command = read_line(f"[mark #{next_mark}] Enter で時刻を記録（q で終了）> ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    break
                if command == "q":
                    break
                if command:
                    print(f"[mark #{next_mark}] 時刻を記録するには Enter だけを押してください", file=out)
                    continue
                mark_ns = now_ns()
                print(f"[mark #{next_mark}] 時刻 {iso_from_ns(mark_ns)}", file=out)
                while True:
                    try:
                        text = read_line(f"[mark #{next_mark}] 画面の SYS DIA [メモ] > ").strip()
                    except (EOFError, KeyboardInterrupt):
                        text = "x"
                    if text.lower() == "x":
                        print(f"[mark #{next_mark}] 取り消しました", file=out)
                        break
                    try:
                        sys_value, dia_value, note = parse_values(text)
                    except ValueError as exc:
                        print(f"[mark #{next_mark}] {exc}", file=out)
                        continue
                    writer.writerow(
                        {
                            "mark": next_mark,
                            "epoch_ns": mark_ns,
                            "time": iso_from_ns(mark_ns),
                            "screen_sys": f"{sys_value:g}",
                            "screen_dia": f"{dia_value:g}",
                            "note": note,
                        }
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
                    print(f"[mark #{next_mark}] 保存: SYS {sys_value:g} / DIA {dia_value:g} {note}", file=out)
                    next_mark += 1
                    break
    except HelperError as exc:
        print(f"[mark] {exc}", file=sys.stderr)
        return 1
    finally:
        lock.close()
    print(f"[mark] 終了しました（{path}）", file=out)
    return 0


# ------------------------------------------------------------- recording identity


@dataclass
class Recording:
    metadata: dict[str, Any]
    raw_path: Path
    beats_path: Path
    started_ns: int
    samples: list[tuple[int, int, str, float, float]]  # epoch_ns, ad_timeout, segment, sys, dia


def load_recording(captures_root: Path, session: str, *, need_raw: bool = True) -> Recording:
    directory = session_dir(captures_root, session)
    meta_path = directory / f"{session}_beats.json"
    raw_path = directory / f"{session}_raw.csv"
    beats_path = directory / f"{session}_beats.csv"
    if not meta_path.exists():
        raise HelperError(f"記録の JSON がありません: {meta_path}")
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HelperError(f"記録の JSON が読めません: {exc}") from exc
    if metadata.get("session_id") != session:
        raise HelperError(f"記録の JSON の session_id が {metadata.get('session_id')!r} で、{session!r} と違います")
    status = str(metadata.get("status"))
    if not (status == "completed" or status.startswith("terminated:")):
        raise HelperError(
            f"記録が正常に終わっていません（JSON の status が {status}）。"
            "記録中なら Ctrl+C で止めてから、エラーで止まった記録なら取り直してから実行してください"
        )
    started_ns = ns_from_iso(metadata["started_at"])

    samples: list[tuple[int, int, str, float, float]] = []
    if need_raw:
        recorded_raw = metadata.get("raw_stream_csv")
        if not recorded_raw or Path(recorded_raw).resolve() != raw_path.resolve():
            raise HelperError("記録の JSON が、この生値ファイルを指していません（別の記録の JSON の可能性）")
        if not raw_path.exists():
            raise HelperError(f"生値ファイルがありません: {raw_path}")
        with raw_path.open(encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                try:
                    timeout = int(row["ad_timeout"])
                    stamp = int(row["epoch_ns"])
                except (KeyError, ValueError):
                    continue
                active = row.get("recording") == "1" and timeout == 0
                try:
                    sys_raw = float(row["sys_raw"]) if active else math.nan
                    dia_raw = float(row["dia_raw"]) if active else math.nan
                except ValueError:
                    sys_raw = dia_raw = math.nan
                    timeout = 1
                if active and not (math.isfinite(sys_raw) and math.isfinite(dia_raw)):
                    timeout = 1
                samples.append((stamp, timeout, row.get("segment", "") if active else "", sys_raw, dia_raw))
        samples.sort()
        if not samples:
            raise HelperError("生値ファイルが空です")
        skew_s = abs(samples[0][0] - started_ns) / 1e9
        if skew_s > MAX_START_SKEW_S:
            raise HelperError(
                f"生値ファイルの開始が記録の JSON の started_at と {skew_s:.0f} 秒ずれています（別の記録の可能性）"
            )
    return Recording(metadata, raw_path, beats_path, started_ns, samples)


def check_marks_belong(marks: list[dict[str, Any]], recording: Recording, end_ns: int) -> None:
    outside = [m["mark"] for m in marks if not recording.started_ns <= m["epoch_ns"] <= end_ns]
    if outside:
        raise HelperError(f"記録の時間の外にある印があります: {outside}（別の記録の印の可能性）")


def check_windows_independent(marks: list[dict[str, Any]], window_s: float) -> None:
    ordered = sorted(marks, key=lambda m: m["epoch_ns"])
    for a, b in zip(ordered, ordered[1:]):
        if b["epoch_ns"] - a["epoch_ns"] < window_s * 1e9:
            raise HelperError(
                f"印 #{a['mark']} と #{b['mark']} の間が {window_s:g} 秒未満で、同じ区間の値を二度数えます。"
                "どちらかを --exclude で外してください"
            )


# -------------------------------------------------------------------------- build


@dataclass
class MarkRaw:
    mark: dict[str, Any]
    n: int
    sys_median: float | None
    dia_median: float | None
    sys_spread: float | None
    dia_spread: float | None
    problem: str | None


def summarize_mark(
    mark: dict[str, Any],
    samples: list[tuple[int, int, str, float, float]],
    *,
    window_s: float,
    max_spread_raw: float,
) -> MarkRaw:
    center = mark["epoch_ns"]
    half_ns = int(window_s / 2 * 1e9)
    window = [s for s in samples if abs(s[0] - center) <= half_ns]

    def fail(reason: str, n: int = len(window)) -> MarkRaw:
        return MarkRaw(mark, n, None, None, None, None, reason)

    if not window:
        return fail("この時刻の前後に記録がない")
    if any(s[1] != 0 for s in window):
        return fail("区間に読み取りの欠落がある")
    segments = {s[2] for s in window}
    if "" in segments:
        return fail("区間に波形が止まっていた時間がある")
    if len(segments) != 1:
        return fail("区間が記録の区切りをまたいでいる")
    expected_half = window_s / 2 * SAMPLE_RATE_HZ
    before = sum(1 for s in window if s[0] < center)
    after = sum(1 for s in window if s[0] >= center)
    if before < MIN_HALF_COVERAGE * expected_half or after < MIN_HALF_COVERAGE * expected_half:
        return fail(f"記録が足りない（前 {before} / 後 {after} サンプル、各 {expected_half:.0f} が目安）")

    sys_values = [s[3] for s in window]
    dia_values = [s[4] for s in window]
    result = MarkRaw(
        mark,
        len(window),
        statistics.median(sys_values),
        statistics.median(dia_values),
        max(sys_values) - min(sys_values),
        max(dia_values) - min(dia_values),
        None,
    )
    if result.sys_spread > max_spread_raw or result.dia_spread > max_spread_raw:
        result.problem = f"値が動いている（幅 SYS {result.sys_spread:.0f} / DIA {result.dia_spread:.0f} count）"
    elif result.sys_median <= result.dia_median + 1.0:
        # With the CNAP outputs on the same scale, SYS must read above DIA. A
        # lower or equal SYS means the cables are swapped or an output is wrong;
        # a swap could otherwise still fit a straight line.
        result.problem = "SYS の raw が DIA の raw 以下（ケーブルの入れ違いか CNAP の出力設定を確認）"
    return result


def print_mark_table(rows: Iterable[MarkRaw], check: set[int], out: Any) -> None:
    print("  #  時刻                           画面SYS 画面DIA  n    sys_raw(幅)    dia_raw(幅)    用途/判定", file=out)
    for r in rows:
        role = "確認" if r.mark["mark"] in check else "校正"
        raw_sys = "-" if r.sys_median is None else f"{r.sys_median:7.1f}({r.sys_spread:3.0f})"
        raw_dia = "-" if r.dia_median is None else f"{r.dia_median:7.1f}({r.dia_spread:3.0f})"
        verdict = r.problem or "OK"
        print(
            f"{r.mark['mark']:3d}  {r.mark['time']:30s} {r.mark['screen_sys']:6.0f} {r.mark['screen_dia']:6.0f}"
            f"  {r.n:<4d} {raw_sys:>13}  {raw_dia:>13}  {role}/{verdict}  {r.mark['note']}",
            file=out,
        )


def within(difference: float, tolerance: float) -> bool:
    # Explicit per-channel test: max() with a NaN would silently drop it.
    return math.isfinite(difference) and abs(difference) <= tolerance


def channel_index_from(metadata: dict[str, Any], key: str, override: int | None) -> int:
    channel = metadata.get(f"{key}_channel")
    recorded = channel.get("index") if isinstance(channel, dict) else None
    if override is not None:
        if isinstance(recorded, int) and recorded != override:
            raise HelperError(f"--{key}-index {override} が記録の ch{recorded} と一致しません")
        return override
    if not isinstance(recorded, int):
        raise HelperError(f"記録の JSON に {key}_channel がありません。--{key}-index で指定してください")
    return recorded


def publish_no_clobber(temporary: Path, output: Path, overwrite: bool) -> None:
    if overwrite:
        os.replace(temporary, output)
        return
    try:
        # link() fails if the destination exists, so two builds cannot both win.
        os.link(temporary, output)
    except FileExistsError:
        raise HelperError(f"{output} はすでにあります。上書きするなら --overwrite") from None
    temporary.unlink()


# Below this the SYS and DIA readings are almost certainly a misread (e.g. the same
# value twice). Narrow pulse pressures of 5-15 mmHg do occur, so they are used, with
# a note that the slope from such a mark is less certain.
MIN_SHARED_SCREEN_PP_MMHG = 5.0
NARROW_SCREEN_PP_MMHG = 15.0
MIN_SHARED_RAW_DIFF = 5.0


def shared_channels(fit_rows: list, sys_index: int, dia_index: int, out: Any) -> dict[str, Any]:
    """One line for both pressure channels, from the SYS and the DIA pair of every mark.

    The SYS and DIA analog outputs carry the same CNAP scaling through identical
    dividers into the same AD converter, so one mark already gives two points
    (raw SYS -> screen SYS, raw DIA -> screen DIA) on that common line. This is the
    "easy" calibration: it needs no blood-pressure change between marks, at the
    cost of assuming the two channels match.
    """
    points = []
    for r in fit_rows:
        screen_pp = r.mark["screen_sys"] - r.mark["screen_dia"]
        raw_diff = r.sys_median - r.dia_median
        if screen_pp < MIN_SHARED_SCREEN_PP_MMHG:
            raise HelperError(
                f"印 {r.mark['mark']}: 画面の SYS と DIA の差が {screen_pp:g} mmHg しかありません。"
                f"{MIN_SHARED_SCREEN_PP_MMHG:g} mmHg 以上の、画面の SYS と DIA を入れ直してください"
            )
        if raw_diff < MIN_SHARED_RAW_DIFF:
            raise HelperError(
                f"印 {r.mark['mark']}: SYS と DIA の raw の差が {raw_diff:.1f} しかなく、直線を決められません"
                "（CNAP の出力か配線を確かめてください）"
            )
        if screen_pp < NARROW_SCREEN_PP_MMHG:
            print(
                f"[build] 注意: 印 {r.mark['mark']} は SYS と DIA の差が {screen_pp:g} mmHg と小さく、"
                "この点から決まる傾きは誤差が大きくなります。差の大きい点も足すと安定します",
                file=out,
            )
        note = f"mark {r.mark['mark']} {r.mark['time']} {r.mark['note']}".strip()
        points.append({"raw": round(r.sys_median, 3), "mmhg": r.mark["screen_sys"], "note": f"SYS {note}"})
        points.append({"raw": round(r.dia_median, 3), "mmhg": r.mark["screen_dia"], "note": f"DIA {note}"})
    print(
        f"[build] SYS と DIA に共通の直線を当てます（{len(fit_rows)} 点から {len(points)} 組）。"
        "2つの出力の換算が同じだと仮定しています",
        file=out,
    )
    return {
        "sys": {"channel_index": sys_index, "points": points, "note": "shared SYS/DIA line (easy calibration)"},
        "dia": {"channel_index": dia_index, "points": points, "note": "shared SYS/DIA line (easy calibration)"},
    }


def run_build(args: argparse.Namespace, out: Any = sys.stdout) -> int:
    try:
        return _run_build(args, out)
    except HelperError as exc:
        print(f"[build] {exc}", file=sys.stderr)
        return 1


def _run_build(args: argparse.Namespace, out: Any) -> int:
    captures_root = Path(args.captures_root)
    path = marks_path(captures_root, args.session)
    marks = read_marks(path)
    if not marks:
        raise HelperError(f"印がありません: {path}")
    excluded = set(args.exclude or [])
    check = set(args.check or [])
    known = {m["mark"] for m in marks}
    for label, numbers in (("--check", check), ("--exclude", excluded)):
        if numbers - known:
            raise HelperError(f"{label} に存在しない印の番号があります: {sorted(numbers - known)}")
    if check & excluded:
        raise HelperError(f"--check と --exclude の両方に入っている印があります: {sorted(check & excluded)}")
    marks = [m for m in marks if m["mark"] not in excluded]

    recording = load_recording(captures_root, args.session)
    output = Path(args.out).resolve()
    protected = {path.resolve(), recording.raw_path.resolve(), recording.beats_path.resolve(),
                 (session_dir(captures_root, args.session) / f"{args.session}_beats.json").resolve()}
    if output in protected:
        raise HelperError("出力先が入力のファイルと同じです")
    check_marks_belong(marks, recording, recording.samples[-1][0])
    check_windows_independent(marks, args.window_s)
    if recording.metadata.get("beat_pressure_conversion") == "calibrated":
        print("[build] 注意: この記録は校正ファイル付きで取られています（raw 値はそのまま使えます）", file=out)
    sys_index = channel_index_from(recording.metadata, "sys", args.sys_index)
    dia_index = channel_index_from(recording.metadata, "dia", args.dia_index)

    summaries = [
        summarize_mark(mark, recording.samples, window_s=args.window_s, max_spread_raw=args.max_spread_raw)
        for mark in marks
    ]
    print_mark_table(summaries, check, out)

    bad_checks = [r.mark["mark"] for r in summaries if r.mark["mark"] in check and r.problem is not None]
    if bad_checks:
        raise HelperError(
            f"確認用の印 {bad_checks} が判定 OK になっていません。確認なしの校正は作らないので、取り直すか別の印を --check に指定してください"
        )
    fit_rows = [r for r in summaries if r.problem is None and r.mark["mark"] not in check]
    check_rows = [r for r in summaries if r.mark["mark"] in check]
    if not args.shared and args.min_points < 2:
        raise HelperError("SYS と DIA を別々に当てるときは --min-points を 2 以上にしてください（1点で作るなら --shared）")
    if len(fit_rows) < args.min_points:
        raise HelperError(
            f"校正に使える点が {len(fit_rows)} 個しかありません（{args.min_points} 個以上必要）。判定が OK でない点を取り直してください"
        )
    if len(fit_rows) == 2:
        print("[build] 注意: 点が2つなので直線は必ず通り、残差では誤差を確かめられません。確認点の差だけが手がかりです", file=out)

    channels: dict[str, Any] = {}
    if args.shared:
        channels = shared_channels(fit_rows, sys_index, dia_index, out)
    for key, index, raw_attr, screen_key in () if args.shared else (
        ("sys", sys_index, "sys_median", "screen_sys"),
        ("dia", dia_index, "dia_median", "screen_dia"),
    ):
        raws = [getattr(r, raw_attr) for r in fit_rows]
        screens = [r.mark[screen_key] for r in fit_rows]
        if len(set(raws)) < 2:
            raise HelperError(f"{key}: raw 値がすべて同じで直線を決められません")
        span = max(screens) - min(screens)
        if span < RECOMMENDED_SPAN_MMHG[key]:
            print(
                f"[build] 注意: {key} の画面値の幅が {span:.0f} mmHg です（{RECOMMENDED_SPAN_MMHG[key]:.0f} mmHg 以上を推奨）。"
                "範囲の外は直線の延長になります",
                file=out,
            )
        channels[key] = {
            "channel_index": index,
            "points": [
                {"raw": round(getattr(r, raw_attr), 3), "mmhg": r.mark[screen_key],
                 "note": f"mark {r.mark['mark']} {r.mark['time']} {r.mark['note']}".strip()}
                for r in fit_rows
            ],
        }

    used = fit_rows + check_rows
    first_date = datetime.fromtimestamp(min(r.mark["epoch_ns"] for r in used) / 1e9).astimezone().date()
    payload = {
        "description": args.description
        or f"{args.session} の CNAP 画面値との照合（calibration_helper.py build、marks sha256 "
        f"{hashlib.sha256(path.read_bytes()).hexdigest()[:12]}）",
        "valid_from": args.valid_from or first_date.isoformat(),
        "channels": channels,
    }
    if args.valid_until:
        payload["valid_until"] = args.valid_until

    temporary = output.with_name(f".{output.name}.{os.getpid()}.partial")
    try:
        temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            calibration = load_calibration(temporary)
        except CalibrationError as exc:
            raise HelperError(f"校正として成り立ちません: {exc}") from exc
        ok = True
        print("", file=out)
        for key, value in calibration.channels.items():
            residual = value.max_abs_residual_mmhg
            verdict = "OK" if residual is None or residual <= args.max_residual_mmhg else "大きい"
            ok = ok and verdict == "OK"
            print(
                f"[build] {key} (ch{value.channel_index}): mmHg = {value.scale_mmhg_per_raw:.4f} x raw "
                f"{value.offset_mmhg:+.2f}  点 {value.n_points}  最大残差 "
                f"{'-' if residual is None else f'{residual:.2f}'} mmHg ({verdict})",
                file=out,
            )
        for r in check_rows:
            sys_pred = calibration.get("sys").convert(r.sys_median)
            dia_pred = calibration.get("dia").convert(r.dia_median)
            d_sys = sys_pred - r.mark["screen_sys"]
            d_dia = dia_pred - r.mark["screen_dia"]
            verdict = "OK" if within(d_sys, args.tolerance_mmhg) and within(d_dia, args.tolerance_mmhg) else "差が大きい"
            ok = ok and verdict == "OK"
            print(
                f"[build] 確認 #{r.mark['mark']}: 推定 {sys_pred:.1f}/{dia_pred:.1f}  画面 "
                f"{r.mark['screen_sys']:g}/{r.mark['screen_dia']:g}  差 {d_sys:+.1f}/{d_dia:+.1f} mmHg ({verdict})",
                file=out,
            )
        if not check_rows:
            print("[build] 注意: 確認用の印（--check）がないので、校正に使っていない点での誤差は確かめていません", file=out)
        if not ok and not args.force:
            raise HelperError(
                f"目安（残差 {args.max_residual_mmhg:g} mmHg、確認点 ±{args.tolerance_mmhg:g} mmHg）を満たさないので、"
                "ファイルは書きません。点を見直すか、承知のうえで --force"
            )
        publish_no_clobber(temporary, output, args.overwrite)
    finally:
        if temporary.exists():
            temporary.unlink()
    print(f"[build] 書き出しました: {output}", file=out)
    return 0


# ------------------------------------------------------------------------- verify


def run_verify(args: argparse.Namespace, out: Any = sys.stdout) -> int:
    try:
        return _run_verify(args, out)
    except HelperError as exc:
        print(f"[verify] {exc}", file=sys.stderr)
        return 1


def _run_verify(args: argparse.Namespace, out: Any) -> int:
    captures_root = Path(args.captures_root)
    marks = read_marks(marks_path(captures_root, args.session))
    if not marks:
        raise HelperError(f"印がありません（{args.session}）")
    recording = load_recording(captures_root, args.session)
    used = recording.metadata.get("calibration")
    if recording.metadata.get("beat_pressure_conversion") != "calibrated" or not isinstance(used, dict):
        raise HelperError("この記録は校正ファイルなしで取られています。--calibration を付けて記録してください")
    if args.calibration is not None:
        expected = hashlib.sha256(Path(args.calibration).read_bytes()).hexdigest()
        if used.get("sha256") != expected:
            raise HelperError(
                f"記録に使われた校正ファイル（sha256 {str(used.get('sha256'))[:12]}）が、"
                f"{args.calibration}（{expected[:12]}）と違います"
            )
    else:
        print(f"[verify] 注意: 記録に使われた校正ファイルは {used.get('path')}（sha256 {str(used.get('sha256'))[:12]}）。"
              "--calibration を付けると一致を確かめます", file=out)
    if not recording.beats_path.exists():
        raise HelperError(f"beats CSV がありません: {recording.beats_path}")
    beats_bytes = recording.beats_path.read_bytes()
    digest = recording.metadata.get("beats_csv_sha256")
    if not digest:
        raise HelperError("記録の JSON に beats_csv_sha256 がありません（古いプログラムの記録か、正常に終わっていない記録）")
    if hashlib.sha256(beats_bytes).hexdigest() != digest:
        raise HelperError("beats CSV のハッシュが記録の JSON と一致しません（別の記録か、書き換えられたファイル）")
    rows = list(csv.DictReader(beats_bytes.decode("utf-8").splitlines()))
    end_ns = max((int(r["epoch_ns"]) for r in rows), default=recording.started_ns)
    check_marks_belong(marks, recording, end_ns)
    check_windows_independent(marks, args.window_s)

    half_ns = int(args.window_s / 2 * 1e9)
    failures = 0
    print("  #  時刻                           拍数  記録SYS 記録DIA  画面SYS 画面DIA   差SYS  差DIA  判定", file=out)
    for mark in marks:
        # The raw stream tells whether recording was continuous around the mark;
        # beat rows alone cannot show pauses or dropped intervals.
        coverage = summarize_mark(mark, recording.samples, window_s=args.window_s, max_spread_raw=math.inf)
        window = [r for r in rows if abs(int(r["epoch_ns"]) - mark["epoch_ns"]) <= half_ns]
        valid = [
            r for r in window
            if r.get("Beat Mean Source") == "sys-dia" and r.get("Beat Pressure Conversion") == "calibrated"
        ]
        segments = {r.get("記録区間") for r in window}
        problem = None
        before = sum(1 for r in valid if int(r["epoch_ns"]) < mark["epoch_ns"])
        if coverage.problem is not None and "SYS の raw" not in coverage.problem:
            problem = coverage.problem
        elif len(valid) < args.min_beats:
            problem = f"有効な拍が {len(valid)} 拍（{args.min_beats} 拍以上必要）"
        elif len(valid) != len(window):
            problem = f"区間に無効な拍が {len(window) - len(valid)} 拍ある"
        elif len(segments) != 1:
            problem = "区間が記録の区切りをまたいでいる"
        elif before == 0 or before == len(valid):
            problem = "印の前後の片側にしか拍がない"
        if problem is not None:
            failures += 1
            print(f"{mark['mark']:3d}  {mark['time']:30s} {len(window):<5d} {problem}", file=out)
            continue
        rec_sys = statistics.median(float(r["Beat Sys [mmHg]"]) for r in valid)
        rec_dia = statistics.median(float(r["Beat Dia [mmHg]"]) for r in valid)
        d_sys = rec_sys - mark["screen_sys"]
        d_dia = rec_dia - mark["screen_dia"]
        verdict = "OK" if within(d_sys, args.tolerance_mmhg) and within(d_dia, args.tolerance_mmhg) else "差が大きい"
        if verdict != "OK":
            failures += 1
        print(
            f"{mark['mark']:3d}  {mark['time']:30s} {len(valid):<5d} {rec_sys:7.1f} {rec_dia:7.1f}"
            f"  {mark['screen_sys']:7g} {mark['screen_dia']:7g}  {d_sys:+6.1f} {d_dia:+6.1f}  {verdict}",
            file=out,
        )
    print(f"[verify] 目安 ±{args.tolerance_mmhg:g} mmHg を外れた点: {failures}/{len(marks)}", file=out)
    return 1 if failures else 0


# --------------------------------------------------------------------------- main


def positive_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("正の有限な数を指定してください")
    return value


def nonnegative_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("0 以上の有限な数を指定してください")
    return value


def positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("1 以上を指定してください")
    return value


def min_points_type(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("1 以上を指定してください")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--captures-root", default=str(ROOT / "captures"))
    sub = parser.add_subparsers(dest="command", required=True)

    mark = sub.add_parser("mark", help="記録中に画面値と時刻を記録する")
    mark.add_argument("--session", required=True)

    build = sub.add_parser("build", help="印と生値から校正ファイルを作る")
    build.add_argument("--session", required=True)
    build.add_argument("--out", required=True)
    build.add_argument("--check", type=int, action="append", help="校正に使わず確認に回す印の番号（複数可）")
    build.add_argument("--exclude", type=int, action="append", help="使わない印の番号（複数可）")
    build.add_argument("--sys-index", type=int, default=None)
    build.add_argument("--dia-index", type=int, default=None)
    build.add_argument("--valid-from", default=None, help="既定は使った印のうち最初の日付")
    build.add_argument("--valid-until", default=None)
    build.add_argument("--description", default="")
    build.add_argument("--window-s", type=positive_float, default=DEFAULT_WINDOW_S)
    build.add_argument("--max-spread-raw", type=nonnegative_float, default=DEFAULT_MAX_SPREAD_RAW)
    build.add_argument("--min-points", type=min_points_type, default=DEFAULT_MIN_POINTS)
    build.add_argument("--max-residual-mmhg", type=nonnegative_float, default=DEFAULT_MAX_RESIDUAL_MMHG)
    build.add_argument("--tolerance-mmhg", type=nonnegative_float, default=DEFAULT_TOLERANCE_MMHG)
    build.add_argument("--overwrite", action="store_true")
    build.add_argument("--shared", action="store_true",
                       help="SYS と DIA に共通の直線を当てる（1点の SYS/DIA の2組から作れる。かんたん校正）")
    build.add_argument("--force", action="store_true",
                       help="残差と確認点の目安を満たさなくても書き出す（点の数の下限は外せない）")

    verify = sub.add_parser("verify", help="校正付きの記録を画面値と比べる")
    verify.add_argument("--session", required=True)
    verify.add_argument("--calibration", type=Path, default=None, help="記録に使われた校正ファイルと一致するかを確かめる")
    verify.add_argument("--window-s", type=positive_float, default=DEFAULT_WINDOW_S)
    verify.add_argument("--min-beats", type=positive_int, default=DEFAULT_MIN_BEATS)
    verify.add_argument("--tolerance-mmhg", type=nonnegative_float, default=DEFAULT_TOLERANCE_MMHG)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "mark":
        return run_mark(marks_path(Path(args.captures_root), args.session))
    if args.command == "build":
        return run_build(args)
    return run_verify(args)


if __name__ == "__main__":
    raise SystemExit(main())
