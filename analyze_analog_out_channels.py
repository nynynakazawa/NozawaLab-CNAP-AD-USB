#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
import statistics


BP_SCALE_MMHG_PER_COUNT = 500.0 / 1023.0


def to_float(value: str) -> float:
    try:
        return float(value)
    except Exception:
        return float("nan")


def read_rows(path: Path) -> tuple[list[str], list[dict[str, float]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        channels = [name for name in reader.fieldnames or [] if name.startswith("ch") and name.endswith("_raw")]
        rows = []
        for row in reader:
            parsed = {channel: to_float(row.get(channel, "")) for channel in channels}
            parsed["sample_index"] = to_float(row.get("sample_index", ""))
            parsed["monotonic_ns"] = to_float(row.get("monotonic_ns", ""))
            rows.append(parsed)
    return channels, rows


def finite(values: list[float]) -> list[float]:
    return [value for value in values if math.isfinite(value)]


def corr(x: list[float], y: list[float]) -> float:
    pairs = [(a, b) for a, b in zip(x, y) if math.isfinite(a) and math.isfinite(b)]
    if len(pairs) < 3:
        return float("nan")
    xs = [a for a, _ in pairs]
    ys = [b for _, b in pairs]
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    dx = [v - mx for v in xs]
    dy = [v - my for v in ys]
    denom = math.sqrt(sum(v * v for v in dx) * sum(v * v for v in dy))
    if denom <= 0.0:
        return float("nan")
    return sum(a * b for a, b in zip(dx, dy)) / denom


def smooth(values: list[float], width: int) -> list[float]:
    if width <= 1:
        return values[:]
    half = width // 2
    out = []
    for index in range(len(values)):
        window = finite(values[max(0, index - half) : min(len(values), index + half + 1)])
        out.append(statistics.fmean(window) if window else float("nan"))
    return out


def channel_stats(values: list[float], sample_rate_hz: float) -> dict[str, float]:
    vals = finite(values)
    if not vals:
        return {}
    diffs = [b - a for a, b in zip(values, values[1:]) if math.isfinite(a) and math.isfinite(b)]
    abs_diffs = [abs(value) for value in diffs]
    slow = smooth(values, max(3, int(round(sample_rate_hz * 1.5)) | 1))
    residual = [value - base for value, base in zip(values, slow) if math.isfinite(value) and math.isfinite(base)]
    return {
        "n": float(len(vals)),
        "min_raw": min(vals),
        "max_raw": max(vals),
        "range_raw": max(vals) - min(vals),
        "mean_raw": statistics.fmean(vals),
        "std_raw": statistics.pstdev(vals) if len(vals) > 1 else 0.0,
        "mean_mmhg_assuming_500raw1023": statistics.fmean(vals) * BP_SCALE_MMHG_PER_COUNT,
        "range_mmhg_assuming_500raw1023": (max(vals) - min(vals)) * BP_SCALE_MMHG_PER_COUNT,
        "median_abs_diff_raw": statistics.median(abs_diffs) if abs_diffs else 0.0,
        "p95_abs_diff_raw": percentile(abs_diffs, 95.0) if abs_diffs else 0.0,
        "hf_residual_std_raw": statistics.pstdev(residual) if len(residual) > 1 else 0.0,
    }


def percentile(values: list[float], pct: float) -> float:
    vals = sorted(finite(values))
    if not vals:
        return float("nan")
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * pct / 100.0
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def classify(stats_by_channel: dict[str, dict[str, float]], values_by_channel: dict[str, list[float]]) -> dict[str, str]:
    active = {
        channel: stats
        for channel, stats in stats_by_channel.items()
        if stats.get("range_raw", 0.0) >= 20.0
    }
    if not active:
        return {}

    bp_channel = max(
        active,
        key=lambda channel: (
            active[channel].get("hf_residual_std_raw", 0.0),
            active[channel].get("median_abs_diff_raw", 0.0),
            active[channel].get("range_raw", 0.0),
        ),
    )
    remaining = [channel for channel in active if channel != bp_channel]
    roles = {bp_channel: "BP waveform candidate"}
    if len(remaining) >= 2:
        remaining.sort(key=lambda channel: active[channel].get("mean_raw", 0.0), reverse=True)
        roles[remaining[0]] = "SYS candidate"
        roles[remaining[1]] = "DIA candidate"
        for channel in remaining[2:]:
            roles[channel] = "extra active channel"
    elif len(remaining) == 1:
        roles[remaining[0]] = "SYS/DIA candidate"
    return roles


def normalize_channel_name(value: str) -> str:
    value = value.strip()
    if value.startswith("ch") and value.endswith("_raw"):
        return value
    if value.startswith("ch"):
        return f"{value}_raw"
    if value.isdigit():
        return f"ch{value}_raw"
    return value


def full_scale_from_screen(screen_mmhg: float, raw_value: float) -> float:
    if not math.isfinite(screen_mmhg) or not math.isfinite(raw_value) or raw_value <= 0:
        return float("nan")
    return screen_mmhg * 1023.0 / raw_value


def calibration_estimates(
    stats_by_channel: dict[str, dict[str, float]],
    *,
    sys_channel: str | None,
    dia_channel: str | None,
    screen_sys: float | None,
    screen_dia: float | None,
) -> dict[str, dict[str, float]]:
    estimates: dict[str, dict[str, float]] = {}
    pairs = (
        ("SYS", sys_channel, screen_sys),
        ("DIA", dia_channel, screen_dia),
    )
    for label, channel, screen in pairs:
        if channel is None or screen is None:
            continue
        channel = normalize_channel_name(channel)
        stats = stats_by_channel.get(channel)
        if not stats:
            continue
        mean_raw = stats.get("mean_raw", float("nan"))
        median_raw = (stats.get("min_raw", float("nan")) + stats.get("max_raw", float("nan"))) / 2.0
        estimates[label] = {
            "channel": channel,
            "screen_mmhg": float(screen),
            "mean_raw": mean_raw,
            "full_scale_from_mean_raw": full_scale_from_screen(float(screen), mean_raw),
            "midrange_raw": median_raw,
            "full_scale_from_midrange_raw": full_scale_from_screen(float(screen), median_raw),
        }
    return estimates


def main() -> int:
    parser = argparse.ArgumentParser(description="Classify CNAP Analog Out raw-channel diagnostic CSV.")
    parser.add_argument("csv_path", type=Path)
    parser.add_argument("--sample-rate-hz", type=float, default=50.0)
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--sys-channel", default="")
    parser.add_argument("--dia-channel", default="")
    parser.add_argument("--screen-sys", type=float, default=None)
    parser.add_argument("--screen-dia", type=float, default=None)
    args = parser.parse_args()

    channels, rows = read_rows(args.csv_path)
    values_by_channel = {channel: [row[channel] for row in rows] for channel in channels}
    stats_by_channel = {
        channel: channel_stats(values, args.sample_rate_hz)
        for channel, values in values_by_channel.items()
    }
    roles = classify(stats_by_channel, values_by_channel)
    correlations = {}
    for left in channels:
        correlations[left] = {}
        for right in channels:
            if left == right:
                continue
            correlations[left][right] = corr(values_by_channel[left], values_by_channel[right])
    estimates = calibration_estimates(
        stats_by_channel,
        sys_channel=args.sys_channel or None,
        dia_channel=args.dia_channel or None,
        screen_sys=args.screen_sys,
        screen_dia=args.screen_dia,
    )

    payload = {
        "csv_path": str(args.csv_path),
        "sample_rate_hz": args.sample_rate_hz,
        "channel_stats": stats_by_channel,
        "roles": roles,
        "correlations": correlations,
        "calibration_estimates": estimates,
        "notes": [
            "Role inference is signal-shape based. Confirm with CNAP screen values before using as reference BP.",
            "SYS should be higher than DIA after applying the same voltage-to-pressure scaling.",
        ],
    }
    out_path = args.json or args.csv_path.with_name(args.csv_path.stem + "_analog_out_analysis.json")
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("channel,role,range_raw,mean_raw,std_raw,hf_residual_std_raw,median_abs_diff_raw,mean_mmHg_assuming_500raw1023")
    for channel in channels:
        stats = stats_by_channel[channel]
        print(
            f"{channel},{roles.get(channel, '')},"
            f"{stats.get('range_raw', float('nan')):.2f},"
            f"{stats.get('mean_raw', float('nan')):.2f},"
            f"{stats.get('std_raw', float('nan')):.2f},"
            f"{stats.get('hf_residual_std_raw', float('nan')):.2f},"
            f"{stats.get('median_abs_diff_raw', float('nan')):.2f},"
            f"{stats.get('mean_mmhg_assuming_500raw1023', float('nan')):.2f}"
        )
    print(f"analysis_json={out_path}")
    if estimates:
        print("calibration_estimates:")
        for label, estimate in estimates.items():
            print(
                f"  {label} {estimate['channel']}: "
                f"screen={estimate['screen_mmhg']:.2f} raw_mean={estimate['mean_raw']:.2f} "
                f"full_scale≈{estimate['full_scale_from_mean_raw']:.2f}"
            )
        full_scales = [
            estimate["full_scale_from_mean_raw"]
            for estimate in estimates.values()
            if math.isfinite(estimate["full_scale_from_mean_raw"])
        ]
        if full_scales:
            print(f"  suggested --pressure-full-scale-mmhg {statistics.fmean(full_scales):.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
