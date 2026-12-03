#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import deque
import csv
import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
import os
from pathlib import Path
import signal
import shutil
import statistics
import sys
import time
from typing import Any

from cnap_calibration import CalibrationError, CalibrationSet, load_calibration


DEFAULT_SAMPLE_RATE_HZ = 100.0
DEFAULT_ACTIVITY_WINDOW_S = 8.0
DEFAULT_ACTIVITY_MIN_STD_RAW = 3.0
DEFAULT_ACTIVITY_MIN_RANGE_RAW = 8.0
DEFAULT_INACTIVE_HOLD_S = 1.5
DEFAULT_MIN_BEAT_INTERVAL_S = 0.4
DEFAULT_MAX_BEAT_INTERVAL_S = 2.0
DEFAULT_AD_READ_RETRIES = 3
DEFAULT_AD_RETRY_SLEEP_S = 0.03
DEFAULT_RAW_FLUSH_EVERY = 100
# Live waveform lines for the console: every 0.5 s, every 2nd sample (50 Hz).
WAVE_PRINT_EVERY_SAMPLES = 50
WAVE_PRINT_DECIMATE = 2
DEFAULT_TAKEOVER_WAIT_S = 30.0
LOCK_FILENAME = ".realtime_capture.lock"

DEFAULT_BP_WAVE_INDEX = 2
DEFAULT_MAP_INDEX = 1
DEFAULT_CO_INDEX = 0

# Project rule (CLAUDE.md section 2): a MAP whose within-subject SD is below
# 0.5 mmHg cannot be treated as an independent reference.
DEFAULT_MAP_FLAT_WINDOW_BEATS = 30
DEFAULT_MAP_FLAT_MIN_BEATS = 10
DEFAULT_MAP_FLAT_MAX_SD_MMHG = 0.5

BP_SCALE_MMHG_PER_COUNT = 500.0 / 1023.0
CO_SCALE_LPM_PER_COUNT = 99.0 / 1023.0
CO_OFFSET_LPM = 1.0
DEFAULT_DIAG_DURATION_S = 10.0
DEFAULT_DIAG_CHANNELS = tuple(range(6))

# TUSB-ADAPIO manual p.6: input -2.5..+2.5 V, offset straight binary,
# 0x000 = -2.5 V, 0x200 = 0 V, 0x3FF = +2.5 V.
ADC_ZERO_VOLT_RAW = 512
ADC_MAX_RAW = 1023
# Plausibility bounds for a per-beat SYS/DIA pair after conversion.
PRESSURE_MIN_MMHG = 0.0
PRESSURE_MAX_MMHG = 400.0
ADC_VOLTS_PER_RAW = 5.0 / 1024.0
NOMINAL_DIVIDER_RATIO = 0.5

TUSBAdapio = None
TUSBAdapioError = RuntimeError


class InvalidScanError(RuntimeError):
    """An ADC scan returned a value outside 0..1023; treated like a missed scan."""


class DeviceBusyError(RuntimeError):
    """Raised when another realtime_capture.py process holds the capture lock."""


class StopRequest:
    """Cooperative stop flag set from signal handlers.

    Handlers never raise, so a CSV row and its counters are never left
    half-updated. Repeated signals are harmless: a terminal Ctrl+C reaches both
    the Analysis launcher and this process, and the launcher then sends its own
    SIGINT while stopping. A process that truly hangs needs SIGKILL.
    """

    def __init__(self) -> None:
        self.reason: str | None = None
        self.finalizing = False

    def handler(self, signum: int, _frame: Any) -> None:
        if self.reason is None:
            self.reason = (
                "interrupted" if signum == signal.SIGINT else f"terminated:{signal.Signals(signum).name}"
            )

    def requested(self) -> bool:
        return self.reason is not None


def _read_lock_holder(handle: Any) -> int | None:
    try:
        handle.seek(0)
        text = handle.read().strip()
        return int(text) if text else None
    except (OSError, ValueError):
        return None


def acquire_capture_lock(root: Path, *, take_over: bool) -> Any:
    """Hold an exclusive lock for the AD converter for the life of this process.

    Replaces the old behaviour of SIGTERM-ing every other realtime_capture.py
    found by `ps`, which could stop an active recording when `diagnose` was run
    or when the command line merely mentioned the script path. Taking over an
    active logger now requires --take-over, which sends SIGTERM only.
    """
    import fcntl

    lock_path = root / "captures" / LOCK_FILENAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")

    def try_lock() -> bool:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def wait_for_lock(timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if try_lock():
                return True
            time.sleep(0.2)
        return try_lock()

    if not try_lock():
        holder = _read_lock_holder(handle)
        if not take_over:
            handle.close()
            raise DeviceBusyError(
                f"another realtime_capture.py (pid {holder}) is using the AD converter. "
                "Stop it first, or pass --take-over to stop it and start this one."
            )
        if holder is None or holder == os.getpid():
            handle.close()
            raise DeviceBusyError("capture lock is held but its owner pid is unknown")
        print(f"[startup] --take-over: sending SIGTERM to pid {holder}", file=sys.stderr)

        def owner_unchanged() -> bool:
            # The pid is only trusted while the lock is still held and the file
            # still names it; otherwise it may belong to an unrelated process now.
            return _read_lock_holder(handle) == holder

        try:
            os.kill(holder, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            handle.close()
            raise DeviceBusyError(f"cannot signal pid {holder}: {exc}") from exc
        # The logger finalizes its CSV/JSON and archive copies before exiting,
        # so wait generously before escalating.
        if not wait_for_lock(DEFAULT_TAKEOVER_WAIT_S):
            # No SIGKILL: the pid cannot be bound to the lock holder reliably
            # (pids are reused), so escalation is left to the operator.
            changed = "" if owner_unchanged() else " (the lock changed owner meanwhile)"
            handle.close()
            raise DeviceBusyError(
                f"pid {holder} did not release the AD converter within {DEFAULT_TAKEOVER_WAIT_S:.0f}s "
                f"after SIGTERM{changed}. If it is hung, check it with `ps -p {holder}` and stop it with `kill -9`."
            )

    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


@dataclass(frozen=True)
class ChannelSpec:
    index: int
    label: str
    unit: str
    scale: float
    offset: float = 0.0
    conversion: str = "full_scale"

    def convert(self, raw_value: float) -> float:
        return raw_value * self.scale + self.offset


def maybe_reexec_into_venv() -> None:
    root = Path(__file__).resolve().parent
    venv_python = root / ".venv" / "bin" / "python"
    if os.environ.get("CNAP_REALTIME_BOOTSTRAPPED") == "1":
        return
    if not venv_python.exists():
        return
    if Path(sys.executable).resolve() == venv_python.resolve():
        return
    env = os.environ.copy()
    env["CNAP_REALTIME_BOOTSTRAPPED"] = "1"
    os.execve(
        str(venv_python),
        [str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]],
        env,
    )


def ensure_tusb_runtime() -> None:
    global TUSBAdapio, TUSBAdapioError
    if TUSBAdapio is not None:
        return
    try:
        from tusb_adapio import TUSBAdapio as _TUSBAdapio, TUSBAdapioError as _TUSBAdapioError
    except ModuleNotFoundError as exc:
        if exc.name == "usb":
            maybe_reexec_into_venv()
            raise RuntimeError(
                "pyusb is not installed for this Python. "
                "Run `python3 -m venv .venv && . .venv/bin/activate && python -m pip install -r requirements.txt`."
            ) from exc
        raise
    TUSBAdapio = _TUSBAdapio
    TUSBAdapioError = _TUSBAdapioError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "CNAP AUX realtime logger. "
            "Default wiring assumes BP waveform, MAP, CO are each divided by 1/2 "
            "before TUADAPIO input, with CNAP Analog Out Reference = -5V to 5V."
        ),
    )
    parser.add_argument("--session-id", default="")
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--status-interval", type=float, default=1.0)
    parser.add_argument("--notes", default="")
    parser.add_argument("--archive-root", type=Path, default=None)
    parser.add_argument("--no-archive", action="store_true")
    parser.add_argument(
        "--take-over",
        action="store_true",
        help="if another realtime_capture.py holds the AD converter, stop it (SIGTERM) and start this one",
    )
    parser.add_argument(
        "--no-raw-stream",
        action="store_true",
        help="do not save the per-sample raw ADC stream (<session>_raw.csv)",
    )
    parser.add_argument("--bp-wave-index", type=int, default=DEFAULT_BP_WAVE_INDEX)
    parser.add_argument("--map-index", type=int, default=DEFAULT_MAP_INDEX)
    parser.add_argument("--co-index", type=int, default=DEFAULT_CO_INDEX)
    parser.add_argument("--sys-index", type=int, default=None)
    parser.add_argument("--dia-index", type=int, default=None)
    parser.add_argument(
        "--pressure-full-scale-mmhg",
        type=float,
        default=500.0,
        help="legacy pressure conversion for channels without calibration; mmHg = full_scale * raw / 1023",
    )
    parser.add_argument(
        "--calibration",
        type=Path,
        default=None,
        help="per-channel linear calibration JSON (see cnap_calibration.py); overrides --pressure-full-scale-mmhg",
    )
    parser.add_argument("--activity-window-s", type=float, default=DEFAULT_ACTIVITY_WINDOW_S)
    parser.add_argument("--activity-min-std-raw", type=float, default=DEFAULT_ACTIVITY_MIN_STD_RAW)
    parser.add_argument("--activity-min-range-raw", type=float, default=DEFAULT_ACTIVITY_MIN_RANGE_RAW)
    parser.add_argument("--inactive-hold-s", type=float, default=DEFAULT_INACTIVE_HOLD_S)
    parser.add_argument("--min-beat-interval-s", type=float, default=DEFAULT_MIN_BEAT_INTERVAL_S)
    parser.add_argument("--max-beat-interval-s", type=float, default=DEFAULT_MAX_BEAT_INTERVAL_S)
    parser.add_argument("--ad-read-retries", type=int, default=DEFAULT_AD_READ_RETRIES)
    parser.add_argument("--ad-retry-sleep-s", type=float, default=DEFAULT_AD_RETRY_SLEEP_S)
    parser.add_argument(
        "--mean-source",
        choices=("map", "sys-dia", "waveform"),
        default="map",
        help="source for Beat Sys/Mean/Dia; default uses dedicated MAP channel plus waveform PP",
    )
    parser.add_argument(
        "--map-warning-window-s",
        type=float,
        default=60.0,
        help="rolling window used to report MAP raw range in status lines",
    )
    parser.add_argument(
        "--map-flat-warning-range-raw",
        type=float,
        default=3.0,
        help="warn when rolling MAP raw range is at or below this value",
    )
    parser.add_argument(
        "--map-flat-window-beats",
        type=int,
        default=DEFAULT_MAP_FLAT_WINDOW_BEATS,
        help="mean-source=map: number of recent beats used to judge whether MAP is flat",
    )
    parser.add_argument(
        "--map-flat-min-beats",
        type=int,
        default=DEFAULT_MAP_FLAT_MIN_BEATS,
        help="mean-source=map: beats needed before MAP-derived Sys/Dia are written",
    )
    parser.add_argument(
        "--map-flat-max-sd-mmhg",
        type=float,
        default=DEFAULT_MAP_FLAT_MAX_SD_MMHG,
        help="mean-source=map: beat MAP SD below this is treated as a frozen MAP output",
    )
    subparsers = parser.add_subparsers(dest="command")
    diag = subparsers.add_parser(
        "diagnose",
        help="sample all AD channels and print raw channel variation statistics",
    )
    diag.add_argument("--duration", type=float, default=DEFAULT_DIAG_DURATION_S)
    diag.add_argument("--sample-rate-hz", type=float, default=DEFAULT_SAMPLE_RATE_HZ)
    diag.add_argument("--channel", type=int, action="append", default=None)
    diag.add_argument("--csv", type=Path, default=None)
    return parser


