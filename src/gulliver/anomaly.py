"""Anomaly checks over the history of a data check: volume, freshness and NULL rate.

Every `gulliver check` run appends its measurements to a small JSON file in `.gulliver/checks/` (the last
`history` runs per check; nothing is written to the warehouse). With `anomaly` on, the next run compares its
own measurements with that history:

    band = median +/- sensitivity * 1.4826 * MAD        (MAD = median absolute deviation)

A value outside the band fails the check `anomaly_volume`, `anomaly_null_rate` or `anomaly_freshness`.
Median and MAD are robust: one bad day in the history does not move the band, and a run that was flagged is
still recorded, so a real change of level becomes the new normal after about half the history.

  volume       row count, both directions
  null_rate    percent NULL of each column in not_null / max_null, upward only
  freshness    age in hours of each column in fresh, upward only (staler than usual)

A history that never varied has MAD 0, which would make any change an anomaly, so each band has a minimum
width (FLOORS). Fewer than `min_runs` earlier runs: nothing is judged yet and the result says `learning`.
The result is a pure function of the stored history and this run's measurements: no randomness, no model.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SENSITIVITY = 3.5
DEFAULT_MIN_RUNS = 5
DEFAULT_HISTORY = 30
MAX_HISTORY = 500
MAD_TO_SIGMA = 1.4826
VERSION = 1


@dataclass(frozen=True)
class AnomalyConfig:
    enabled: bool = False
    sensitivity: float = DEFAULT_SENSITIVITY
    min_runs: int = DEFAULT_MIN_RUNS
    history: int = DEFAULT_HISTORY


def parse_config(name: str, data: dict[str, Any]) -> AnomalyConfig:
    """The anomaly keys of a [checks.<name>] table. Raises ValueError with the key that is wrong."""
    enabled = data.get("anomaly", False)
    if not isinstance(enabled, bool):
        raise ValueError(f"[checks.{name}] anomaly must be true or false, got {enabled!r}")
    sensitivity = data.get("anomaly_sensitivity", DEFAULT_SENSITIVITY)
    if isinstance(sensitivity, bool) or not isinstance(sensitivity, (int, float)) or not (
            math.isfinite(sensitivity) and 0.5 <= sensitivity <= 100):
        raise ValueError(f"[checks.{name}] anomaly_sensitivity must be a number from 0.5 to 100, got {sensitivity!r}")
    min_runs = data.get("anomaly_min_runs", DEFAULT_MIN_RUNS)
    if isinstance(min_runs, bool) or not isinstance(min_runs, int) or not 3 <= min_runs <= MAX_HISTORY:
        raise ValueError(f"[checks.{name}] anomaly_min_runs must be an integer from 3 to {MAX_HISTORY}, "
                         f"got {min_runs!r}")
    history = data.get("anomaly_history", max(DEFAULT_HISTORY, min_runs))
    if isinstance(history, bool) or not isinstance(history, int) or not min_runs <= history <= MAX_HISTORY:
        raise ValueError(f"[checks.{name}] anomaly_history must be an integer from anomaly_min_runs ({min_runs}) "
                         f"to {MAX_HISTORY}, got {history!r}")
    return AnomalyConfig(enabled, float(sensitivity), min_runs, history)


CONFIG_KEYS = frozenset({"anomaly", "anomaly_sensitivity", "anomaly_min_runs", "anomaly_history"})


# -- measurements -------------------------------------------------------------------------------------------
def metrics_from(outcomes: list[dict[str, Any]]) -> dict[str, float]:
    """What one check run measured, as {metric: number}: volume, null_rate:<column>, freshness:<column>."""
    metrics: dict[str, float] = {}
    rows = next((o.get("rows") for o in outcomes if o.get("check") == "row_count"), None)
    if isinstance(rows, int):
        metrics["volume"] = float(rows)
    for o in outcomes:
        column = o.get("column")
        if not column:
            continue
        if o.get("check") in ("not_null", "null_rate") and rows:
            metrics[f"null_rate:{column}"] = round(int(o.get("failing_rows") or 0) * 100 / rows, 4)
        elif o.get("check") == "freshness" and isinstance(o.get("age_hours"), (int, float)):
            metrics[f"freshness:{column}"] = float(o["age_hours"])
    return metrics


# -- history file -------------------------------------------------------------------------------------------
def load(path: Path) -> list[dict[str, Any]]:
    """Earlier runs, oldest first. A missing or damaged file is an empty history, never an error."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return []
    return [r for r in runs if isinstance(r, dict) and isinstance(r.get("metrics"), dict)]


