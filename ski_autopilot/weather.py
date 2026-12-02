"""NWS gridpoint client + parser.

api.weather.gov is free, needs no key (just a User-Agent with contact info), is US-only, and its
raw gridpoint layers include ``snowfallAmount``, which is what a ski forecast actually needs.
Everything here is plain ``requests`` so the same three steps map 1:1 onto Make.com HTTP modules.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from .retry import retry

POINTS_URL = "https://api.weather.gov/points/{lat:.4f},{lon:.4f}"

# Units we know how to convert. If NWS ever changes them we fail loudly instead of posting nonsense.
EXPECTED_UNITS = {
    "snowfallAmount": "wmoUnit:mm",
    "maxTemperature": "wmoUnit:degC",
    "minTemperature": "wmoUnit:degC",
    "windGust": "wmoUnit:km_h-1",
    "windSpeed": "wmoUnit:km_h-1",
    "probabilityOfPrecipitation": "wmoUnit:percent",
    "skyCover": "wmoUnit:percent",
}

_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


class WeatherError(RuntimeError):
    """The forecast could not be fetched, parsed, or trusted."""


class _Transient(WeatherError):
    """HTTP 429 / 5xx: worth retrying."""


def parse_duration(text: str) -> timedelta:
    """ISO-8601 duration subset used by NWS valid times: P7DT13H, PT6H, PT30M, ..."""
    match = _DURATION.match(text)
    if not match:
        raise WeatherError(f"unsupported ISO-8601 duration: {text!r}")
    days, hours, minutes = (int(g) if g else 0 for g in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes)


def parse_valid_time(text: str) -> tuple[datetime, datetime]:
    """'2026-12-04T12:00:00+00:00/PT6H' -> (start, end) in UTC."""
    start_text, _, duration_text = text.partition("/")
    start = datetime.fromisoformat(start_text).astimezone(timezone.utc)
    return start, start + parse_duration(duration_text)


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime
    value: float


@dataclass
class Series:
    uom: str
    intervals: list[Interval]


@dataclass
class Forecast:
    series: dict[str, Series]
    updated: datetime
    window_start: datetime
    window_end: datetime
    elevation_m: float | None
    grid: str  # e.g. "SLC/113,169"


def parse_gridpoint(raw: dict[str, Any]) -> Forecast:
    props = raw.get("properties", raw)
    series: dict[str, Series] = {}
    for name, expected_uom in EXPECTED_UNITS.items():
        node = props.get(name)
        if not node or not node.get("values"):
            raise WeatherError(f"NWS response is missing the '{name}' layer")
        uom = node.get("uom", "")
        if uom != expected_uom:
            raise WeatherError(f"unexpected unit for {name}: {uom!r} (expected {expected_uom!r})")
        intervals = []
        for item in node["values"]:
            if item.get("value") is None:
                continue
            start, end = parse_valid_time(item["validTime"])
            intervals.append(Interval(start, end, float(item["value"])))
        intervals.sort(key=lambda iv: iv.start)
        series[name] = Series(uom, intervals)

    if props.get("validTimes"):
        window_start, window_end = parse_valid_time(props["validTimes"])
    else:
        all_iv = [iv for s in series.values() for iv in s.intervals]
        window_start = min(iv.start for iv in all_iv)
        window_end = max(iv.end for iv in all_iv)

    updated_text = props.get("updateTime")
    updated = (
        datetime.fromisoformat(updated_text).astimezone(timezone.utc) if updated_text else window_start
    )
    elevation = (props.get("elevation") or {}).get("value")
    grid = f"{props.get('gridId', '?')}/{props.get('gridX', '?')},{props.get('gridY', '?')}"
    return Forecast(series, updated, window_start, window_end, elevation, grid)


class NWSClient:
    """Two GETs: /points/{lat},{lon} -> forecastGridData URL -> the gridpoint layers."""

    def __init__(
        self,
        user_agent: str,
        session: Any | None = None,
        *,
        timeout: float = 20.0,
        attempts: int = 3,
        sleep=time.sleep,
    ) -> None:
        if not user_agent:
            raise WeatherError(
                "NWS requires a User-Agent with contact info (set NWS_USER_AGENT, e.g. "
                "'ski-forecast, you@example.com')"
            )
        self.user_agent = user_agent
        self.session = session or requests.Session()
        self.timeout = timeout
        self.attempts = attempts
        self.sleep = sleep

    def _get_json(self, url: str) -> dict[str, Any]:
        def call() -> dict[str, Any]:
            resp = self.session.get(
                url,
                headers={"User-Agent": self.user_agent, "Accept": "application/geo+json"},
                timeout=self.timeout,
            )
            if resp.status_code == 429 or resp.status_code >= 500:
                raise _Transient(f"HTTP {resp.status_code} from {url}")
            if resp.status_code >= 400:
                raise WeatherError(f"HTTP {resp.status_code} from {url}")
            return resp.json()

        return retry(
            call,
            attempts=self.attempts,
            is_retryable=lambda exc: isinstance(exc, (_Transient, requests.ConnectionError, requests.Timeout)),
            sleep=self.sleep,
        )

    def fetch_raw(self, lat: float, lon: float) -> dict[str, Any]:
        points = self._get_json(POINTS_URL.format(lat=lat, lon=lon))
        try:
            grid_url = points["properties"]["forecastGridData"]
        except KeyError as exc:
            raise WeatherError("NWS /points response has no forecastGridData URL") from exc
        return self._get_json(grid_url)

    def fetch(self, lat: float, lon: float) -> tuple[Forecast, dict[str, Any]]:
        raw = self.fetch_raw(lat, lon)
        return parse_gridpoint(raw), raw


def load_fixture(path: str | Path) -> tuple[Forecast, dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_gridpoint(raw), raw
