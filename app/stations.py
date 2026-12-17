"""Station registry (SPEC §5.1).

Coordinates, names, time zones and elevations come from `https://api.weather.gov/stations/<ID>` (GeoJSON
`geometry.coordinates` = `[lon, lat]`), verified on 2026-12-17 by `scripts/spike_weather.py` (T01); the recorded
responses are in `tests/fixtures/nws/station_<ID>.json` and `tests/test_fixtures.py` checks this table against them.
σ priors live in `app/core/reference.py` (`sigma_floor_for`), not here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Station:
    """One NWS observing station we forecast for."""

    station_id: str  # ICAO id, also the IEM CLI / NWS / AWC / ACIS id
    city: str  # short name for copy ("New York")
    name: str  # NWS station name
    tz: str  # IANA time zone of the climate day
    cli_pil: str  # AWIPS id of the daily climate report
    lat: float
    lon: float
    elevation_m: float
    label: str = ""  # short station name for the reveal's facts line ("Central Park"), our wording


STATIONS: dict[str, Station] = {
    s.station_id: s
    for s in (
        Station("KNYC", "New York", "New York City, Central Park", "America/New_York", "CLINYC",
                40.78333, -73.96667, 46.9392, label="Central Park"),
        Station("KMDW", "Chicago", "Chicago, Chicago Midway Airport", "America/Chicago", "CLIMDW",
                41.78417, -87.75528, 188.0616, label="Midway"),
        Station("KMIA", "Miami", "Miami, Miami International Airport", "America/New_York", "CLIMIA",
                25.79056, -80.31639, 3.048, label="Miami Intl"),
        Station("KLAX", "Los Angeles", "Los Angeles, Los Angeles International Airport", "America/Los_Angeles",
                "CLILAX", 33.93806, -118.38889, 38.1, label="LAX"),
    )
}

GAME_STATIONS: tuple[str, ...] = ("KNYC", "KMDW")  # D1/H1/S0 and D2; KMIA/KLAX are benchmark-only (SPEC §5.1)


def get_station(station_id: str) -> Station:
    """The registry entry for `station_id` (case-insensitive); `KeyError` for an unknown station (fail closed)."""
    return STATIONS[station_id.strip().upper()]