def repo_root_from(root: Path) -> Path:
    return root.parent


def default_archive_root(root: Path) -> Path:
    return repo_root_from(root) / "Analysis" / "Data" / "pdp" / "realtime_aux"


def ensure_output_path(root: Path, session_id: str, suffix: str) -> Path:
    path = root / "captures" / session_id / f"{session_id}_{suffix}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def metadata_path_for(output_path: Path) -> Path:
    return output_path.with_suffix(".json")


def archive_output_path(
    root: Path,
    session_id: str,
    suffix: str,
    archive_root: Path | None,
    disabled: bool,
) -> Path | None:
    if disabled:
        return None
    base_root = archive_root.expanduser().resolve() if archive_root is not None else default_archive_root(root)
    path = base_root / session_id / f"{session_id}_{suffix}.csv"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # The archive is a mirror; an unavailable volume must not stop recording.
        # copy_if_present retries at the end and the failure lands in archive_error.
        print(f"[beat] WARNING: archive directory unavailable: {exc}", file=sys.stderr)
    return path


def copy_if_present(source: Path, destination: Path | None) -> None:
    # Copy to a temporary name and rename, so a full disk or an interruption
    # never leaves a truncated file under the final name for Analysis to pick up.
    if destination is None or not source.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.partial")
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def iso_from_epoch_ns(epoch_ns: int) -> str:
    return datetime.fromtimestamp(epoch_ns / 1_000_000_000.0).astimezone().isoformat(
        timespec="milliseconds"
    )


def active_elapsed_s(monotonic_ns: int, recording_start_mono_ns: int) -> float:
    return (monotonic_ns - recording_start_mono_ns) / 1_000_000_000.0


def activity_window_is_valid(
    raw_values: list[int],
    *,
    min_std_raw: float,
    min_range_raw: float,
) -> bool:
    if len(raw_values) < 8:
        return False
    std_value = statistics.pstdev(raw_values)
    range_value = max(raw_values) - min(raw_values)
    return std_value >= min_std_raw and range_value >= min_range_raw


def waiting_message(raw_history: deque[int]) -> str:
    if raw_history:
        std_value = statistics.pstdev(raw_history)
        range_value = max(raw_history) - min(raw_history)
        return f"waiting for active waveform (std={std_value:.2f}, range={range_value:.2f})"
    return "waiting for active waveform"


def detect_stream_peak(
    sample_history: deque[dict[str, Any]],
    raw_history: deque[int],
    *,
    last_peak_sample_index: int | None,
    min_interval_s: float,
    sample_rate_hz: float,
    min_std_raw: float,
    min_range_raw: float,
) -> dict[str, Any] | None:
    if len(sample_history) < 3 or len(raw_history) < 3:
        return None
    if not activity_window_is_valid(
        list(raw_history),
        min_std_raw=min_std_raw,
        min_range_raw=min_range_raw,
    ):
        return None

    # The three samples must be consecutive; across a missed scan the shape
    # test would compare non-neighbouring samples.
    if sample_history[-1]["sample_index"] - sample_history[-3]["sample_index"] != 2:
        return None
    prev_prev = sample_history[-3]["bp_raw"]
    prev = sample_history[-2]["bp_raw"]
    current = sample_history[-1]["bp_raw"]
    if not (prev >= prev_prev and prev > current):
        return None

    mean_value = statistics.fmean(raw_history)
    std_value = statistics.pstdev(raw_history)
    threshold = mean_value + 0.35 * std_value
    peak_sample = sample_history[-2]
    if prev < threshold:
        return None

    refractory_samples = max(1, int(sample_rate_hz * min_interval_s))
    if (
        last_peak_sample_index is not None
        and peak_sample["sample_index"] - last_peak_sample_index < refractory_samples
    ):
        return None
    return peak_sample


