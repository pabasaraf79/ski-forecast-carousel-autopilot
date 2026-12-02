"""Turn raw NWS layers into the handful of facts a ski carousel needs.

All aggregation happens here, in plain code, so the numbers on the slides never depend on an LLM.
The LLM (or the template copywriter) only phrases facts it is handed; ``to_prompt_text`` is the
single source of truth both for the model prompt and for the "no invented numbers" guard.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .weather import Forecast, Series


class StaleForecastError(RuntimeError):
    """Forecast is too old or does not cover the day we are posting for."""


# ----------------------------------------------------------------------------- units & formatting
def rint(x: float) -> int:
    return int(math.floor(x + 0.5))


def mm_to_in(mm: float) -> float:
    return mm / 25.4


def c_to_f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


def kmh_to_mph(kmh: float) -> float:
    return kmh / 1.609344


def fmt_in(inches: float) -> str:
    """Snow amounts: one decimal, 'trace' amounts collapse to 0."""
    return "0" if inches < 0.05 else f"{inches:.1f}"


def sky_label(pct: float | None) -> str:
    if pct is None:
        return "Unknown"
    if pct <= 12:
        return "Sunny"
    if pct <= 37:
        return "Mostly sunny"
    if pct <= 62:
        return "Partly cloudy"
    if pct <= 87:
        return "Mostly cloudy"
    return "Overcast"


def wind_label(gust_mph: int | None) -> str:
    """Simple, documented heuristic (tune to the resort): not an official lift-status signal."""
    if gust_mph is None:
        return "Wind unknown"
    if gust_mph >= 45:
        return "Lift delays likely"
    if gust_mph >= 30:
        return "Gusty, upper lifts may hold"
    if gust_mph >= 20:
        return "Breezy"
    return "Light winds"


# ----------------------------------------------------------------------------- window maths
def _overlap_seconds(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> float:
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


def sum_over(series: Series, start: datetime, end: datetime) -> float:
    """Total of an *amount* layer (snowfall) over a window, splitting intervals proportionally."""
    total = 0.0
    for iv in series.intervals:
        length = (iv.end - iv.start).total_seconds()
        overlap = _overlap_seconds(iv.start, iv.end, start, end)
        if length > 0 and overlap > 0:
            total += iv.value * overlap / length
    return total


def max_over(series: Series, start: datetime, end: datetime) -> float | None:
    values = [iv.value for iv in series.intervals if _overlap_seconds(iv.start, iv.end, start, end) > 0]
    return max(values) if values else None


def mean_over(series: Series, start: datetime, end: datetime) -> float | None:
    weighted = 0.0
    seconds = 0.0
    for iv in series.intervals:
        overlap = _overlap_seconds(iv.start, iv.end, start, end)
        weighted += iv.value * overlap
        seconds += overlap
    return weighted / seconds if seconds else None


def coverage(series: Series, start: datetime, end: datetime) -> float:
    total = (end - start).total_seconds()
    covered = sum(_overlap_seconds(iv.start, iv.end, start, end) for iv in series.intervals)
    return min(1.0, covered / total) if total else 0.0


# ----------------------------------------------------------------------------- fact objects
@dataclass
class DayFacts:
    day: date
    label: str  # "Wed Dec 2"
    short: str  # "Wed"
    high_f: int | None
    low_f: int | None  # dawn low (the overnight minimum that ends on this morning)
    snow_in: float  # whole local day
    pop_pct: int | None  # max precip chance during ski hours
    gust_mph: int | None  # max gust during ski hours
    wind_mph: int | None  # mean wind during ski hours
    sky_pct: int | None  # mean cloud cover during ski hours
    sky: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.day.isoformat(),
            "label": self.label,
            "high_f": self.high_f,
            "low_f": self.low_f,
            "snow_in": round(self.snow_in, 2),
            "pop_pct": self.pop_pct,
            "gust_mph": self.gust_mph,
            "wind_mph": self.wind_mph,
            "sky_pct": self.sky_pct,
            "sky": self.sky,
        }


@dataclass
class Facts:
    location: str
    tz: str
    today: date
    now_utc: datetime
    updated_utc: datetime
    elevation_ft: int | None
    grid: str
    days: list[DayFacts]  # today + the following days that the forecast covers
    snow_24h_in: float
    snow_72h_in: float
    snow_7d_in: float
    horizon_72h_short: str  # weekday name of "now + 72h"
    powder_day: DayFacts | None
    powder_in: float
    bluebird_day: DayFacts | None
    ski_hours: tuple[int, int]

    # --- convenience -----------------------------------------------------
    @property
    def today_facts(self) -> DayFacts:
        return self.days[0]

    def next_days(self, n: int) -> list[DayFacts]:
        return self.days[1 : 1 + n]

    def first_snow_day(self, min_in: float = 0.2) -> DayFacts | None:
        return next((d for d in self.days if d.snow_in >= min_in), None)

    def peak_day(self) -> DayFacts:
        return max(self.days, key=lambda d: d.snow_in)

    @property
    def date_label(self) -> str:
        return f"{self.today:%a}, {self.today:%b} {self.today.day}"

    # --- the single source of truth for numbers --------------------------
    def to_prompt_text(self) -> str:
        t = self.today_facts
        lines = [
            f"Location: {self.location} (NWS gridpoint {self.grid}"
            + (f", elevation about {self.elevation_ft} ft" if self.elevation_ft else "")
            + ")",
            f"Post date: {self.today:%A} {self.today:%B} {self.today.day} {self.today.year}",
            f"Forecast windows used: next 24 hours, next 72 hours, next 7 days, 3-day outlook, "
            f"ski hours {self.ski_hours[0]}:00-{self.ski_hours[1]}:00",
            f"New snow next 24 hours: {fmt_in(self.snow_24h_in)} in",
            f"New snow next 72 hours (through {self.horizon_72h_short}): {fmt_in(self.snow_72h_in)} in",
            f"New snow next 7 days: {fmt_in(self.snow_7d_in)} in",
            f"Today ({t.label}): high {t.high_f} F, low {t.low_f} F, {t.sky}, "
            f"precip chance {t.pop_pct}%, gusts up to {t.gust_mph} mph, average wind {t.wind_mph} mph",
        ]
        for d in self.days:
            lines.append(
                f"{d.label}: high {d.high_f} F, low {d.low_f} F, snow {fmt_in(d.snow_in)} in, "
                f"{d.sky}, precip chance {d.pop_pct}%, gusts {d.gust_mph} mph"
            )
        if self.powder_day:
            lines.append(
                f"Best powder morning: {self.powder_day.label} with {fmt_in(self.powder_in)} in "
                f"of new snow in the 24 hours before 8:00"
            )
        else:
            lines.append("Best powder morning: none (no morning reaches the powder threshold)")
        if self.bluebird_day:
            lines.append(f"Best dry, calm, bright day: {self.bluebird_day.label}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "location": self.location,
            "today": self.today.isoformat(),
            "updated_utc": self.updated_utc.isoformat(),
            "grid": self.grid,
            "elevation_ft": self.elevation_ft,
            "snow_24h_in": round(self.snow_24h_in, 2),
            "snow_72h_in": round(self.snow_72h_in, 2),
            "snow_7d_in": round(self.snow_7d_in, 2),
            "powder_day": self.powder_day.label if self.powder_day else None,
            "powder_in": round(self.powder_in, 2),
            "bluebird_day": self.bluebird_day.label if self.bluebird_day else None,
            "days": [d.to_dict() for d in self.days],
        }


# ----------------------------------------------------------------------------- builder
def _local(d: date, hour: int, tz: ZoneInfo) -> datetime:
    return datetime.combine(d, dtime(hour), tzinfo=tz)


def build_facts(
    forecast: Forecast,
    now: datetime,
    *,
    location: str,
    tz_name: str,
    ski_hours: tuple[int, int] = (8, 16),
    powder_min_in: float = 2.0,
    max_age_hours: float = 24.0,
    horizon_days: int = 7,
) -> Facts:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz = ZoneInfo(tz_name)
    now_utc = now.astimezone(timezone.utc)

    age = now_utc - forecast.updated
    if age > timedelta(hours=max_age_hours):
        raise StaleForecastError(
            f"forecast was last updated {age.total_seconds() / 3600:.1f}h ago (limit {max_age_hours:.0f}h)"
        )
    today = now_utc.astimezone(tz).date()
    snow = forecast.series["snowfallAmount"]
    sky = forecast.series["skyCover"]
    pop = forecast.series["probabilityOfPrecipitation"]
    gust = forecast.series["windGust"]
    wind = forecast.series["windSpeed"]
    tmax = forecast.series["maxTemperature"]
    tmin = forecast.series["minTemperature"]

    days: list[DayFacts] = []
    for i in range(horizon_days):
        d = today + timedelta(days=i)
        d0, d1 = _local(d, 0, tz), _local(d + timedelta(days=1), 0, tz)
        cov = coverage(snow, d0, d1)
        if i == 0 and cov < 0.5:
            raise StaleForecastError(f"forecast does not cover {d} (only {cov:.0%})")
        if cov < 0.5:
            break  # do not publish days the forecast barely reaches
        s0, s1 = _local(d, ski_hours[0], tz), _local(d, ski_hours[1], tz)

        highs = [c_to_f(iv.value) for iv in tmax.intervals if iv.start.astimezone(tz).date() == d]
        lows = [
            c_to_f(iv.value)
            for iv in tmin.intervals
            if (iv.end - timedelta(seconds=1)).astimezone(tz).date() == d
        ]
        g = max_over(gust, s0, s1)
        w = mean_over(wind, s0, s1)
        c = mean_over(sky, s0, s1)
        p = max_over(pop, s0, s1)
        days.append(
            DayFacts(
                day=d,
                label=f"{d:%a} {d:%b} {d.day}",
                short=f"{d:%a}",
                high_f=rint(max(highs)) if highs else None,
                low_f=rint(min(lows)) if lows else None,
                snow_in=mm_to_in(sum_over(snow, d0, d1)),
                pop_pct=rint(p) if p is not None else None,
                gust_mph=rint(kmh_to_mph(g)) if g is not None else None,
                wind_mph=rint(kmh_to_mph(w)) if w is not None else None,
                sky_pct=rint(c) if c is not None else None,
                sky=sky_label(c),
            )
        )

    end_7d = min(forecast.window_end, _local(days[-1].day + timedelta(days=1), 0, tz))
    snow_24h = mm_to_in(sum_over(snow, now_utc, now_utc + timedelta(hours=24)))
    snow_72h = mm_to_in(sum_over(snow, now_utc, now_utc + timedelta(hours=72)))
    snow_7d = mm_to_in(sum_over(snow, now_utc, end_7d))
    horizon_short = f"{(now_utc + timedelta(hours=72)).astimezone(tz):%a}"

    # Powder morning = most new snow in the 24 h before 08:00 local, if it clears the threshold.
    best: tuple[float, DayFacts] | None = None
    for d in days:
        w0 = _local(d.day - timedelta(days=1), 8, tz)
        w1 = _local(d.day, 8, tz)
        if w0 < forecast.window_start:
            continue
        amount = mm_to_in(sum_over(snow, w0, w1))
        if amount >= powder_min_in and (best is None or amount > best[0]):
            best = (amount, d)

    # Bluebird fallback = driest, calmest, brightest day with no meaningful snow.
    calm = [d for d in days if d.snow_in < 0.1 and (d.gust_mph or 0) < 25 and d.sky_pct is not None]
    bluebird = min(calm, key=lambda d: (d.sky_pct, d.pop_pct or 0)) if calm else None

    return Facts(
        location=location,
        tz=tz_name,
        today=today,
        now_utc=now_utc,
        updated_utc=forecast.updated,
        elevation_ft=rint(forecast.elevation_m * 3.28084) if forecast.elevation_m else None,
        grid=forecast.grid,
        days=days,
        snow_24h_in=snow_24h,
        snow_72h_in=snow_72h,
        snow_7d_in=snow_7d,
        horizon_72h_short=horizon_short,
        powder_day=best[1] if best else None,
        powder_in=best[0] if best else 0.0,
        bluebird_day=bluebird,
        ski_hours=ski_hours,
    )
