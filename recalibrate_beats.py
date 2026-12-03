#!/usr/bin/env python3
"""Re-convert existing CNAP beats CSVs with a per-channel calibration.

Only rows recorded with ``Beat Mean Source = sys-dia`` are re-converted, because
their Beat Sys/Dia come from the SYS/DIA channel raw means that the CSV keeps
(``SYS Raw`` / ``DIA Raw``, rounded to whole counts, so up to 0.5 count of
rounding error). The conversion always starts from raw counts, so re-running
with a newer calibration is safe. Rows from other sources get empty Beat values
and the source label ``<source>-not-recalibrated``.

Safety checks per file:
- The capture's SYS/DIA channel indices (from ``<stem>.json``) must match the
  calibration's ``channel_index``. Captures whose JSON lost the channel fields
  (finalized by the pre-2026-11 logger) need ``--assume-sys-index`` and
  ``--assume-dia-index`` explicitly.
- The capture date must fall inside the calibration's valid_from/valid_until.
  A calibration without a date range needs ``--allow-undated-calibration``.

Pressure columns whose channel has no calibration, or whose channel index the
capture metadata does not confirm (``BP waveform [mmHg]``, ``MAP [mmHg]``), are
blanked in the output so calibrated and legacy values never share a file. Rows
that are not recalibrated carry no pressure values at all. A recalibrated pair
must satisfy 0 < DIA < SYS < 400 mmHg; otherwise it is blanked as
``sys-dia-invalid``. The input file is never modified. Output: ``<stem>_calibrated.csv``
plus a JSON sidecar recording the calibration and row counts.

    python recalibrate_beats.py --calibration cal.json captures/<session>/<session>_beats.csv
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import os
import uuid
from datetime import date, datetime
import json
import math
from pathlib import Path
import sys
from typing import Any

from cnap_calibration import ADC_MAX_RAW, CalibrationError, CalibrationSet, load_calibration

BEAT_VALUE_COLUMNS = ("Beat Sys [mmHg]", "Beat Mean [mmHg]", "Beat Dia [mmHg]", "Beat PP [mmHg]")
ALL_PRESSURE_COLUMNS = (*BEAT_VALUE_COLUMNS, "SYS [mmHg]", "DIA [mmHg]", "BP waveform [mmHg]", "MAP [mmHg]")
PRESSURE_MIN_MMHG = 0.0
PRESSURE_MAX_MMHG = 400.0
MARKER_COLUMN = "Beat Pressure Conversion"


def parse_raw(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or not 0.0 <= number <= ADC_MAX_RAW:
        return None
    return number


def fmt(value: float | None) -> str:
    return "" if value is None else f"{value:.9f}"


def convert_optional_channel(
    out: dict[str, str],
    calibration: CalibrationSet,
    key: str,
    raw_column: str,
    value_column: str,
    verified_keys: set[str],
) -> None:
    if value_column not in out:
        return
    channel = calibration.get(key) if key in verified_keys else None
    raw = parse_raw(out.get(raw_column))
    out[value_column] = fmt(channel.convert(raw)) if channel is not None and raw is not None else ""


def blank_pressures(out: dict[str, str]) -> None:
    for column in ALL_PRESSURE_COLUMNS:
        if column in out:
            out[column] = ""


def recalibrate_row(
    row: dict[str, str],
    calibration: CalibrationSet,
    verified_keys: set[str] = frozenset({"sys", "dia"}),
) -> tuple[dict[str, str], str]:
    """Return the converted row and its status.

    ``verified_keys`` lists the optional channels (bp_wave, map) whose wiring the
    capture metadata confirmed; others are blanked rather than converted.
    """
    out = dict(row)
    source = (row.get("Beat Mean Source") or "").strip().lower() or "legacy_unknown"

    if source != "sys-dia":
        blank_pressures(out)
        out["Beat Mean Source"] = f"{source}-not-recalibrated"
        return out, "skipped_source"

    sys_raw = parse_raw(row.get("SYS Raw"))
    dia_raw = parse_raw(row.get("DIA Raw"))
    if sys_raw is None or dia_raw is None:
        blank_pressures(out)
        out["Beat Mean Source"] = "sys-dia-invalid-raw"
        return out, "invalid_raw"

    sys_value = calibration.get("sys").convert(sys_raw)
    dia_value = calibration.get("dia").convert(dia_raw)
    if not (
        math.isfinite(sys_value)
        and math.isfinite(dia_value)
        and PRESSURE_MIN_MMHG < dia_value < sys_value < PRESSURE_MAX_MMHG
    ):
        blank_pressures(out)
        out["Beat Mean Source"] = "sys-dia-invalid"
        return out, "invalid_pressure"

    convert_optional_channel(out, calibration, "bp_wave", "BP waveform Raw", "BP waveform [mmHg]", verified_keys)
    convert_optional_channel(out, calibration, "map", "MAP Raw", "MAP [mmHg]", verified_keys)
    out["SYS [mmHg]"] = fmt(sys_value)
    out["DIA [mmHg]"] = fmt(dia_value)
    out["Beat Sys [mmHg]"] = fmt(sys_value)
    out["Beat Dia [mmHg]"] = fmt(dia_value)
    out["Beat Mean [mmHg]"] = fmt((sys_value + 2.0 * dia_value) / 3.0)
    out["Beat PP [mmHg]"] = fmt(sys_value - dia_value)
    return out, "recalibrated"


def output_path_for(input_path: Path, out_dir: Path | None) -> Path:
    directory = out_dir if out_dir is not None else input_path.parent
    return directory / f"{input_path.stem}_calibrated.csv"


def capture_channel_index(metadata: dict[str, Any], key: str, assumed: int | None) -> int:
    channel = metadata.get(f"{key}_channel")
    if isinstance(channel, dict) and isinstance(channel.get("index"), int):
        index = channel["index"]
        if assumed is not None and assumed != index:
            raise ValueError(f"--assume-{key}-index {assumed} contradicts capture metadata ch{index}")
        return index
    if assumed is None:
        raise ValueError(
            f"capture metadata has no {key}_channel; pass --assume-{key}-index after checking the wiring notes"
        )
    return assumed


def capture_date(metadata: dict[str, Any], rows: list[dict[str, str]]) -> date:
    for text in (metadata.get("started_at"), rows[0].get("開始時刻") if rows else None):
        if text:
            try:
                return datetime.fromisoformat(str(text)).date()
            except ValueError:
                continue
    raise ValueError("cannot determine the capture date (no started_at / 開始時刻)")


def recalibrate_file(
    input_path: Path,
    calibration: CalibrationSet,
    *,
    out_dir: Path | None,
    overwrite: bool,
    assume_sys_index: int | None = None,
    assume_dia_index: int | None = None,
) -> dict[str, Any]:
    output_path = output_path_for(input_path, out_dir)
    if output_path.resolve() == input_path.resolve():
        raise ValueError(f"refusing to overwrite the input file: {input_path}")
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"{output_path} exists; pass --overwrite to replace it")

    metadata_path = input_path.with_suffix(".json")
    metadata: dict[str, Any] = {}
    if metadata_path.exists():
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)
    missing_columns = [c for c in ("Beat Mean Source", "SYS Raw", "DIA Raw") if c not in fieldnames]
    if missing_columns:
        raise ValueError(f"missing columns {missing_columns}")

    sys_index = capture_channel_index(metadata, "sys", assume_sys_index)
    dia_index = capture_channel_index(metadata, "dia", assume_dia_index)
    calibration.check_channel("sys", sys_index)
    calibration.check_channel("dia", dia_index)
    recorded_on = capture_date(metadata, rows)
    calibration.check_date(recorded_on)
    # Optional channels are converted only when the capture metadata confirms
    # their wiring; otherwise their mmHg columns are blanked.
    # A mismatch on an optional channel only blanks that column; SYS/DIA
    # mismatches (checked above) still reject the file.
    verified_keys: set[str] = set()
    optional_channel_notes: dict[str, str] = {}
    for key, meta_key in (("bp_wave", "bp_wave_channel"), ("map", "map_channel")):
        channel_meta = metadata.get(meta_key)
        if calibration.get(key) is None:
            continue
        if not (isinstance(channel_meta, dict) and isinstance(channel_meta.get("index"), int)):
            optional_channel_notes[key] = "capture metadata has no channel index; column blanked"
            continue
        try:
            calibration.check_channel(key, channel_meta["index"])
        except CalibrationError as exc:
            optional_channel_notes[key] = f"{exc}; column blanked"
            print(f"[warn] {input_path.name}: {exc}; {key} column blanked", file=sys.stderr)
            continue
        verified_keys.add(key)

    if MARKER_COLUMN not in fieldnames:
        fieldnames.append(MARKER_COLUMN)

    counts = {"recalibrated": 0, "skipped_source": 0, "invalid_raw": 0, "invalid_pressure": 0}
    converted_rows = []
    for row in rows:
        converted, status = recalibrate_row(row, calibration, verified_keys)
        converted[MARKER_COLUMN] = "calibrated-offline" if status == "recalibrated" else ""
        counts[status] += 1
        converted_rows.append(converted)

    # Staged publication: write both files under temporary names, drop the old
    # sidecar, then rename CSV and finally JSON. An interruption therefore leaves
    # a CSV without a sidecar (treat as incomplete), never a CSV next to the
    # sidecar of a different calibration. The sidecar also records the CSV hash.
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sidecar_path = output_path.with_suffix(".json")
    # Unique staging names plus an exclusive lock on the output, so two runs
    # writing the same output cannot publish each other's files.
    unique = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"
    csv_tmp = output_path.with_name(f".{output_path.name}.{unique}.partial")
    json_tmp = sidecar_path.with_name(f".{sidecar_path.name}.{unique}.partial")
    lock_handle = output_path.with_name(f".{output_path.name}.lock").open("a+")
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_handle.close()
        raise FileExistsError(f"another recalibrate_beats.py is writing {output_path}") from None
    if output_path.exists() and not overwrite:
        lock_handle.close()
        raise FileExistsError(f"{output_path} exists; pass --overwrite to replace it")
    try:
        with csv_tmp.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(converted_rows)

        summary = {
            "input_csv": str(input_path.resolve()),
            "output_csv": str(output_path.resolve()),
            "capture_metadata": str(metadata_path.resolve()) if metadata_path.exists() else None,
            "capture_date": recorded_on.isoformat(),
            "sys_channel_index": sys_index,
            "dia_channel_index": dia_index,
            "channel_indices_assumed": {
                "sys": not isinstance(metadata.get("sys_channel"), dict),
                "dia": not isinstance(metadata.get("dia_channel"), dict),
            },
            "rows": len(rows),
            **counts,
            "raw_rounding_note": "SYS Raw / DIA Raw are beat means rounded to whole counts",
            "blanked_unverified_columns": [
                column
                for key, column in (("bp_wave", "BP waveform [mmHg]"), ("map", "MAP [mmHg]"))
                if key not in verified_keys and column in fieldnames
            ],
            "optional_channel_notes": optional_channel_notes,
            "output_csv_sha256": hashlib.sha256(csv_tmp.read_bytes()).hexdigest(),
            "calibration": calibration.to_dict(),
        }
        json_tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if sidecar_path.exists():
            sidecar_path.unlink()
        os.replace(csv_tmp, output_path)
        os.replace(json_tmp, sidecar_path)
    finally:
        for temporary in (csv_tmp, json_tmp):
            if temporary.exists():
                temporary.unlink()
        lock_handle.close()
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--calibration", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--overwrite", action="store_true", help="replace existing *_calibrated.csv outputs")
    parser.add_argument("--assume-sys-index", type=int, default=None,
                        help="SYS channel for captures whose JSON lacks sys_channel (check the wiring notes first)")
    parser.add_argument("--assume-dia-index", type=int, default=None,
                        help="DIA channel for captures whose JSON lacks dia_channel (check the wiring notes first)")
    parser.add_argument("--allow-undated-calibration", action="store_true",
                        help="accept a calibration file without valid_from/valid_until")
    parser.add_argument("beats_csv", type=Path, nargs="+")
    args = parser.parse_args(argv)

    try:
        calibration = load_calibration(args.calibration)
    except (CalibrationError, OSError) as exc:
        print(f"[calibration] {exc}", file=sys.stderr)
        return 1
    if calibration.get("sys") is None or calibration.get("dia") is None:
        print("[calibration] sys and dia calibrations are required for recalibration", file=sys.stderr)
        return 1
    if not calibration.has_date_range() and not args.allow_undated_calibration:
        print(
            "[calibration] the file has no valid_from/valid_until; add them, or pass "
            "--allow-undated-calibration if you have checked every input was recorded with the same setup",
            file=sys.stderr,
        )
        return 1

    failures = 0
    for input_path in args.beats_csv:
        if input_path.stem.endswith("_calibrated"):
            # Outputs are never used as inputs; rerun from the original CSV with --overwrite.
            print(f"[skip] {input_path}: already a *_calibrated output; pass the original *_beats.csv", file=sys.stderr)
            continue
        try:
            summary = recalibrate_file(
                input_path,
                calibration,
                out_dir=args.out_dir,
                overwrite=args.overwrite,
                assume_sys_index=args.assume_sys_index,
                assume_dia_index=args.assume_dia_index,
            )
        except (OSError, ValueError, csv.Error, json.JSONDecodeError) as exc:
            failures += 1
            print(f"[skip] {input_path}: {exc}", file=sys.stderr)
            continue
        print(
            f"[ok] {input_path.name}: {summary['recalibrated']}/{summary['rows']} rows recalibrated "
            f"-> {summary['output_csv']}"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
