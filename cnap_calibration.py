"""Per-channel linear calibration for CNAP analog outputs read through TUSB-ADAPIO.

The legacy conversion ``mmHg = full_scale * raw / 1023`` has no offset term.
The 10k/10k input divider is loaded by the ADC input (spec: >= 10 kOhm), which
shifts both gain and zero point, so a single gain cannot match the CNAP screen
at both SYS and DIA. A calibration file gives each pressure channel its own
``mmHg = scale * raw + offset``.

Calibration file (JSON)::

    {
      "description": "free text",
      "valid_from": "2026-12-01",
      "valid_until": "2027-03-31",
      "channels": {
        "sys": {"channel_index": 1, "points": [{"raw": 410.0, "mmhg": 70.0}, {"raw": 530.0, "mmhg": 115.0}]},
        "dia": {"channel_index": 0, "points": [...]},
        "bp_wave": {"channel_index": 2, "scale_mmhg_per_raw": 0.37, "offset_mmhg": -82.0}
      }
    }

Each channel takes either ``points`` (two or more raw/mmHg pairs, fitted by least
squares) or an explicit ``scale_mmhg_per_raw`` and ``offset_mmhg``. ``channel_index``
(the TUSB-ADAPIO input the calibration was measured on) is required and is
checked against the capture's wiring. ``valid_from`` / ``valid_until`` (inclusive
ISO dates) limit which recordings the file may be applied to; a calibration is
only valid for the wiring and CNAP Analog Out settings it was measured with.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
import math
from pathlib import Path
from typing import Any

PRESSURE_CHANNEL_KEYS = ("bp_wave", "map", "sys", "dia")
ADC_MAX_RAW = 1023
ADC_CHANNEL_COUNT = 6


class CalibrationError(ValueError):
    """Raised when a calibration file is malformed or physically implausible."""


@dataclass(frozen=True)
class LinearCalibration:
    scale_mmhg_per_raw: float
    offset_mmhg: float
    source: str
    channel_index: int
    n_points: int = 0
    max_abs_residual_mmhg: float | None = None

    def convert(self, raw_value: float) -> float:
        return raw_value * self.scale_mmhg_per_raw + self.offset_mmhg

    def to_dict(self) -> dict[str, Any]:
        return {
            "scale_mmhg_per_raw": self.scale_mmhg_per_raw,
            "offset_mmhg": self.offset_mmhg,
            "source": self.source,
            "channel_index": self.channel_index,
            "n_points": self.n_points,
            "max_abs_residual_mmhg": self.max_abs_residual_mmhg,
        }


@dataclass(frozen=True)
class CalibrationSet:
    channels: dict[str, LinearCalibration]
    path: str
    sha256: str
    description: str
    valid_from: date | None = None
    valid_until: date | None = None

    def get(self, key: str) -> LinearCalibration | None:
        return self.channels.get(key)

    def check_channel(self, key: str, index: int) -> LinearCalibration | None:
        calibration = self.get(key)
        if calibration is not None and calibration.channel_index != index:
            raise CalibrationError(
                f"calibration for '{key}' was measured on ch{calibration.channel_index}, "
                f"but this capture reads '{key}' from ch{index}"
            )
        return calibration

    def check_date(self, recorded_on: date) -> None:
        if self.valid_from is not None and recorded_on < self.valid_from:
            raise CalibrationError(f"recording date {recorded_on} is before valid_from {self.valid_from}")
        if self.valid_until is not None and recorded_on > self.valid_until:
            raise CalibrationError(f"recording date {recorded_on} is after valid_until {self.valid_until}")

    def has_date_range(self) -> bool:
        return self.valid_from is not None or self.valid_until is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "description": self.description,
            "valid_from": self.valid_from.isoformat() if self.valid_from else None,
            "valid_until": self.valid_until.isoformat() if self.valid_until else None,
            "channels": {key: value.to_dict() for key, value in self.channels.items()},
        }


def _finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationError(f"{label} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise CalibrationError(f"{label} must be finite, got {value!r}")
    return number


def fit_points(points: list[dict[str, Any]], label: str, channel_index: int) -> LinearCalibration:
    if not isinstance(points, list) or len(points) < 2:
        raise CalibrationError(f"{label}: 'points' needs at least 2 entries")
    raws: list[float] = []
    mmhgs: list[float] = []
    for index, point in enumerate(points):
        if not isinstance(point, dict) or set(point) - {"raw", "mmhg", "note"}:
            raise CalibrationError(f"{label}: point {index} must be {{raw, mmhg[, note]}}")
        raw = _finite_number(point.get("raw"), f"{label}.points[{index}].raw")
        if not 0.0 <= raw <= ADC_MAX_RAW:
            raise CalibrationError(f"{label}: point {index} raw={raw} outside 0..{ADC_MAX_RAW}")
        raws.append(raw)
        mmhgs.append(_finite_number(point.get("mmhg"), f"{label}.points[{index}].mmhg"))

    n = len(raws)
    mean_raw = sum(raws) / n
    mean_mmhg = sum(mmhgs) / n
    sxx = sum((r - mean_raw) ** 2 for r in raws)
    if sxx <= 0.0:
        raise CalibrationError(f"{label}: points need at least two distinct raw values")
    sxy = sum((r - mean_raw) * (m - mean_mmhg) for r, m in zip(raws, mmhgs))
    scale = sxy / sxx
    offset = mean_mmhg - scale * mean_raw
    residuals = [abs(m - (scale * r + offset)) for r, m in zip(raws, mmhgs)]
    calibration = LinearCalibration(
        scale_mmhg_per_raw=scale,
        offset_mmhg=offset,
        source="points",
        channel_index=channel_index,
        n_points=n,
        max_abs_residual_mmhg=max(residuals) if n > 2 else None,
    )
    _check_plausible(calibration, label)
    return calibration


def _check_plausible(calibration: LinearCalibration, label: str) -> None:
    # Pressure must rise with raw count, and the full ADC span must cover a
    # physiological range without being absurdly coarse.
    if calibration.scale_mmhg_per_raw <= 0.0:
        raise CalibrationError(f"{label}: scale must be positive (pressure rises with raw)")
    span = calibration.scale_mmhg_per_raw * ADC_MAX_RAW
    if not 50.0 <= span <= 2000.0:
        raise CalibrationError(
            f"{label}: full ADC span maps to {span:.1f} mmHg; expected 50..2000. Check the points."
        )


def parse_channel(entry: Any, label: str) -> LinearCalibration:
    if not isinstance(entry, dict):
        raise CalibrationError(f"{label}: entry must be an object")
    has_points = "points" in entry
    has_explicit = "scale_mmhg_per_raw" in entry or "offset_mmhg" in entry
    if has_points == has_explicit:
        raise CalibrationError(
            f"{label}: give either 'points' or both 'scale_mmhg_per_raw' and 'offset_mmhg'"
        )
    unknown = set(entry) - {"points", "scale_mmhg_per_raw", "offset_mmhg", "note", "channel_index"}
    if unknown:
        raise CalibrationError(f"{label}: unknown keys {sorted(unknown)}")
    channel_index = entry.get("channel_index")
    if isinstance(channel_index, bool) or not isinstance(channel_index, int) or not 0 <= channel_index < ADC_CHANNEL_COUNT:
        raise CalibrationError(f"{label}: 'channel_index' (0..{ADC_CHANNEL_COUNT - 1}) is required")
    if has_points:
        return fit_points(entry["points"], label, channel_index)
    calibration = LinearCalibration(
        scale_mmhg_per_raw=_finite_number(entry.get("scale_mmhg_per_raw"), f"{label}.scale_mmhg_per_raw"),
        offset_mmhg=_finite_number(entry.get("offset_mmhg"), f"{label}.offset_mmhg"),
        source="explicit",
        channel_index=channel_index,
    )
    _check_plausible(calibration, label)
    return calibration


def load_calibration(path: Path) -> CalibrationSet:
    path = Path(path).expanduser().resolve()
    data = path.read_bytes()
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CalibrationError(f"{path}: not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("channels"), dict):
        raise CalibrationError(f"{path}: top level must contain a 'channels' object")
    unknown_top = set(payload) - {"channels", "description", "valid_from", "valid_until"}
    if unknown_top:
        raise CalibrationError(f"{path}: unknown top-level keys {sorted(unknown_top)}")
    channels: dict[str, LinearCalibration] = {}
    for key, entry in payload["channels"].items():
        if key not in PRESSURE_CHANNEL_KEYS:
            raise CalibrationError(f"{path}: unknown channel '{key}'; use one of {PRESSURE_CHANNEL_KEYS}")
        channels[key] = parse_channel(entry, key)
    if not channels:
        raise CalibrationError(f"{path}: 'channels' is empty")
    valid_from = _parse_date(payload.get("valid_from"), f"{path}: valid_from")
    valid_until = _parse_date(payload.get("valid_until"), f"{path}: valid_until")
    if valid_from is not None and valid_until is not None and valid_from > valid_until:
        raise CalibrationError(f"{path}: valid_from is after valid_until")
    return CalibrationSet(
        channels=channels,
        path=str(path),
        sha256=hashlib.sha256(data).hexdigest(),
        description=str(payload.get("description", "")),
        valid_from=valid_from,
        valid_until=valid_until,
    )


def _parse_date(value: Any, label: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CalibrationError(f"{label} must be an ISO date string")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CalibrationError(f"{label}: {exc}") from exc