def samples_for_interval(
    sample_history: deque[dict[str, Any]],
    *,
    start_sample_index: int,
    end_sample_index: int,
) -> list[dict[str, Any]]:
    # Half-open (previous peak, current peak]: the previous peak belongs to the
    # previous beat, so including it would let Beat Sys pick the larger of two peaks.
    return [
        sample
        for sample in sample_history
        if start_sample_index < sample["sample_index"] <= end_sample_index
    ]


def format_optional_value(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.9f}"


def format_optional_int(value: float | None) -> str:
    # Integer on purpose: downstream readers parse these columns with int().
    # Sub-count precision is available from the <session>_raw.csv stream.
    if value is None:
        return ""
    return str(int(round(value)))


def pressure_scale_from(args: argparse.Namespace) -> float:
    return float(args.pressure_full_scale_mmhg) / 1023.0


def adc_volts_from_raw(raw_value: float) -> float:
    return (raw_value - ADC_ZERO_VOLT_RAW) * ADC_VOLTS_PER_RAW


def pressure_channel_spec(
    index: int,
    label: str,
    calibration_key: str,
    args: argparse.Namespace,
    calibration: CalibrationSet | None,
) -> ChannelSpec:
    channel_calibration = (
        calibration.check_channel(calibration_key, index) if calibration is not None else None
    )
    if channel_calibration is not None:
        return ChannelSpec(
            index=index,
            label=label,
            unit="mmHg",
            scale=channel_calibration.scale_mmhg_per_raw,
            offset=channel_calibration.offset_mmhg,
            conversion="calibrated",
        )
    return ChannelSpec(
        index=index,
        label=label,
        unit="mmHg",
        scale=pressure_scale_from(args),
        conversion="full_scale",
    )


def default_channels(
    args: argparse.Namespace,
    calibration: CalibrationSet | None = None,
) -> tuple[ChannelSpec, ChannelSpec, ChannelSpec]:
    bp_wave_channel = pressure_channel_spec(args.bp_wave_index, "BP waveform", "bp_wave", args, calibration)
    map_channel = pressure_channel_spec(args.map_index, "MAP", "map", args, calibration)
    co_channel = ChannelSpec(
        index=args.co_index,
        label="CO",
        unit="L/min",
        scale=CO_SCALE_LPM_PER_COUNT,
        offset=CO_OFFSET_LPM,
        conversion="co_fixed",
    )
    return bp_wave_channel, map_channel, co_channel


def pressure_channel(
    index: int | None,
    label: str,
    calibration_key: str,
    args: argparse.Namespace,
    calibration: CalibrationSet | None,
) -> ChannelSpec | None:
    if index is None:
        return None
    return pressure_channel_spec(index, label, calibration_key, args, calibration)


def load_calibration_from_args(args: argparse.Namespace) -> CalibrationSet | None:
    if args.calibration is None:
        return None
    calibration = load_calibration(args.calibration)
    print(f"[calibration] loaded {calibration.path} (sha256={calibration.sha256[:12]})")
    calibration.check_date(datetime.now().astimezone().date())
    if not calibration.has_date_range():
        print(
            "[calibration] WARNING: no valid_from/valid_until in the calibration file; "
            "make sure it was measured with the current wiring and CNAP Analog Out settings",
            file=sys.stderr,
        )
    for key, value in calibration.channels.items():
        residual = (
            f", max residual {value.max_abs_residual_mmhg:.2f} mmHg"
            if value.max_abs_residual_mmhg is not None
            else ""
        )
        print(
            f"[calibration] {key} (ch{value.channel_index}): mmHg = {value.scale_mmhg_per_raw:.6f} * raw "
            f"{value.offset_mmhg:+.3f} ({value.source}, n={value.n_points}{residual})"
        )
    return calibration


def check_calibration_coverage(
    calibration: CalibrationSet | None,
    args: argparse.Namespace,
) -> None:
    if calibration is None:
        return
    # The Beat Sys/Dia values come from these channels; refusing a partial
    # calibration avoids mixing calibrated and legacy-scaled values in one row.
    required = {
        "sys-dia": ("sys", "dia"),
        "map": ("map", "bp_wave"),
        "waveform": ("bp_wave",),
    }[args.mean_source]
    missing = [key for key in required if calibration.get(key) is None]
    if missing:
        raise CalibrationError(
            f"--mean-source {args.mean_source} needs calibration for {', '.join(missing)}; "
            "add them to the calibration file"
        )


def read_channel_scan(device: TUSBAdapio, channels: list[ChannelSpec | None]) -> dict[str, tuple[int, float] | None]:
    active_channels = [channel for channel in channels if channel is not None]
    unique_indices = sorted({channel.index for channel in active_channels})
    raw_by_index = dict(zip(unique_indices, device.read_scan(unique_indices)))
    out: dict[str, tuple[int, float] | None] = {}
    for channel in active_channels:
        raw_value = raw_by_index[channel.index]
        if not 0 <= raw_value <= ADC_MAX_RAW:
            raise InvalidScanError(f"ch{channel.index} returned raw={raw_value} outside 0..{ADC_MAX_RAW}")
        out[channel.label] = (raw_value, channel.convert(raw_value))
    return out


def is_timeout_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "timed out" in message or "timeout" in message or "errno 60" in message


def read_channel_scan_with_retries(
    device: TUSBAdapio,
    channels: list[ChannelSpec | None],
    *,
    retries: int,
    retry_sleep_s: float,
    should_stop: Any = None,
    on_retry: Any = None,
) -> dict[str, tuple[int, float] | None]:
    attempts = max(1, retries + 1)
    last_error: BaseException | None = None
    for attempt in range(attempts):
        if attempt > 0 and on_retry is not None:
            on_retry()
        try:
            return read_channel_scan(device, channels)
        except Exception as exc:
            last_error = exc
            if not is_timeout_error(exc) or attempt >= attempts - 1:
                raise
            if should_stop is not None and should_stop():
                raise
            if retry_sleep_s > 0:
                time.sleep(retry_sleep_s)
    assert last_error is not None
    raise last_error


def summarize_raw_values(values: list[int], scale: float = BP_SCALE_MMHG_PER_COUNT) -> dict[str, float]:
    if not values:
        return {
            "n": 0.0,
            "min": float("nan"),
            "max": float("nan"),
            "range": float("nan"),
            "mean": float("nan"),
            "std": float("nan"),
            "mmhg_mean": float("nan"),
            "mmhg_range": float("nan"),
            "adc_volts_mean": float("nan"),
            "source_volts_mean_nominal": float("nan"),
        }
    raw_min = min(values)
    raw_max = max(values)
    mean_raw = statistics.fmean(values)
    return {
        "n": float(len(values)),
        "min": float(raw_min),
        "max": float(raw_max),
        "range": float(raw_max - raw_min),
        "mean": mean_raw,
        "std": statistics.pstdev(values) if len(values) > 1 else 0.0,
        "mmhg_mean": mean_raw * scale,
        "mmhg_range": (raw_max - raw_min) * scale,
        "adc_volts_mean": adc_volts_from_raw(mean_raw),
        # Assumes the nominal 1/2 divider; the ADC input load makes the real
        # ratio differ, which is exactly what a calibration measures.
        "source_volts_mean_nominal": adc_volts_from_raw(mean_raw) / NOMINAL_DIVIDER_RATIO,
    }


