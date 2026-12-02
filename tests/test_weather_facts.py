from datetime import datetime, timedelta, timezone

import pytest
import requests

from conftest import FIXTURE, NOW, FakeResponse, ScriptedSession
from ski_autopilot.facts import (StaleForecastError, build_facts, c_to_f, fmt_in, kmh_to_mph, mm_to_in,
                                 sum_over)
from ski_autopilot.weather import (NWSClient, WeatherError, load_fixture, parse_duration, parse_gridpoint,
                                   parse_valid_time)


def facts(now=NOW, **kw):
    forecast, _ = load_fixture(FIXTURE)
    return build_facts(forecast, now, location="Park City", tz_name="America/Denver", **kw)


# ----------------------------------------------------------------------------- parsing
@pytest.mark.parametrize("text,expected", [
    ("PT6H", timedelta(hours=6)), ("P7DT13H", timedelta(days=7, hours=13)),
    ("PT30M", timedelta(minutes=30)), ("P1D", timedelta(days=1)),
])
def test_parse_duration(text, expected):
    assert parse_duration(text) == expected


def test_parse_duration_rejects_garbage():
    with pytest.raises(WeatherError):
        parse_duration("6 hours")


def test_parse_valid_time_is_utc():
    start, end = parse_valid_time("2026-12-04T12:00:00+00:00/PT6H")
    assert start == datetime(2026, 12, 4, 12, tzinfo=timezone.utc) and end - start == timedelta(hours=6)


def test_fixture_parses_all_layers():
    forecast, raw = load_fixture(FIXTURE)
    snow = forecast.series["snowfallAmount"]
    assert len(snow.intervals) == 30 and snow.uom == "wmoUnit:mm"
    assert round(sum(i.value for i in snow.intervals), 2) == 101.6  # the Dec 4-6 storm, in mm
    assert forecast.grid == "SLC/113,169"


def test_missing_layer_and_wrong_unit_fail_loudly():
    _, raw = load_fixture(FIXTURE)
    broken = {"properties": {k: v for k, v in raw["properties"].items() if k != "windGust"}}
    with pytest.raises(WeatherError, match="windGust"):
        parse_gridpoint(broken)
    raw["properties"]["snowfallAmount"]["uom"] = "wmoUnit:cm"
    with pytest.raises(WeatherError, match="unexpected unit"):
        parse_gridpoint(raw)


# ----------------------------------------------------------------------------- NWS client
def _points():
    return FakeResponse(200, {"properties": {"forecastGridData": "https://api.weather.gov/gridpoints/SLC/113,169"}})


def test_client_retries_503_then_succeeds():
    _, raw = load_fixture(FIXTURE)
    session = ScriptedSession([FakeResponse(503), _points(), FakeResponse(200, raw)])
    sleeps = []
    forecast, _ = NWSClient("ski-forecast, test@example.com", session, sleep=sleeps.append).fetch(40.6514, -111.508)
    assert forecast.grid == "SLC/113,169" and sleeps == [1.0]
    assert all("User-Agent" in kw["headers"] for _, _, kw in session.calls)


def test_client_retries_connection_errors_and_gives_up():
    session = ScriptedSession([requests.ConnectionError("down")] * 3)
    with pytest.raises(requests.ConnectionError):
        NWSClient("ua", session, sleep=lambda s: None).fetch(40.0, -111.0)
    assert len(session.calls) == 3


def test_client_does_not_retry_404_and_needs_user_agent():
    session = ScriptedSession([FakeResponse(404)])
    with pytest.raises(WeatherError, match="404"):
        NWSClient("ua", session, sleep=lambda s: None).fetch(0, 0)
    assert len(session.calls) == 1
    with pytest.raises(WeatherError, match="User-Agent"):
        NWSClient("")


# ----------------------------------------------------------------------------- facts
def test_unit_conversions():
    assert c_to_f(0) == 32 and round(c_to_f(100)) == 212
    assert round(kmh_to_mph(1.609344), 6) == 1 and mm_to_in(25.4) == 1
    assert fmt_in(0.02) == "0" and fmt_in(2.66) == "2.7"


def test_today_and_day_by_day_numbers():
    f = facts()
    today = f.today_facts
    assert (today.label, today.high_f, today.low_f, today.sky) == ("Wed Dec 2", 45, 32, "Mostly cloudy")
    assert len(f.days) == 7 and f.days[-1].label == "Tue Dec 8"
    by_label = {d.label: d for d in f.days}
    # Local-midnight splitting: the 23:00-05:00 block is divided between Fri and Sat (not assigned in one lump).
    assert round(by_label["Fri Dec 4"].snow_in, 1) == 1.2
    assert round(by_label["Sat Dec 5"].snow_in, 1) == 2.7
    assert round(sum(d.snow_in for d in f.days), 2) == 4.0  # nothing lost or double counted at the seams


def test_window_totals_and_powder_morning():
    f = facts()
    assert f.snow_24h_in == 0 and round(f.snow_72h_in, 1) == 2.4 and round(f.snow_7d_in, 1) == 4.0
    assert f.horizon_72h_short == "Sat"
    assert f.powder_day.label == "Sat Dec 5" and round(f.powder_in, 1) == 2.6
    assert f.bluebird_day.label == "Tue Dec 8"


def test_powder_threshold_is_configurable():
    assert facts(powder_min_in=3.0).powder_day is None


def test_stale_forecast_is_refused():
    with pytest.raises(StaleForecastError, match="last updated"):
        facts(now=NOW + timedelta(days=2))


def test_sum_over_splits_proportionally():
    forecast, _ = load_fixture(FIXTURE)
    snow = forecast.series["snowfallAmount"]
    start = datetime(2026, 12, 5, 6, tzinfo=timezone.utc)
    half = sum_over(snow, start, start + timedelta(hours=3))  # half of the 33.02 mm block
    assert round(half, 2) == 16.51


def test_prompt_text_contains_every_number_the_slides_use():
    text = facts().to_prompt_text()
    for needle in ("2.4 in", "4.0 in", "Sat Dec 5", "precip chance 35%", "gusts up to 7 mph"):
        assert needle in text
