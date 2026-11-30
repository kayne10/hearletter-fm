from __future__ import annotations

import json
import urllib.error
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from hearletter_domain.briefing import LocalConditionsConfig, Location
from hearletter_shared.local_conditions import (
    LocalConditionsError,
    describe,
    fetch_local_conditions,
    forecast_url,
)

TODAY = "2026-11-29"
DAYS = ["2026-11-28", TODAY, "2026-11-30", "2026-12-01"]

CONFIG = LocalConditionsConfig(
    weather=Location("Denver, Colorado", 39.7392, -104.9903, 1609),
    ski_resorts=(
        Location("Winter Park", 39.8868, -105.7625, 3050),
        Location("Taos Ski Valley", 36.596, -105.4545, 3300),
    ),
)


def location_result(
    *,
    snowfall: list[float | None],
    snowfall_unit: str = "inch",
    codes: list[int] | None = None,
) -> dict[str, Any]:
    """One location's entry, shaped like an Open-Meteo multi-location response."""

    return {
        "latitude": 39.74,
        "longitude": -104.99,
        "current": {
            "time": f"{TODAY}T06:00",
            "temperature_2m": 24.6,
            "weather_code": 3,
            "wind_speed_10m": 8.2,
        },
        "daily_units": {"snowfall_sum": snowfall_unit, "temperature_2m_max": "°F"},
        "daily": {
            "time": DAYS,
            "weather_code": codes or [71, 3, 73, 0],
            "temperature_2m_max": [30.1, 41.6, 28.4, 35.0],
            "temperature_2m_min": [12.0, 19.4, 10.2, 14.9],
            "precipitation_probability_max": [None, 10, 80, 5],
            "snowfall_sum": snowfall,
            "wind_speed_10m_max": [15.0, 12.4, 22.6, 9.0],
        },
    }


PAYLOAD = [
    location_result(snowfall=[0.4, 0.0, 2.1, 0.0]),
    location_result(snowfall=[6.24, 1.0, 4.0, 3.55]),
    location_result(snowfall=[0.0, 0.0, None, 0.0]),
]


def fake_get(payload: Any) -> Any:
    calls: list[str] = []

    def get(url: str, timeout: float) -> bytes:
        calls.append(url)
        return json.dumps(payload).encode()

    get.calls = calls  # type: ignore[attr-defined]
    return get


def test_reduces_forecast_to_spoken_values() -> None:
    conditions = fetch_local_conditions(
        CONFIG, timezone="America/Denver", today=TODAY, http_get=fake_get(PAYLOAD)
    )

    weather = conditions.weather
    assert weather.name == "Denver, Colorado"
    assert (weather.temperature_now_f, weather.conditions_now) == (25, "overcast")
    assert (weather.today.high_f, weather.today.low_f) == (42, 19)
    assert weather.today.precipitation_chance_pct == 10
    assert weather.tomorrow.conditions == "snow" and weather.tomorrow.snowfall_in == 2.1

    winter_park, taos = conditions.ski_resorts
    assert winter_park.name == "Winter Park"
    assert winter_park.snowfall_yesterday_in == 6.2
    assert winter_park.snowfall_today_forecast_in == 1.0
    assert winter_park.snowfall_next_two_days_forecast_in == 7.5
    assert taos.snowfall_next_two_days_forecast_in == 0.0  # a null day is skipped, not zeroed

    prompt = conditions.to_prompt_dict()
    assert "not resort-reported" in prompt["note"]
    assert [resort["name"] for resort in prompt["ski_resorts"]] == [
        "Winter Park",
        "Taos Ski Valley",
    ]


def test_converts_centimetres_when_inches_were_not_applied() -> None:
    payload = [
        location_result(snowfall=[0, 0, 0, 0]),
        location_result(snowfall=[25.4, 0, 0, 0], snowfall_unit="cm"),
        location_result(snowfall=[0, 0, 0, 0]),
    ]

    conditions = fetch_local_conditions(
        CONFIG, timezone="America/Denver", today=TODAY, http_get=fake_get(payload)
    )

    assert conditions.ski_resorts[0].snowfall_yesterday_in == 10.0


def test_request_asks_for_every_location_in_imperial_units() -> None:
    get = fake_get(PAYLOAD)
    fetch_local_conditions(CONFIG, timezone="America/Denver", today=TODAY, http_get=get)

    (url,) = get.calls
    query = {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}
    assert query["latitude"] == "39.7392,39.8868,36.596"
    assert query["longitude"] == "-104.9903,-105.7625,-105.4545"
    assert query["elevation"] == "1609,3050,3300"
    assert query["temperature_unit"] == "fahrenheit"
    assert query["precipitation_unit"] == "inch"
    assert query["wind_speed_unit"] == "mph"
    assert query["timezone"] == "America/Denver"
    assert query["past_days"] == "1"


def test_elevation_omitted_when_not_configured() -> None:
    locations = (Location("Denver", 39.7, -105.0), Location("Copper", 39.5, -106.1))

    assert "elevation" not in forecast_url(locations, timezone="UTC")


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        (PAYLOAD[:2], "returned 2 locations, expected 3"),
        ([{"daily": {}}] * 3, "Unexpected Open-Meteo response"),
        (
            [{**location_result(snowfall=[0, 0, 0, 0]), "daily": {"time": ["2020-01-01"]}}] * 3,
            "no entry for 2026-11-29",
        ),
    ],
)
def test_malformed_payload_raises(payload: Any, match: str) -> None:
    with pytest.raises(LocalConditionsError, match=match):
        fetch_local_conditions(
            CONFIG, timezone="America/Denver", today=TODAY, http_get=fake_get(payload)
        )


def test_http_failure_raises_with_context() -> None:
    def failing_get(url: str, timeout: float) -> bytes:
        raise urllib.error.URLError("connection refused")

    with pytest.raises(LocalConditionsError, match="request failed"):
        fetch_local_conditions(CONFIG, timezone="UTC", today=TODAY, http_get=failing_get)


def test_non_json_body_raises() -> None:
    with pytest.raises(LocalConditionsError, match="request failed"):
        fetch_local_conditions(
            CONFIG, timezone="UTC", today=TODAY, http_get=lambda url, timeout: b"<html>"
        )


@pytest.mark.parametrize(
    ("code", "words"),
    [
        (0, "clear"),
        (71, "light snow"),
        (86, "heavy snow showers"),
        (42, "mixed conditions"),
        (None, None),
    ],
)
def test_weather_code_words(code: int | None, words: str | None) -> None:
    assert describe(code) == words