def run_diagnose(root: Path, args: argparse.Namespace, device: TUSBAdapio) -> int:
    channels = tuple(args.channel) if args.channel is not None else DEFAULT_DIAG_CHANNELS
    for channel in channels:
        if channel < 0 or channel >= device.ADC_CHANNEL_COUNT:
            raise ValueError(f"AD channel must be 0-{device.ADC_CHANNEL_COUNT - 1}: {channel}")

    duration_s = max(0.1, float(args.duration))
    sample_rate_hz = max(1.0, float(args.sample_rate_hz))
    sample_period_s = 1.0 / sample_rate_hz
    sample_count = max(1, int(round(duration_s * sample_rate_hz)))
    pressure_scale = pressure_scale_from(args)
    started_at = iso_now()
    csv_path = args.csv
    if csv_path is None:
        session_id = time.strftime("diagnose_%Y%m%d_%H%M%S", time.localtime())
        csv_path = root / "captures" / session_id / f"{session_id}_raw_channels.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    values_by_channel: dict[int, list[int]] = {channel: [] for channel in channels}
    fieldnames = ["started_at", "sample_index", "epoch_ns", "monotonic_ns", *[f"ch{c}_raw" for c in channels]]

    print(
        f"[diagnose] sampling channels={','.join(str(c) for c in channels)} "
        f"duration={duration_s:.1f}s rate={sample_rate_hz:.1f}Hz"
    )
    next_deadline = time.monotonic()
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for sample_index in range(sample_count):
            now = time.monotonic()
            if sample_index > 0 and now < next_deadline:
                time.sleep(next_deadline - now)
            epoch_ns = time.time_ns()
            monotonic_ns = time.monotonic_ns()
            raw_values = device.read_scan(channels)
            row: dict[str, Any] = {
                "started_at": started_at,
                "sample_index": sample_index,
                "epoch_ns": epoch_ns,
                "monotonic_ns": monotonic_ns,
            }
            for channel, raw_value in zip(channels, raw_values):
                values_by_channel[channel].append(raw_value)
                row[f"ch{channel}_raw"] = raw_value
            writer.writerow(row)
            next_deadline += sample_period_s

    print(f"[diagnose] wrote raw samples to {csv_path}")
    print(
        f"[diagnose] channel summary assuming mmHg = {args.pressure_full_scale_mmhg:g} * raw / 1023; "
        "volts: ADC input = (raw - 512) * 5 / 1024, source = ADC / 0.5 (nominal divider)"
    )
    print("channel,n,min,max,range,mean,std,mean_mmHg,range_mmHg,adc_V,source_V_nominal")
    ranked: list[tuple[int, dict[str, float]]] = []
    summaries: dict[str, dict[str, float]] = {}
    for channel in channels:
        summary = summarize_raw_values(values_by_channel[channel], pressure_scale)
        summaries[f"ch{channel}"] = summary
        ranked.append((channel, summary))
        print(
            f"ch{channel},{int(summary['n'])},{summary['min']:.0f},{summary['max']:.0f},"
            f"{summary['range']:.0f},{summary['mean']:.2f},{summary['std']:.2f},"
            f"{summary['mmhg_mean']:.2f},{summary['mmhg_range']:.2f},"
            f"{summary['adc_volts_mean']:.4f},{summary['source_volts_mean_nominal']:.4f}"
        )
    ranked.sort(key=lambda item: item[1]["range"], reverse=True)
    if ranked:
        print("[diagnose] largest raw ranges: " + ", ".join(f"ch{c}={s['range']:.0f}" for c, s in ranked[:3]))
    write_json(
        metadata_path_for(csv_path),
        {
            "mode": "diagnose",
            "started_at": started_at,
            "duration_s": duration_s,
            "sample_rate_hz": sample_rate_hz,
            "channels": list(channels),
            "pressure_full_scale_mmhg": args.pressure_full_scale_mmhg,
            "output_csv": str(csv_path),
            "channel_summaries": summaries,
            "largest_raw_ranges": [
                {"channel": channel, "range_raw": summary["range"]}
                for channel, summary in ranked[:3]
            ],
            "interpretation": {
                "bp_waveform": "largest raw range should usually be the pulsatile BP waveform",
                "map": "MAP channel should move with the CNAP screen MAP during a deliberate BP change; flat range near 0 means CNAP Analog Out or wiring is not usable for MAP",
                "volts": "adc_volts uses the TUSB-ADAPIO offset-binary spec (512 = 0 V); source_volts assumes an unloaded 1/2 divider",
            },
        },
    )
    return 0


def probe_device() -> TUSBAdapio:
    ensure_tusb_runtime()
    device = TUSBAdapio()
    device.open()
    summary = device.summary()
    print(
        "[startup] AD converter detected: "
        f"product={summary.product} manufacturer={summary.manufacturer} "
        f"serial={summary.serial_number} bus={summary.bus} address={summary.address}"
    )
    return device


BEAT_FIELDNAMES = [
    "開始時刻",
    "記録開始時刻",
    "現在時刻",
    "epoch_ns",
    "monotonic_ns",
    "経過時間",
    "計測回数",
    "BP waveform Raw",
    "BP waveform [mmHg]",
    "MAP Raw",
    "MAP [mmHg]",
    "CO Raw",
    "CO [L/min]",
    "SYS Raw",
    "SYS [mmHg]",
    "DIA Raw",
    "DIA [mmHg]",
    "Beat Sys [mmHg]",
    "Beat Mean [mmHg]",
    "Beat Dia [mmHg]",
    "Beat Mean Source",
    "Beat PP [mmHg]",
    "Beat HR [bpm]",
    # Appended columns (keep existing order for positional readers).
    "記録区間",
    "区間開始時刻",
    "Beat Pressure Conversion",
    # Appended 2026-12: everything else the analog outputs give per beat.
    "IBI [ms]",
    "Wave Max [mmHg]",
    "Wave Min [mmHg]",
    "Wave Mean [mmHg]",
    "Wave dP/dt max [mmHg/s]",
    "SV [mL]",
]

RAW_STREAM_FIELDNAMES = [
    "sample_index",
    "epoch_ns",
    "monotonic_ns",
    "recording",
    "segment",
    "ad_timeout",
    "bp_wave_raw",
    "map_raw",
    "co_raw",
    "sys_raw",
    "dia_raw",
]


def make_sample(
    *,
    sample_index: int,
    elapsed_s: float,
    wall_time_iso: str,
    epoch_ns: int,
    monotonic_ns: int,
    values: dict[str, Any],
) -> dict[str, Any]:
    return {
        "sample_index": sample_index,
        "elapsed_s": elapsed_s,
        "wall_time_iso": wall_time_iso,
        "epoch_ns": epoch_ns,
        "monotonic_ns": monotonic_ns,
        **values,
    }


def beat_pressure_values(
    *,
    mean_source: str,
    bp_interval_values: list[float],
    map_value_for_row: float | None,
    sys_direct_for_row: float | None,
    dia_direct_for_row: float | None,
    map_state: str,
) -> tuple[float | None, float | None, float | None, float | None, str]:
    """Return (sys, mean, dia, pp, source label) for one beat."""
    pulse_pressure = max(bp_interval_values) - min(bp_interval_values)
    if mean_source == "sys-dia":
        if sys_direct_for_row is None or dia_direct_for_row is None:
            return None, None, None, None, "sys-dia-missing"
        sys_value = sys_direct_for_row
        dia_value = dia_direct_for_row
        if not pressure_pair_is_plausible(sys_value, dia_value):
            return None, None, None, None, "sys-dia-invalid"
        return sys_value, (sys_value + 2.0 * dia_value) / 3.0, dia_value, sys_value - dia_value, "sys-dia"
    if mean_source == "map":
        if map_value_for_row is None:
            return None, None, None, None, "map-missing"
        if map_state != "ok":
            # A frozen MAP output makes Sys/Dia an exact affine function of PP
            # (r(SBP,DBP) = -1), which is what broke the AROB reference data.
            return None, None, None, None, f"map-{map_state}"
        # BP waveform channel keeps pulse shape, but its DC offset is unreliable.
        # Anchor each beat to the dedicated MAP channel and recover Sys/Dia
        # from pulse pressure assuming MAP ~= Dia + PP/3.
        mean_value = map_value_for_row
        sys_value = mean_value + 2.0 * pulse_pressure / 3.0
        dia_value = mean_value - pulse_pressure / 3.0
        if not pressure_pair_is_plausible(sys_value, dia_value):
            return None, None, None, None, "map-invalid"
        return sys_value, mean_value, dia_value, pulse_pressure, "map"
    sys_value = max(bp_interval_values)
    dia_value = min(bp_interval_values)
    if not pressure_pair_is_plausible(sys_value, dia_value):
        return None, None, None, None, "waveform-invalid"
    return sys_value, statistics.fmean(bp_interval_values), dia_value, pulse_pressure, "waveform"


