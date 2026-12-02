"""Fetch the listener's local weather and ski-resort snow for the briefing's opening segment.

Data comes from the Open-Meteo forecast API (free, no key). One request covers every location.
Values are modeled forecasts at each point, not resort-reported snow totals or lift status, so
the script writer is told to round them and treat them as estimates.

Failures raise LocalConditionsError; the briefing builder logs and skips the segment, so the
weather never blocks an episode.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlencode

from hearletter_domain.briefing import LocalConditionsConfig, Location

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
REQUEST_TIMEOUT_SECONDS = 10.0
CM_PER_INCH = 2.54
DAILY_FIELDS = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_probability_max",
    "snowfall_sum",
    "wind_speed_10m_max",
)
CURRENT_FIELDS = ("temperature_2m", "weather_code", "wind_speed_10m")
DATA_NOTE = (
    "Modeled forecast values from Open-Meteo at each location, not resort-reported totals. "
    "Snowfall is in inches, temperatures in Fahrenheit, wind in mph."
)

# WMO weather interpretation codes used by Open-Meteo.
WEATHER_CODES: dict[int, str] = {
    0: "clear",
    1: "mostly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "heavy rain showers",
    85: "snow showers",
    86: "heavy snow showers",
    95: "thunderstorms",
    96: "thunderstorms with hail",
    99: "thunderstorms with heavy hail",
}

HttpGet = Callable[[str, float], bytes]


class LocalConditionsError(RuntimeError):
    """Conditions could not be fetched or understood; skip the local segment."""


@dataclass(frozen=True, slots=True)
class DayForecast:
    conditions: str | None
    high_f: int | None
    low_f: int | None
    precipitation_chance_pct: int | None
    snowfall_in: float | None
    max_wind_mph: int | None


@dataclass(frozen=True, slots=True)
class CityWeather:
    name: str
    temperature_now_f: int | None
    conditions_now: str | None
    today: DayForecast
    tomorrow: DayForecast


@dataclass(frozen=True, slots=True)
class ResortSnow:
    name: str
    snowfall_yesterday_in: float | None
    snowfall_today_forecast_in: float | None
    snowfall_next_two_days_forecast_in: float | None
    today: DayForecast


@dataclass(frozen=True, slots=True)
class LocalConditions:
    weather: CityWeather
    ski_resorts: tuple[ResortSnow, ...]

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "note": DATA_NOTE,
            "weather": asdict(self.weather),
            "ski_resorts": [asdict(resort) for resort in self.ski_resorts],
        }


def fetch_local_conditions(
    config: LocalConditionsConfig,
    *,
    timezone: str,
    today: str,
    http_get: HttpGet | None = None,
) -> LocalConditions:
    """Fetch and reduce today's conditions; `today` is the episode's local ISO date."""

    url = forecast_url(config.locations, timezone=timezone)
    try:
        body = (http_get or urlopen_get)(url, REQUEST_TIMEOUT_SECONDS)
        payload = json.loads(body)
    except (OSError, ValueError) as exc:  # URLError and JSONDecodeError subclass these
        raise LocalConditionsError(f"Open-Meteo request failed: {exc!r}") from exc
    return parse_forecast(payload, config, today=today)


def forecast_url(locations: Sequence[Location], *, timezone: str) -> str:
    params = {
        # str(), not :g, which would round coordinates to six significant digits.
        "latitude": ",".join(str(location.latitude) for location in locations),
        "longitude": ",".join(str(location.longitude) for location in locations),
        "current": ",".join(CURRENT_FIELDS),
        "daily": ",".join(DAILY_FIELDS),
        "past_days": "1",
        "forecast_days": "3",
        "timezone": timezone,
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
    }
    elevations = [location.elevation_m for location in locations]
    if all(elevation is not None for elevation in elevations):
        params["elevation"] = ",".join(f"{elevation:g}" for elevation in elevations)
    return f"{FORECAST_URL}?{urlencode(params, safe=',')}"


def urlopen_get(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "hearletter-fm"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return bytes(response.read())


def parse_forecast(payload: Any, config: LocalConditionsConfig, *, today: str) -> LocalConditions:
    """Open-Meteo returns one object per location (a bare object for a single location)."""

    results = payload if isinstance(payload, list) else [payload]
    locations = config.locations
    if len(results) != len(locations):
        raise LocalConditionsError(
            f"Open-Meteo returned {len(results)} locations, expected {len(locations)}"
        )
    try:
        weather = parse_city(locations[0], results[0], today=today)
        resorts = tuple(
            parse_resort(location, result, today=today)
            for location, result in zip(locations[1:], results[1:], strict=True)
        )
    except (KeyError, TypeError, IndexError, ValueError) as exc:
        raise LocalConditionsError(f"Unexpected Open-Meteo response: {exc!r}") from exc
    return LocalConditions(weather=weather, ski_resorts=resorts)


def parse_city(location: Location, result: Mapping[str, Any], *, today: str) -> CityWeather:
    current = result.get("current") or {}
    index = today_index(result, today)
    return CityWeather(
        name=location.name,
        temperature_now_f=rounded(current.get("temperature_2m")),
        conditions_now=describe(current.get("weather_code")),
        today=day_forecast(result, index),
        tomorrow=day_forecast(result, index + 1),
    )


def parse_resort(location: Location, result: Mapping[str, Any], *, today: str) -> ResortSnow:
    index = today_index(result, today)
    snowfall = daily_snowfall_inches(result)
    upcoming = [value for value in snowfall[index + 1 : index + 3] if value is not None]
    return ResortSnow(
        name=location.name,
        snowfall_yesterday_in=one_decimal(snowfall[index - 1]) if index > 0 else None,
        snowfall_today_forecast_in=one_decimal(snowfall[index]),
        snowfall_next_two_days_forecast_in=one_decimal(sum(upcoming)) if upcoming else None,
        today=day_forecast(result, index),
    )


def today_index(result: Mapping[str, Any], today: str) -> int:
    days = list(result["daily"]["time"])
    if today not in days:
        raise LocalConditionsError(f"Forecast has no entry for {today}; got {days}")
    return days.index(today)


def day_forecast(result: Mapping[str, Any], index: int) -> DayForecast:
    daily = result["daily"]

    def value(name: str) -> Any:
        series = daily.get(name) or []
        return series[index] if index < len(series) else None

    snowfall = daily_snowfall_inches(result)
    return DayForecast(
        conditions=describe(value("weather_code")),
        high_f=rounded(value("temperature_2m_max")),
        low_f=rounded(value("temperature_2m_min")),
        precipitation_chance_pct=rounded(value("precipitation_probability_max")),
        snowfall_in=one_decimal(snowfall[index]) if index < len(snowfall) else None,
        max_wind_mph=rounded(value("wind_speed_10m_max")),
    )


def daily_snowfall_inches(result: Mapping[str, Any]) -> list[float | None]:
    """Snowfall per day in inches; Open-Meteo reports cm unless inches were honored."""

    values = result["daily"].get("snowfall_sum") or []
    unit = str((result.get("daily_units") or {}).get("snowfall_sum", "inch")).lower()
    factor = 1 / CM_PER_INCH if unit == "cm" else 1.0
    return [float(item) * factor if item is not None else None for item in values]


def describe(code: Any) -> str | None:
    if code is None:
        return None
    return WEATHER_CODES.get(int(code), "mixed conditions")


def rounded(value: Any) -> int | None:
    return round(float(value)) if value is not None else None


def one_decimal(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None