def save(path: Path, runs: list[dict[str, Any]], metrics: dict[str, float], at: str,
         keep: int = DEFAULT_HISTORY) -> None:
    keep = max(1, min(int(keep), MAX_HISTORY))
    kept = [*runs, {"at": at, "metrics": metrics}][-keep:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": VERSION, "runs": kept}), encoding="utf-8")


# -- the band -----------------------------------------------------------------------------------------------
def _floor(kind: str, median: float) -> float:
    """The smallest spread a band may have, so a history that never varied does not flag every change."""
    if kind == "volume":
        return max(1.0, abs(median) * 0.01)        # 1% of the usual row count, at least one row
    if kind == "null_rate":
        return 0.5                                  # half a percentage point
    return max(0.25, abs(median) * 0.1)             # freshness: 10% of the usual age, at least 15 minutes


def band(values: list[float], kind: str, sensitivity: float = DEFAULT_SENSITIVITY) -> dict[str, float]:
    median = statistics.median(values)
    mad = statistics.median(abs(v - median) for v in values)
    spread = max(mad * MAD_TO_SIGMA, _floor(kind, median))
    low, high = median - sensitivity * spread, median + sensitivity * spread
    if kind in ("volume", "null_rate", "freshness"):
        low = max(low, 0.0)
    if kind == "null_rate":
        high = min(high, 100.0)
    return {"median": round(median, 4), "mad": round(mad, 4), "low": round(low, 4), "high": round(high, 4)}


def detect(runs: list[dict[str, Any]], metrics: dict[str, float],
           config: AnomalyConfig | None = None) -> list[dict[str, Any]]:
    """One outcome per measurement of this run, in the shape of the other check outcomes (`passed`)."""
    config = config or AnomalyConfig(enabled=True)
    out: list[dict[str, Any]] = []
    for metric in sorted(metrics):
        kind, _, column = metric.partition(":")
        value = metrics[metric]
        history = [float(r["metrics"][metric]) for r in runs[-config.history:]
                   if isinstance(r["metrics"].get(metric), (int, float)) and not isinstance(r["metrics"][metric], bool)
                   and math.isfinite(r["metrics"][metric])]
        item: dict[str, Any] = {"check": f"anomaly_{kind}", "value": value, "runs": len(history)}
        if column:
            item["column"] = column
        if len(history) < config.min_runs:
            item.update(passed=True, learning=True,
                        message=f"Learning: {len(history)} earlier run(s), {config.min_runs} are needed before "
                                "a value is judged.")
            out.append(item)
            continue
        limits = band(history, kind, config.sensitivity)
        item.update(median=limits["median"], low=limits["low"], high=limits["high"])
        if kind == "volume":
            ok = limits["low"] <= value <= limits["high"]
        else:  # more NULLs or staler data than usual; fewer or fresher is not a problem
            ok = value <= limits["high"]
        item["passed"] = ok
        if not ok:
            unit = {"volume": " rows", "null_rate": "% NULL", "freshness": " h old"}[kind]
            side = "above" if value > limits["high"] else "below"
            item["message"] = (f"{value:g}{unit} is {side} the usual range {limits['low']:g} to {limits['high']:g} "
                               f"(median {limits['median']:g} over {len(history)} runs).")
        out.append(item)
    return out