def pressure_pair_is_plausible(sys_value: float, dia_value: float) -> bool:
    return (
        math.isfinite(sys_value)
        and math.isfinite(dia_value)
        and PRESSURE_MIN_MMHG < dia_value < sys_value < PRESSURE_MAX_MMHG
    )


def judge_map_state(
    map_beat_history: deque[float],
    *,
    min_beats: int,
    max_sd_mmhg: float,
) -> str:
    if len(map_beat_history) < max(2, min_beats):
        return "pending"
    if statistics.pstdev(map_beat_history) < max_sd_mmhg:
        return "flat"
    return "ok"


def mean_or_none(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def waveform_beat_extras(
    bp_interval_values: list[float], interval_s: float, co_lpm: float | None, sample_rate_hz: float,
) -> dict[str, float | None]:
    """Per-beat values derived from the BP waveform and the CO output.

    The waveform channel's offset is not calibrated unless bp_wave is in the
    calibration file, so Wave Max/Min/Mean are on that channel's own scale.
    SV is CO / HR; it is only as good as the CO analog output.
    """
    hr = 60.0 / interval_s if interval_s > 0 else None
    slopes = [b - a for a, b in zip(bp_interval_values, bp_interval_values[1:])]
    sv = co_lpm * 1000.0 / hr if co_lpm is not None and hr and co_lpm > 0 else None
    return {
        "IBI [ms]": interval_s * 1000.0 if interval_s > 0 else None,
        "Wave Max [mmHg]": max(bp_interval_values) if bp_interval_values else None,
        "Wave Min [mmHg]": min(bp_interval_values) if bp_interval_values else None,
        "Wave Mean [mmHg]": statistics.fmean(bp_interval_values) if bp_interval_values else None,
        "Wave dP/dt max [mmHg/s]": max(slopes) * sample_rate_hz if slopes else None,
        "SV [mL]": sv,
    }


def run_logger(root: Path, args: argparse.Namespace, device: TUSBAdapio) -> int:
    calibration = load_calibration_from_args(args)
    check_calibration_coverage(calibration, args)
    if not 2 <= args.map_flat_min_beats <= args.map_flat_window_beats:
        raise ValueError("need 2 <= --map-flat-min-beats <= --map-flat-window-beats")
    bp_wave_channel, map_channel, co_channel = default_channels(args, calibration)
    sys_channel = pressure_channel(args.sys_index, "SYS", "sys", args, calibration)
    dia_channel = pressure_channel(args.dia_index, "DIA", "dia", args, calibration)
    if args.mean_source == "sys-dia" and (sys_channel is None or dia_channel is None):
        raise ValueError("--mean-source sys-dia requires --sys-index and --dia-index")
    # Record every AD input, including ones no role is assigned to, so nothing
    # the CNAP analog outputs carry is lost (raw only; no conversion is assumed).
    assigned = {c.index for c in (bp_wave_channel, map_channel, co_channel, sys_channel, dia_channel) if c is not None}
    spare_channels = [
        ChannelSpec(index=i, label=f"AUX{i}", unit="raw", scale=1.0, conversion="raw")
        for i in range(getattr(device, "ADC_CHANNEL_COUNT", 0)) if i not in assigned
    ]
    raw_fieldnames = RAW_STREAM_FIELDNAMES + [f"ch{c.index}_raw" for c in spare_channels]
    beat_channels = {
        "sys-dia": (sys_channel, dia_channel),
        "map": (map_channel, bp_wave_channel),
        "waveform": (bp_wave_channel,),
    }[args.mean_source]
    beat_conversion = (
        "calibrated"
        if all(channel is not None and channel.conversion == "calibrated" for channel in beat_channels)
        else "full_scale"
    )

    session_id = args.session_id or time.strftime("cnap_%Y%m%d_%H%M%S", time.localtime())
    output_path = ensure_output_path(root, session_id, "beats")
    meta_path = metadata_path_for(output_path)
    raw_stream_path = None if args.no_raw_stream else ensure_output_path(root, session_id, "raw")
    archive_output = archive_output_path(root, session_id, "beats", args.archive_root, args.no_archive)
    archive_meta = metadata_path_for(archive_output) if archive_output is not None else None
    archive_raw = (
        archive_output.with_name(f"{session_id}_raw.csv")
        if archive_output is not None and raw_stream_path is not None
        else None
    )

    started_at = iso_now()
    # Must hold a whole beat (up to --max-beat-interval-s) plus peak lookahead,
    # independently of the activity window, or long beats get truncated.
    sample_history: deque[dict[str, Any]] = deque(
        maxlen=max(
            8,
            int(max(args.activity_window_s, args.max_beat_interval_s + 0.5) * DEFAULT_SAMPLE_RATE_HZ) + 4,
        )
    )
    raw_history: deque[int] = deque(maxlen=max(8, int(args.activity_window_s * DEFAULT_SAMPLE_RATE_HZ)))
    map_raw_history: deque[int] = deque(
        maxlen=max(8, int(args.map_warning_window_s * DEFAULT_SAMPLE_RATE_HZ))
    )
    map_beat_history: deque[float] = deque(maxlen=max(2, int(args.map_flat_window_beats)))
    # Elapsed time and beat numbers run from the first recording start so that
    # rows stay unique when the waveform drops out and recording resumes.
    first_recording_start_mono_ns: int | None = None
    first_recording_started_at: str | None = None
    recording_active = False
    segment_index = 0
    segment_started_at: str | None = None
    inactive_candidate_start_ns: int | None = None
    last_peak_sample_index: int | None = None
    last_peak_elapsed_s: float | None = None
    beat_count = 0
    dropped_incomplete_beats = 0
    gap_invalidated_intervals = 0
    beats_by_source: dict[str, int] = {}
    sample_count = 0
    ad_timeout_count = 0
    ad_recovered_timeouts = 0
    consecutive_ad_timeout_count = 0
    last_report = time.monotonic()
    next_deadline = time.monotonic()
    active_state = False
    process_start_mono_ns = time.monotonic_ns()
    bp_value = map_value = co_value = None
    bp_raw = map_raw = co_raw = None
    wave_buffer: list[str] = []
    wave_started_at = ""

    device_summary = asdict(device.summary())
    metadata: dict[str, Any] = {
        "session_id": session_id,
        "mode": "beat_logger",
        "status": "running",
        "started_at": started_at,
        "recording_started_at": None,
        "stopped_at": None,
        "stop_reason": None,
        "error": None,
        "sample_rate_hz": DEFAULT_SAMPLE_RATE_HZ,
        "bp_wave_channel": asdict(bp_wave_channel),
        "map_channel": asdict(map_channel),
        "co_channel": asdict(co_channel),
        "sys_channel": asdict(sys_channel) if sys_channel is not None else None,
        "dia_channel": asdict(dia_channel) if dia_channel is not None else None,
        "spare_channels": [asdict(c) for c in spare_channels],
        "mean_source": args.mean_source,
        "beat_pressure_conversion": beat_conversion,
        "pressure_full_scale_mmhg": args.pressure_full_scale_mmhg,
        "calibration": calibration.to_dict() if calibration is not None else None,
        "map_warning_window_s": args.map_warning_window_s,
        "map_flat_warning_range_raw": args.map_flat_warning_range_raw,
        "map_flat_rule": {
            "window_beats": args.map_flat_window_beats,
            "min_beats": args.map_flat_min_beats,
            "max_sd_mmhg": args.map_flat_max_sd_mmhg,
            "applies_to": "mean_source=map only; flat/pending beats get empty Sys/Mean/Dia/PP",
        },
        "beat_interval": "half-open (previous peak, current peak]",
        "known_timing": (
            "CNAP SYS/DIA analog outputs update after each beat; in past captures Beat Sys "
            "matched the waveform peak of the previous row best (about one beat lag)"
        ),
        "conversion_assumptions": {
            "analog_out_reference": "-5V to 5V",
            "divider_ratio": "10k / (10k + 10k) = 1/2 (nominal; loaded by ADC input >= 10 kOhm)",
            "adc_input": "TUSB-ADAPIO -2.5..+2.5 V, offset binary, 512 = 0 V",
            "uncalibrated_pressure_formula": f"mmHg = {args.pressure_full_scale_mmhg:g} * raw / 1023",
            "calibrated_pressure_formula": "mmHg = scale * raw + offset (per channel, see calibration)",
            "co_formula": "L/min = 1 + 99 * raw / 1023",
        },
        "output_csv": str(output_path),
        "raw_stream_csv": str(raw_stream_path) if raw_stream_path is not None else None,
        "archive_output_csv": str(archive_output) if archive_output is not None else None,
        "archive_raw_stream_csv": str(archive_raw) if archive_raw is not None else None,
        "device": device_summary,
        "notes": args.notes,
    }
    # Handlers only set a flag (see StopRequest); they are installed before the
    # "running" metadata is published and restored on every exit path.
    stop_request = StopRequest()
    previous_handlers: dict[int, Any] = {}
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        previous_handlers[signum] = signal.signal(signum, stop_request.handler)
    try:
        stop_reason = "completed"
        error_text: str | None = None
        raw_handle = None
        handle = None
        scan_recovered = False
        try:
            # Inside the guarded block so that a failure here still leaves a
            # finalized (not "running") local JSON.
            write_json(meta_path, metadata)
            if archive_meta is not None:
                try:
                    write_json(archive_meta, metadata)
                except OSError as archive_exc:
                    metadata["archive_error"] = f"{type(archive_exc).__name__}: {archive_exc}"
                    write_json(meta_path, metadata)
                    print(f"[beat] WARNING: archive metadata not written: {archive_exc}", file=sys.stderr)
            handle = output_path.open("w", newline="", encoding="utf-8")
            writer = csv.DictWriter(handle, fieldnames=BEAT_FIELDNAMES)
            writer.writeheader()
            handle.flush()
            raw_writer = None
            if raw_stream_path is not None:
                raw_handle = raw_stream_path.open("w", newline="", encoding="utf-8")
                raw_writer = csv.DictWriter(raw_handle, fieldnames=raw_fieldnames, restval="")
                raw_writer.writeheader()
            print(
                f"[beat] session started_at={started_at} "
                f"bp_wave=ch{bp_wave_channel.index} map=ch{map_channel.index} co=ch{co_channel.index} "
                f"sys={f'ch{sys_channel.index}' if sys_channel is not None else 'none'} "
                f"dia={f'ch{dia_channel.index}' if dia_channel is not None else 'none'} "
                f"mean_source={args.mean_source}"
            )
            for channel in (bp_wave_channel, map_channel, sys_channel, dia_channel):
                if channel is None:
                    continue
                print(
                    f"[beat] {channel.label}: mmHg = {channel.scale:.6f} * raw {channel.offset:+.3f} "
                    f"({channel.conversion})"
                )
            if beat_conversion != "calibrated":
                print(
                    "[beat] WARNING: Beat Sys/Dia use the legacy single-gain conversion "
                    "(no offset). Values may not match the CNAP screen; pass --calibration.",
                    file=sys.stderr,
                )
            if raw_stream_path is not None:
                print(f"[beat] raw ADC stream -> {raw_stream_path}")

            def duration_reached(mono_ns: int) -> bool:
                if args.duration <= 0:
                    return False
                reference_ns = (
                    first_recording_start_mono_ns
                    if first_recording_start_mono_ns is not None
                    else process_start_mono_ns
                )
                return (mono_ns - reference_ns) / 1_000_000_000.0 >= args.duration

            while True:
                if stop_request.requested():
                    break
                now = time.monotonic()
                if sample_count > 0 and now < next_deadline:
                    time.sleep(next_deadline - now)
                if stop_request.requested():
                    break

                monotonic_ns = time.monotonic_ns()
                epoch_ns = time.time_ns()
                scan_recovered = False

                def note_retry() -> None:
                    nonlocal scan_recovered
                    scan_recovered = True

                try:
                    scan = read_channel_scan_with_retries(
                        device,
                        [bp_wave_channel, map_channel, co_channel, sys_channel, dia_channel, *spare_channels],
                        retries=max(0, int(args.ad_read_retries)),
                        retry_sleep_s=max(0.0, float(args.ad_retry_sleep_s)),
                        should_stop=stop_request.requested,
                        on_retry=note_retry,
                    )
                    consecutive_ad_timeout_count = 0
                except Exception as exc:
                    if not (is_timeout_error(exc) or isinstance(exc, InvalidScanError)):
                        raise
                    ad_timeout_count += 1
                    consecutive_ad_timeout_count += 1
                    print(
                        f"[beat] AD read timeout; continuing "
                        f"(count={ad_timeout_count}, consecutive={consecutive_ad_timeout_count}): {exc}",
                        flush=True,
                    )
                    if raw_writer is not None:
                        raw_writer.writerow(
                            {
                                "sample_index": sample_count,
                                "epoch_ns": epoch_ns,
                                "monotonic_ns": monotonic_ns,
                                "recording": int(recording_active),
                                "segment": segment_index if recording_active else "",
                                "ad_timeout": 1,
                            }
                        )
                    # A missing scan may hide the trough or the peak of the beat in
                    # progress, so drop that beat by restarting peak tracking, and
                    # forget the pre-gap samples so no peak spans the gap.
                    if last_peak_sample_index is not None:
                        gap_invalidated_intervals += 1
                    last_peak_sample_index = None
                    last_peak_elapsed_s = None
                    sample_history.clear()
                    sample_count += 1
                    next_deadline += 1.0 / DEFAULT_SAMPLE_RATE_HZ
                    if duration_reached(monotonic_ns):
                        break
                    continue
                if scan_recovered:
                    # The scan succeeded only after a retry, so its timestamp and
                    # value are late. Keep it in the raw stream (ad_timeout=2) but
                    # out of beat detection, which resumes after 3 fresh scans.
                    ad_recovered_timeouts += 1
                    if last_peak_sample_index is not None:
                        gap_invalidated_intervals += 1
                    last_peak_sample_index = None
                    last_peak_elapsed_s = None
                    sample_history.clear()
                    if raw_writer is not None:
                        late = {label: pair[0] for label, pair in scan.items() if pair is not None}
                        raw_writer.writerow(
                            {
                                "sample_index": sample_count,
                                "epoch_ns": epoch_ns,
                                "monotonic_ns": monotonic_ns,
                                "recording": int(recording_active),
                                "segment": segment_index if recording_active else "",
                                "ad_timeout": 2,
                                "bp_wave_raw": late.get("BP waveform", ""),
                                "map_raw": late.get("MAP", ""),
                                "co_raw": late.get("CO", ""),
                                "sys_raw": late.get("SYS", ""),
                                "dia_raw": late.get("DIA", ""),
                                **{f"ch{c.index}_raw": late.get(c.label, "") for c in spare_channels},
                            }
                        )
                    sample_count += 1
                    next_deadline += 1.0 / DEFAULT_SAMPLE_RATE_HZ
                    if duration_reached(monotonic_ns):
                        break
                    continue
                bp_raw, bp_value = scan["BP waveform"]
                map_pair = scan.get("MAP")
                co_pair = scan.get("CO")
                sys_pair = scan.get("SYS")
                dia_pair = scan.get("DIA")
                map_raw, map_value = map_pair if map_pair is not None else (None, None)
                co_raw, co_value = co_pair if co_pair is not None else (None, None)
                sys_raw, sys_value = sys_pair if sys_pair is not None else (None, None)
                dia_raw, dia_value = dia_pair if dia_pair is not None else (None, None)
                wall_time_iso = iso_from_epoch_ns(epoch_ns)
                sample_values = {
                    "bp_raw": bp_raw,
                    "bp_value": bp_value,
                    "map_raw": map_raw,
                    "map_value": map_value,
                    "co_raw": co_raw,
                    "co_value": co_value,
                    "sys_raw": sys_raw,
                    "sys_value": sys_value,
                    "dia_raw": dia_raw,
                    "dia_value": dia_value,
                }

                sample_history.append(
                    make_sample(
                        sample_index=sample_count,
                        elapsed_s=(
                            active_elapsed_s(monotonic_ns, first_recording_start_mono_ns)
                            if first_recording_start_mono_ns is not None
                            else 0.0
                        ),
                        wall_time_iso=wall_time_iso,
                        epoch_ns=epoch_ns,
                        monotonic_ns=monotonic_ns,
                        values=sample_values,
                    )
                )
                raw_history.append(bp_raw)
                if map_raw is not None:
                    map_raw_history.append(map_raw)
                if sample_count % WAVE_PRINT_DECIMATE == 0:
                    if not wave_buffer:
                        wave_started_at = wall_time_iso
                    wave_buffer.append(f"{bp_value:.1f}")
                if sample_count % WAVE_PRINT_EVERY_SAMPLES == 0 and wave_buffer:
                    print(
                        f"[wave] start={wave_started_at} hz={DEFAULT_SAMPLE_RATE_HZ / WAVE_PRINT_DECIMATE:g} "
                        f"v={','.join(wave_buffer)}"
                    )
                    wave_buffer.clear()

                is_active = activity_window_is_valid(
                    list(raw_history),
                    min_std_raw=args.activity_min_std_raw,
                    min_range_raw=args.activity_min_range_raw,
                )
                if is_active and not recording_active:
                    recording_active = True
                    segment_index += 1
                    segment_started_at = wall_time_iso
                    if first_recording_start_mono_ns is None:
                        first_recording_start_mono_ns = monotonic_ns
                        first_recording_started_at = wall_time_iso
                        metadata["recording_started_at"] = first_recording_started_at
                    inactive_candidate_start_ns = None
                    sample_history.clear()
                    raw_history.clear()
                    map_raw_history.clear()
                    # A frozen MAP in the new segment must not be masked by the
                    # variance of the previous segment.
                    map_beat_history.clear()
                    sample_history.append(
                        make_sample(
                            sample_index=sample_count,
                            elapsed_s=active_elapsed_s(monotonic_ns, first_recording_start_mono_ns),
                            wall_time_iso=wall_time_iso,
                            epoch_ns=epoch_ns,
                            monotonic_ns=monotonic_ns,
                            values=sample_values,
                        )
                    )
                    raw_history.append(bp_raw)
                    if map_raw is not None:
                        map_raw_history.append(map_raw)
                    last_peak_sample_index = None
                    last_peak_elapsed_s = None
                    print(
                        f"[beat] active waveform detected; recording segment {segment_index} "
                        f"started at {segment_started_at}"
                    )
                if recording_active:
                    if is_active:
                        inactive_candidate_start_ns = None
                    elif inactive_candidate_start_ns is None:
                        inactive_candidate_start_ns = monotonic_ns
                    elif (monotonic_ns - inactive_candidate_start_ns) / 1_000_000_000.0 >= args.inactive_hold_s:
                        recording_active = False
                        inactive_candidate_start_ns = None
                        sample_history.clear()
                        raw_history.clear()
                        map_raw_history.clear()
                        sample_history.append(
                            make_sample(
                                sample_index=sample_count,
                                elapsed_s=0.0,
                                wall_time_iso=wall_time_iso,
                                epoch_ns=epoch_ns,
                                monotonic_ns=monotonic_ns,
                                values=sample_values,
                            )
                        )
                        raw_history.append(bp_raw)
                        if map_raw is not None:
                            map_raw_history.append(map_raw)
                        last_peak_sample_index = None
                        last_peak_elapsed_s = None
                        print(
                            f"[beat] waveform became inactive; segment {segment_index} ended; "
                            "waiting for active waveform"
                        )
                if is_active != active_state:
                    state_label = "active" if is_active else "inactive"
                    print(f"[beat] waveform state -> {state_label}")
                    active_state = is_active

                if raw_writer is not None:
                    raw_writer.writerow(
                        {
                            "sample_index": sample_count,
                            "epoch_ns": epoch_ns,
                            "monotonic_ns": monotonic_ns,
                            "recording": int(recording_active),
                            "segment": segment_index if recording_active else "",
                            "ad_timeout": 0,
                            "bp_wave_raw": bp_raw,
                            "map_raw": "" if map_raw is None else map_raw,
                            "co_raw": "" if co_raw is None else co_raw,
                            "sys_raw": "" if sys_raw is None else sys_raw,
                            "dia_raw": "" if dia_raw is None else dia_raw,
                            **{f"ch{c.index}_raw": scan[c.label][0] for c in spare_channels if scan.get(c.label)},
                        }
                    )
                    if sample_count % DEFAULT_RAW_FLUSH_EVERY == 0:
                        raw_handle.flush()

                if recording_active and first_recording_start_mono_ns is not None:
                    sample_history[-1]["elapsed_s"] = active_elapsed_s(monotonic_ns, first_recording_start_mono_ns)

                peak_sample = None
                if recording_active:
                    peak_sample = detect_stream_peak(
                        sample_history,
                        raw_history,
                        last_peak_sample_index=last_peak_sample_index,
                        min_interval_s=args.min_beat_interval_s,
                        sample_rate_hz=DEFAULT_SAMPLE_RATE_HZ,
                        min_std_raw=args.activity_min_std_raw,
                        min_range_raw=args.activity_min_range_raw,
                    )
                if peak_sample is not None:
                    if last_peak_elapsed_s is not None and last_peak_sample_index is not None:
                        interval_s = peak_sample["elapsed_s"] - last_peak_elapsed_s
                        if args.min_beat_interval_s <= interval_s <= args.max_beat_interval_s:
                            interval_samples = samples_for_interval(
                                sample_history,
                                start_sample_index=last_peak_sample_index,
                                end_sample_index=peak_sample["sample_index"],
                            )

                            def collect(key: str) -> list[Any]:
                                return [sample[key] for sample in interval_samples if sample[key] is not None]

                            bp_interval_values = collect("bp_value")
                            # Every sample between the two peaks must be present;
                            # an evicted or missing sample would bias PP and SYS/DIA.
                            expected_samples = peak_sample["sample_index"] - last_peak_sample_index
                            if not bp_interval_values or len(interval_samples) != expected_samples:
                                dropped_incomplete_beats += 1
                            else:
                                beat_number = beat_count + 1
                                hr_value = 60.0 / interval_s if interval_s > 0 else None
                                map_value_for_row = mean_or_none(collect("map_value"))
                                co_value_for_row = mean_or_none(collect("co_value"))
                                sys_direct_for_row = mean_or_none(collect("sys_value"))
                                dia_direct_for_row = mean_or_none(collect("dia_value"))
                                map_state = "ok"
                                if args.mean_source == "map" and map_value_for_row is not None:
                                    map_beat_history.append(map_value_for_row)
                                    map_state = judge_map_state(
                                        map_beat_history,
                                        min_beats=args.map_flat_min_beats,
                                        max_sd_mmhg=args.map_flat_max_sd_mmhg,
                                    )
                                beat_sys, beat_mean, beat_dia, beat_pp, mean_source = beat_pressure_values(
                                    mean_source=args.mean_source,
                                    bp_interval_values=bp_interval_values,
                                    map_value_for_row=map_value_for_row,
                                    sys_direct_for_row=sys_direct_for_row,
                                    dia_direct_for_row=dia_direct_for_row,
                                    map_state=map_state,
                                )
                                row = {
                                    "開始時刻": started_at,
                                    "記録開始時刻": first_recording_started_at,
                                    "現在時刻": peak_sample["wall_time_iso"],
                                    "epoch_ns": peak_sample["epoch_ns"],
                                    "monotonic_ns": peak_sample["monotonic_ns"],
                                    "経過時間": f"{peak_sample['elapsed_s']:.9f}",
                                    "計測回数": beat_number,
                                    "BP waveform Raw": peak_sample["bp_raw"],
                                    "BP waveform [mmHg]": f"{peak_sample['bp_value']:.9f}",
                                    "MAP Raw": format_optional_int(mean_or_none(collect("map_raw"))),
                                    "MAP [mmHg]": format_optional_value(map_value_for_row),
                                    "CO Raw": format_optional_int(mean_or_none(collect("co_raw"))),
                                    "CO [L/min]": format_optional_value(co_value_for_row),
                                    "SYS Raw": format_optional_int(mean_or_none(collect("sys_raw"))),
                                    "SYS [mmHg]": format_optional_value(sys_direct_for_row),
                                    "DIA Raw": format_optional_int(mean_or_none(collect("dia_raw"))),
                                    "DIA [mmHg]": format_optional_value(dia_direct_for_row),
                                    "Beat Sys [mmHg]": format_optional_value(beat_sys),
                                    "Beat Mean [mmHg]": format_optional_value(beat_mean),
                                    "Beat Dia [mmHg]": format_optional_value(beat_dia),
                                    "Beat Mean Source": mean_source,
                                    "Beat PP [mmHg]": format_optional_value(beat_pp),
                                    "Beat HR [bpm]": format_optional_value(hr_value),
                                    "記録区間": segment_index,
                                    "区間開始時刻": segment_started_at,
                                    "Beat Pressure Conversion": beat_conversion,
                                    **{
                                        key: format_optional_value(value)
                                        for key, value in waveform_beat_extras(
                                            bp_interval_values, interval_s, co_value_for_row, DEFAULT_SAMPLE_RATE_HZ,
                                        ).items()
                                    },
                                }
                                writer.writerow(row)
                                handle.flush()
                                # Counters advance only after the row is on disk so the
                                # final metadata always matches the CSV.
                                beat_count = beat_number
                                beats_by_source[mean_source] = beats_by_source.get(mean_source, 0) + 1
                                print(
                                    f"[beat] now={peak_sample['wall_time_iso']} "
                                    f"t={peak_sample['elapsed_s']:.2f}s #{beat_count} seg={segment_index} "
                                    f"BP={peak_sample['bp_value']:.3f} mmHg "
                                    f"MAP={row['MAP [mmHg]']} "
                                    f"CO={row['CO [L/min]']} "
                                    f"Sys={row['Beat Sys [mmHg]']} "
                                    f"Mean={row['Beat Mean [mmHg]']} "
                                    f"Dia={row['Beat Dia [mmHg]']} "
                                    f"PP={row['Beat PP [mmHg]']} "
                                    f"mean_source={mean_source} "
                                    f"HR={row['Beat HR [bpm]']} "
                                    f"IBI={row['IBI [ms]']} "
                                    f"SV={row['SV [mL]']} "
                                    f"dPdt={row['Wave dP/dt max [mmHg/s]']} "
                                    f"WaveMean={row['Wave Mean [mmHg]']}"
                                )
                    last_peak_sample_index = peak_sample["sample_index"]
                    last_peak_elapsed_s = peak_sample["elapsed_s"]

                sample_count += 1
                next_deadline += 1.0 / DEFAULT_SAMPLE_RATE_HZ

                if args.status_interval > 0 and time.monotonic() - last_report >= args.status_interval:
                    if not recording_active:
                        print(f"[beat] {waiting_message(raw_history)}")
                    else:
                        elapsed_s = active_elapsed_s(monotonic_ns, first_recording_start_mono_ns)
                        map_raw_range = (
                            max(map_raw_history) - min(map_raw_history)
                            if map_raw_history
                            else float("nan")
                        )
                        map_note = (
                            " MAP_FLAT?"
                            if len(map_raw_history) == map_raw_history.maxlen
                            and map_raw_range <= args.map_flat_warning_range_raw
                            else ""
                        )
                        map_text = f"{map_value:.3f}" if map_value is not None else "nan"
                        co_text = f"{co_value:.3f}" if co_value is not None else "nan"
                        print(
                            f"[beat] t={elapsed_s:.2f}s beats={beat_count} seg={segment_index} "
                            f"BP={bp_value:.3f} mmHg (raw={bp_raw}) "
                            f"MAP={map_text} mmHg (raw={map_raw}, "
                            f"range{args.map_warning_window_s:.0f}s={map_raw_range:.0f}) "
                            f"CO={co_text} L/min (raw={co_raw})"
                            f"{map_note}"
                        )
                    last_report = time.monotonic()

                if duration_reached(monotonic_ns):
                    break
            if stop_request.reason is not None:
                stop_reason = stop_request.reason
                print(f"[beat] stop requested ({stop_reason}); finalizing files", file=sys.stderr)
        except KeyboardInterrupt:
            # Second Ctrl+C (escape hatch in StopRequest).
            stop_reason = "interrupted"
            print("[beat] interrupted by user", file=sys.stderr)
        except BaseException as exc:
            stop_reason = "error"
            error_text = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            # Runs on every exit path so the JSON and the archive copy are never
            # left in their "running" state. Signals only set the stop flag here.
            stop_request.finalizing = True
            if handle is not None:
                handle.close()
            if raw_handle is not None:
                raw_handle.close()
            metadata.update(
                {
                    "status": "completed" if stop_reason in ("completed", "interrupted") else stop_reason,
                    "stopped_at": iso_now(),
                    "stop_reason": stop_reason,
                    "error": error_text,
                    "samples_polled": sample_count,
                    "ad_read_timeouts": ad_timeout_count,
                    "ad_recovered_after_retry": ad_recovered_timeouts,
                    "beats_written": beat_count,
                    "beats_by_source": beats_by_source,
                    "dropped_incomplete_beats": dropped_incomplete_beats,
                    # In-progress peak intervals discarded because a scan was
                    # missed or late (one per gap, not per lost beat).
                    "gap_invalidated_intervals": gap_invalidated_intervals,
                    "recording_segments": segment_index,
                    # Lets readers check that an archived CSV belongs to this JSON.
                    "beats_csv_sha256": (
                        hashlib.sha256(output_path.read_bytes()).hexdigest() if output_path.exists() else None
                    ),
                }
            )
            write_json(meta_path, metadata)
            if archive_output is not None:
                # Data files first, metadata last: a "completed" JSON in the
                # archive implies the CSVs next to it are complete. An archive
                # failure is recorded locally instead of masking the original exit.
                try:
                    copy_if_present(output_path, archive_output)
                    if raw_stream_path is not None:
                        copy_if_present(raw_stream_path, archive_raw)
                    copy_if_present(meta_path, archive_meta)
                except OSError as archive_exc:
                    metadata["archive_error"] = f"{type(archive_exc).__name__}: {archive_exc}"
                    write_json(meta_path, metadata)
                    print(f"[beat] WARNING: archive copy failed: {archive_exc}", file=sys.stderr)
            print(f"[beat] wrote {beat_count} rows ({segment_index} segment(s)) to {output_path}")
            if archive_output is not None:
                print(f"[beat] mirrored CSV/JSON to {archive_output.parent}")
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent

    device: TUSBAdapio | None = None
    lock_handle = None
    try:
        lock_handle = acquire_capture_lock(root, take_over=args.take_over)
        ensure_tusb_runtime()
        device = probe_device()
        if args.command == "diagnose":
            return run_diagnose(root, args, device)
        return run_logger(root, args, device)
    except DeviceBusyError as exc:
        print(f"[startup] {exc}", file=sys.stderr)
        return 1
    except TUSBAdapioError as exc:
        print(f"[startup] AD converter not detected: {exc}", file=sys.stderr)
        return 1
    except CalibrationError as exc:
        print(f"[calibration] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if device is not None:
            device.close()
        if lock_handle is not None:
            lock_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
