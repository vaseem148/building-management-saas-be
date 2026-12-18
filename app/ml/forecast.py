"""Weekly ticket-volume forecasting with Holt-Winters exponential smoothing.

Dubai maintenance demand is strongly seasonal (AC tickets roughly triple between May and
September), so the model is additive Holt-Winters with a 52-week season, fitted per tower and
category on the ticket history. The band is an 80% interval from the in-sample residuals, widened
with the horizon. Short histories degrade gracefully: Holt's linear trend below two full seasons,
then a flat mean.
"""

from __future__ import annotations

import math
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

DUBAI = ZoneInfo("Asia/Dubai")
SEASON_WEEKS = 52
Z_80 = 1.2816


@dataclass(frozen=True, slots=True)
class ForecastPoint:
    week_start: date
    mean: float
    lower: float
    upper: float


@dataclass(frozen=True, slots=True)
class ForecastResult:
    history: list[tuple[date, int]]
    points: list[ForecastPoint]
    method: str


def week_start(moment: datetime | date) -> date:
    """Monday of the (Dubai-local) week containing `moment`."""
    day = moment.astimezone(DUBAI).date() if isinstance(moment, datetime) else moment
    return day - timedelta(days=day.weekday())


def weekly_counts(timestamps: Iterable[datetime], *, start: date, end: date) -> list[tuple[date, int]]:
    """Counts per week from `start`'s week to `end`'s week inclusive, zero-filled."""
    first, last = week_start(start), week_start(end)
    counts: dict[date, int] = {}
    for moment in timestamps:
        key = week_start(moment)
        if first <= key <= last:
            counts[key] = counts.get(key, 0) + 1
    weeks = []
    cursor = first
    while cursor <= last:
        weeks.append((cursor, counts.get(cursor, 0)))
        cursor += timedelta(days=7)
    return weeks


def _fit_predict(values: np.ndarray, horizon: int) -> tuple[np.ndarray, np.ndarray, str]:
    """Returns (fitted in-sample values, forecast, method name)."""
    from statsmodels.tsa.holtwinters import ExponentialSmoothing

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if len(values) >= 2 * SEASON_WEEKS:
            model = ExponentialSmoothing(
                values,
                trend="add",
                damped_trend=True,
                seasonal="add",
                seasonal_periods=SEASON_WEEKS,
                initialization_method="heuristic",
            ).fit(optimized=True)
            method = "holt_winters"
        elif len(values) >= 8:
            model = ExponentialSmoothing(values, trend="add", damped_trend=True, initialization_method="estimated").fit(
                optimized=True
            )
            method = "holt"
        else:
            mean = float(values.mean()) if len(values) else 0.0
            return np.full(len(values), mean), np.full(horizon, mean), "mean"
    return np.asarray(model.fittedvalues), np.asarray(model.forecast(horizon)), method


def forecast_weekly(history: list[tuple[date, int]], horizon: int = 12) -> ForecastResult:
    values = np.array([count for _, count in history], dtype=float)
    fitted, predicted, method = _fit_predict(values, horizon)
    residuals = values - fitted
    sigma = float(np.std(residuals[-SEASON_WEEKS:])) if len(residuals) else 0.0
    if not math.isfinite(sigma):
        sigma = 0.0
    last_week = history[-1][0] if history else week_start(datetime.now(DUBAI))
    points = []
    for step in range(1, horizon + 1):
        mean = max(float(predicted[step - 1]), 0.0)
        spread = Z_80 * sigma * math.sqrt(1 + 0.08 * (step - 1))
        points.append(
            ForecastPoint(
                week_start=last_week + timedelta(days=7 * step),
                mean=round(mean, 2),
                lower=round(max(mean - spread, 0.0), 2),
                upper=round(mean + spread, 2),
            )
        )
    return ForecastResult(history=history, points=points, method=method)
