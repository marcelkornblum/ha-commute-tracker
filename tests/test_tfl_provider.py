"""Unit tests for the TfLTransitProvider against static JSON fixtures."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest

from custom_components.commute_tracker.corridor import filter_approaching_departures
from custom_components.commute_tracker.models import (
    DeparturePrediction,
    RouteConfig,
    TransitMode,
)
from custom_components.commute_tracker.providers.tfl import (
    TfLTransitProvider,
    clean_stop_name,
)
from tests.snapshot_adapter import extract_snapshot_telemetry


def test_clean_stop_name() -> None:
    """Verify clean_stop_name removes suffixes and applies friendly mappings."""
    assert clean_stop_name(raw_name="Waterloo Rail Station") == "Waterloo"
    assert clean_stop_name(raw_name="Oxford Circus Station") == "Oxford Circus"
    assert clean_stop_name(raw_name="Southfields Parade") == "Southfields"
    assert (
        clean_stop_name(raw_name="Charing Cross Underground Station") == "Trafalgar Sq"
    )
    assert (
        clean_stop_name(raw_name="Charing Cross Stn  / Trafalgar Square")
        == "Trafalgar Sq"
    )
    assert (
        clean_stop_name(raw_name="Westminster Stn  / Parliament Square")
        == "Westminster"
    )
    assert clean_stop_name(raw_name="Aldgate") == "Aldgate"


@pytest.fixture
def tfl_provider() -> TfLTransitProvider:
    """Return an instantiated TfLTransitProvider."""
    return TfLTransitProvider()


def test_tfl_provider_metadata(tfl_provider: TfLTransitProvider) -> None:
    """Verify TfL provider metadata and supported modes."""
    assert tfl_provider.provider_id == "tfl"
    assert TransitMode.BUS in tfl_provider.supported_modes
    assert TransitMode.TRAIN in tfl_provider.supported_modes
    assert TransitMode.TUBE in tfl_provider.supported_modes
    assert TransitMode.TRAM in tfl_provider.supported_modes


def test_adapt_bus_line_status(
    tfl_provider: TfLTransitProvider, nelson_commute_dir: Path
) -> None:
    """Verify adapting TfL bus line status from fixture."""
    status_path = nelson_commute_dir / "set3_consolidated_bus" / "line_status.json"
    status_json = json.loads(status_path.read_text(encoding="utf-8"))

    line_status = tfl_provider.adapt_line_status(raw_payload=status_json)
    assert line_status.status_label == "Special Service"
    assert "STRAND, WC2" in (line_status.detail or "")
    assert line_status.status_color != ""
    assert line_status.status_icon.startswith("mdi:")


def test_adapt_line_status_fallback_unknown(tfl_provider: TfLTransitProvider) -> None:
    """Verify adapt_line_status returns Unknown when status data is absent."""
    status_empty_list = tfl_provider.adapt_line_status(raw_payload=[])
    assert status_empty_list.status_label == "Unknown"
    assert status_empty_list.status_color == "#757575"
    assert status_empty_list.status_icon == "mdi:help-circle"
    assert status_empty_list.detail is None

    status_no_statuses = tfl_provider.adapt_line_status(raw_payload={"id": "central"})
    assert status_no_statuses.status_label == "Unknown"
    assert status_no_statuses.status_color == "#757575"
    assert status_no_statuses.status_icon == "mdi:help-circle"


def test_adapt_bus_line_arrivals(
    tfl_provider: TfLTransitProvider, nelson_commute_dir: Path
) -> None:
    """Verify adapting consolidated bus line arrivals targeting Trafalgar Square."""
    arrivals_path = nelson_commute_dir / "set3_consolidated_bus" / "line_arrivals.json"
    arrivals_json = json.loads(arrivals_path.read_text(encoding="utf-8"))

    target_stop = "490013766F"  # Trafalgar Square
    predictions = tfl_provider.adapt_departures(
        raw_payload=arrivals_json,
        target_stop=target_stop,
    )

    assert len(predictions) > 0
    # Predictions should be sorted ascending by seconds_to_arrival
    assert predictions[0].seconds_to_arrival <= predictions[-1].seconds_to_arrival
    # Each prediction should have vehicle_id, destination, platform_or_bay
    assert predictions[0].vehicle_id is not None
    assert predictions[0].platform_or_bay == "F"
    assert predictions[0].is_realtime is True


def test_adapt_journey(
    tfl_provider: TfLTransitProvider, nelson_commute_dir: Path
) -> None:
    """Verify adapting rail journey results from Charing Cross to London Bridge."""
    rail_path = nelson_commute_dir / "set4_consolidated_train" / "journey_results.json"
    rail_json = json.loads(rail_path.read_text(encoding="utf-8"))

    predictions = tfl_provider.adapt_journey(
        raw_payload=rail_json,
        origin="910GCHRX",
        destination="910GLNDNBDC",
        reference_time_iso="2026-09-14T12:54:57Z",
    )

    assert len(predictions) > 0
    # Predictions should be sorted by departure time / seconds_to_arrival
    assert predictions[0].expected_time is not None
    destination = predictions[0].destination
    assert "London Bridge" in destination or "Dartford" in destination


def test_adapt_tube_line_arrivals(
    tfl_provider: TfLTransitProvider, nelson_commute_dir: Path
) -> None:
    """Verify adapting tube line arrivals targeting Tottenham Court Road."""
    tube_path = nelson_commute_dir / "set6_consolidated_tube" / "line_arrivals.json"
    tube_json = json.loads(tube_path.read_text(encoding="utf-8"))

    target_stop = "940GZZLUTCR"  # Tottenham Court Road
    predictions = tfl_provider.adapt_departures(
        raw_payload=tube_json,
        target_stop=target_stop,
        line_id="central",
    )

    assert len(predictions) > 0
    assert predictions[0].seconds_to_arrival <= predictions[-1].seconds_to_arrival
    assert predictions[0].vehicle_id is not None


def test_tfl_provider_default_params_injection() -> None:
    """Verify TfL provider attaches credentials from constructor kwargs."""
    provider = TfLTransitProvider(app_id="my_app_id", app_key="my_app_key")
    params = provider.get_default_params()
    assert params["app_id"] == "my_app_id"
    assert params["app_key"] == "my_app_key"


def test_tfl_provider_clean_stop_name_method(tfl_provider: TfLTransitProvider) -> None:
    """Verify clean_stop_name instance method matches module function."""
    assert tfl_provider.clean_stop_name("Victoria Station") == "Victoria"


def test_tfl_provider_telemetry_from_snapshot(
    tfl_provider: TfLTransitProvider,
    snapshot_loader: Callable[[int], dict[str, Any]],
) -> None:
    """Verify converting snapshot 001 into RouteTelemetry for all 3 routes."""
    snapshot = snapshot_loader(1)

    bus_route = RouteConfig(
        route_id="bus_26",
        mode=TransitMode.BUS,
        line="26",
        provider="tfl",
        boarding_walk_seconds=240,
        prep_seconds=120,
        grace_seconds=180,
        boarding_stop="490013766F",
        alighting_stop="490005524F",
        corridor_stops=[
            "490000248H",
            "490014496N",
            "490003384SA",
            "490010260SC",
            "490014495R",
            "490015048A",
            "490008376N",
            "490013766F",
        ],
    )

    telemetry = extract_snapshot_telemetry(
        provider=tfl_provider,
        route=bus_route,
        snapshot=snapshot,
    )
    assert telemetry.route_id == "bus_26"
    assert telemetry.mode == TransitMode.BUS
    assert telemetry.active_vehicle_id == "SN16OJA"
    assert len(telemetry.departures) > 0
    assert telemetry.lead_departure is not None
    assert telemetry.lead_departure.seconds_to_arrival == 326
    assert telemetry.line_status is not None


def test_tfl_provider_telemetry_no_hardcoded_fallbacks(
    tfl_provider: TfLTransitProvider,
    snapshot_loader: Callable[[int], dict[str, Any]],
) -> None:
    """Verify provider does not fall back when stop is unconfigured."""
    snapshot = snapshot_loader(1)

    unconfigured_bus = RouteConfig(
        route_id="bus_unknown",
        mode=TransitMode.BUS,
        line="999",
        boarding_stop="UNKNOWN_STOP_ID",
    )
    telemetry = extract_snapshot_telemetry(
        provider=tfl_provider,
        route=unconfigured_bus,
        snapshot=snapshot,
    )
    assert len(telemetry.departures) == 0
    assert telemetry.active_vehicle_id is None


def test_tfl_provider_tube_corridor_telemetry_extraction(
    tfl_provider: TfLTransitProvider,
    snapshot_loader: Callable[[int], dict[str, Any]],
) -> None:
    """Verify tube telemetry extracts corridor trains without direction flags."""
    snapshot = snapshot_loader(1)

    tube_route = RouteConfig(
        route_id="tube_central",
        mode=TransitMode.TUBE,
        line="central",
        boarding_stop="940GZZLUTCR",
        alighting_stop="940GZZLULVT",
        corridor_stops=[
            "940GZZLUNAN",
            "940GZZLUEAN",
            "940GZZLUWCY",
            "940GZZLUSBC",
            "940GZZLUHPK",
            "940GZZLUNHG",
            "940GZZLUQWY",
            "940GZZLULGT",
            "940GZZLUMBA",
            "940GZZLUBND",
            "940GZZLUOXC",
            "940GZZLUTCR",
        ],
    )
    telemetry = extract_snapshot_telemetry(
        provider=tfl_provider,
        route=tube_route,
        snapshot=snapshot,
    )
    assert len(telemetry.departures) > 0
    assert len(telemetry.corridor_departures) > 0
    assert len(telemetry.stop_names) > 0

    approaching = filter_approaching_departures(
        departures=telemetry.departures,
        corridor_stops=tube_route.corridor_stops,
        corridor_departures=telemetry.corridor_departures,
        boarding_stop=tube_route.boarding_stop,
    )
    assert len(approaching) > 0
    assert approaching[0].vehicle_id == "061"
    assert approaching[0].seconds_to_arrival == 333
    vids = [d.vehicle_id for d in approaching]
    assert "012" in vids
    dep_012 = next(d for d in approaching if d.vehicle_id == "012")
    assert dep_012.seconds_to_arrival == 573
    for dep in approaching:
        assert "Westbound" not in (dep.platform_or_bay or "")


class MockResponse:
    """Mock aiohttp response object for testing."""

    def __init__(self, json_data: Any, status: int = 200) -> None:
        self._json_data = json_data
        self.status = status

    async def __aenter__(self) -> "MockResponse":
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=self.status,
            )

    async def json(self) -> Any:
        return self._json_data


class MockSession:
    """Mock aiohttp client session for route URL mapping."""

    def __init__(self, routes_map: dict[str, Any]) -> None:
        self._routes_map = routes_map

    def get(self, url: str, **kwargs: Any) -> MockResponse:
        for key, val in self._routes_map.items():
            if key in url:
                return MockResponse(json_data=val)
        return MockResponse(json_data=[], status=404)


@pytest.mark.asyncio
async def test_tfl_provider_async_get_telemetry_bus(
    nelson_commute_dir: Path,
) -> None:
    """Verify live async bus telemetry fetching, status, and corridor extraction."""
    status_path = nelson_commute_dir / "set3_consolidated_bus" / "line_status.json"
    status_json = json.loads(status_path.read_text(encoding="utf-8"))
    arrivals_path = nelson_commute_dir / "set3_consolidated_bus" / "line_arrivals.json"
    arrivals_json = json.loads(arrivals_path.read_text(encoding="utf-8"))

    mock_session = MockSession(
        routes_map={
            "/Line/26/Status": status_json,
            "/Line/26/Arrivals": arrivals_json,
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    route = RouteConfig(
        route_id="bus_26",
        mode=TransitMode.BUS,
        line="26",
        boarding_stop="490013766F",
        corridor_stops=["490000248H", "490015048A"],
    )

    telemetry = await provider.async_get_telemetry(route=route)

    assert telemetry.route_id == "bus_26"
    assert telemetry.line_status is not None
    assert telemetry.line_status.status_label == "Special Service"
    assert len(telemetry.departures) > 0
    assert len(telemetry.corridor_departures) == 2
    assert "490000248H" in telemetry.corridor_departures
    assert len(telemetry.stop_names) > 0


@pytest.mark.asyncio
async def test_tfl_provider_async_get_telemetry_train(
    nelson_commute_dir: Path,
    freezer: Any,
) -> None:
    """Verify live async train journey fetching and parsing."""
    freezer.move_to("2026-09-14T13:50:00+01:00")
    journey_path = (
        nelson_commute_dir / "set4_consolidated_train" / "journey_results.json"
    )
    journey_json = json.loads(journey_path.read_text(encoding="utf-8"))

    mock_session = MockSession(
        routes_map={
            "/Line/southeastern/Status": [],
            "/Journey/JourneyResults": journey_json,
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    route = RouteConfig(
        route_id="train_se",
        mode=TransitMode.TRAIN,
        line="southeastern",
        boarding_stop="910GCHRX",
        alighting_stop="910GLNDNBDC",
    )

    telemetry = await provider.async_get_telemetry(route=route)

    assert telemetry.route_id == "train_se"
    assert telemetry.line_status is not None
    assert telemetry.line_status.status_label == "Unknown"
    assert len(telemetry.departures) > 0


@pytest.mark.asyncio
async def test_tfl_provider_async_get_telemetry_error_fallback() -> None:
    """Verify provider returns safe fallback telemetry when API throws 404/500."""
    mock_session = MockSession(routes_map={})
    provider = TfLTransitProvider(session=mock_session)

    route = RouteConfig(
        route_id="bus_failing",
        mode=TransitMode.BUS,
        line="999",
        boarding_stop="UNKNOWN_STOP",
    )

    telemetry = await provider.async_get_telemetry(route=route)

    assert telemetry.route_id == "bus_failing"
    assert len(telemetry.departures) == 0
    assert telemetry.line_status is not None
    assert telemetry.line_status.status_label == "Unknown"


@pytest.mark.asyncio
async def test_tfl_provider_route_sequence_and_corridor_stops() -> None:
    """Verify route sequence fetching and corridor stop extraction via TfL provider."""
    sequence_payload = {
        "lineId": "73",
        "lineName": "73",
        "stopPointSequences": [
            {
                "stopPoint": [
                    {"id": "490000001A", "name": "Victoria Station"},
                    {"id": "490000001B", "name": "Hyde Park Corner"},
                    {"id": "490000001C", "name": "Marble Arch Station"},
                    {"id": "490000001D", "name": "Oxford Circus Station"},
                ]
            }
        ],
    }

    mock_session = MockSession(
        routes_map={
            "/Line/73/Route/Sequence/all": sequence_payload,
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    # Validate valid line
    assert (
        await provider.async_validate_line(line_id="73", mode=TransitMode.BUS) is True
    )

    # Validate stop by ID
    is_valid, naptan, name = await provider.async_validate_stop(
        line_id="73",
        stop_id_or_name="490000001C",
        mode=TransitMode.BUS,
    )
    assert is_valid is True
    assert naptan == "490000001C"
    assert name == "Marble Arch"

    # Validate stop by name case-insensitively
    is_valid, naptan, name = await provider.async_validate_stop(
        line_id="73",
        stop_id_or_name="marble arch",
        mode=TransitMode.BUS,
    )
    assert is_valid is True
    assert naptan == "490000001C"
    assert name == "Marble Arch"

    # Validate non-existent stop
    is_valid, naptan, name = await provider.async_validate_stop(
        line_id="73",
        stop_id_or_name="Nowhere Station",
        mode=TransitMode.BUS,
    )
    assert is_valid is False
    assert naptan is None
    assert name is None

    # Get corridor stops
    corridor = await provider.async_get_corridor_stops(
        line_id="73",
        boarding_stop="490000001C",
        mode=TransitMode.BUS,
        target_time_window_seconds=300,
    )
    assert len(corridor) > 0
    assert corridor[-1]["id"] == "490000001C"
    assert corridor[-1]["is_target"] is True


@pytest.mark.asyncio
async def test_tfl_provider_validate_line_failure() -> None:
    """Verify validate line returns False when line not found by provider."""
    mock_session = MockSession(routes_map={})
    provider = TfLTransitProvider(session=mock_session)

    assert (
        await provider.async_validate_line(line_id="invalid_999", mode=TransitMode.BUS)
        is False
    )


def test_tfl_provider_parse_route_sequences() -> None:
    """Verify TfL route sequences are mapped into normalised branches."""
    provider = TfLTransitProvider(session=MockSession({}))
    payload = {
        "stopPointSequences": [
            {
                "stopPoint": [
                    {
                        "naptanId": "490000001A",
                        "name": "Victoria Station",
                    },
                    {
                        "id": "490000001B",
                        "commonName": "Hyde Park Corner Station",
                    },
                ]
            }
        ]
    }
    branches = provider.parse_route_sequences(sequence_payload=payload)
    assert len(branches) == 1
    branch = branches[0]
    assert len(branch) == 2
    assert branch[0].id == "490000001A"
    assert branch[0].name == "Victoria"
    assert branch[1].id == "490000001B"
    assert branch[1].name == "Hyde Park Corner"


def test_tfl_provider_stop_code_guidance(tfl_provider: TfLTransitProvider) -> None:
    """Verify TfL provider returns specific stop code and station name guidance."""
    guidance = tfl_provider.stop_code_guidance
    assert "station name" in guidance.lower()
    assert "5-digit" in guidance
    assert "tfl.gov.uk" in guidance


def test_tfl_parse_timetable_lead_times(tfl_provider: TfLTransitProvider) -> None:
    """Verify parsing timetable intervals extracts relative lead times in seconds."""
    payload = {
        "timetable": {
            "routes": [
                {
                    "stationIntervals": [
                        {
                            "intervals": [
                                {"stopId": "STOP_A", "timeToArrival": 0.0},
                                {"stopId": "STOP_B", "timeToArrival": 3.0},
                                {"stopId": "STOP_C", "timeToArrival": 7.5},
                                {"stopId": "STOP_D", "timeToArrival": 12.0},
                            ]
                        }
                    ]
                }
            ]
        }
    }

    lead_times = tfl_provider.parse_timetable_lead_times(
        timetable_payload=payload,
        boarding_stop_id="STOP_C",
    )

    assert lead_times == {
        "STOP_A": 450,
        "STOP_B": 270,
        "STOP_C": 0,
    }

    assert tfl_provider.parse_timetable_lead_times(None, "STOP_C") == {}
    assert tfl_provider.parse_timetable_lead_times({}, "STOP_C") == {}
    assert tfl_provider.parse_timetable_lead_times(payload, "NONEXISTENT") == {}


def test_tfl_parse_timetable_lead_times_includes_implicit_origin(
    tfl_provider: TfLTransitProvider,
) -> None:
    """Verify parse_timetable_lead_times populates from_stop_id when omitted."""
    payload = {
        "timetable": {
            "routes": [
                {
                    "stationIntervals": [
                        {
                            "intervals": [
                                {"stopId": "STOP_B", "timeToArrival": 2.0},
                                {"stopId": "STOP_C", "timeToArrival": 7.5},
                            ]
                        }
                    ]
                }
            ]
        }
    }
    lead_times = tfl_provider.parse_timetable_lead_times(
        timetable_payload=payload,
        boarding_stop_id="STOP_C",
        from_stop_id="STOP_A",
    )
    assert lead_times == {
        "STOP_A": 450,
        "STOP_B": 330,
        "STOP_C": 0,
    }


@pytest.mark.asyncio
async def test_tfl_corridor_lead_times_does_not_cache_transient_failure() -> None:
    """Verify transient None timetable fetches are not permanently cached."""
    timetable = {
        "timetable": {
            "routes": [
                {
                    "stationIntervals": [
                        {
                            "intervals": [
                                {"stopId": "STOP_B", "timeToArrival": 2.0},
                                {"stopId": "STOP_C", "timeToArrival": 5.0},
                            ]
                        }
                    ]
                }
            ]
        }
    }
    routes_map: dict[str, Any] = {}
    mock_session = MockSession(routes_map=routes_map)
    provider = TfLTransitProvider(session=mock_session)

    first = await provider.async_get_corridor_lead_times(
        line_id="73",
        corridor_stops=["STOP_A", "STOP_B", "STOP_C"],
        boarding_stop="STOP_C",
    )
    assert first == {}

    routes_map["/Line/73/Timetable/STOP_A"] = timetable
    second = await provider.async_get_corridor_lead_times(
        line_id="73",
        corridor_stops=["STOP_A", "STOP_B", "STOP_C"],
        boarding_stop="STOP_C",
    )
    assert second == {"STOP_A": 300, "STOP_B": 180, "STOP_C": 0}


@pytest.mark.asyncio
async def test_tfl_async_fetch_timetable() -> None:
    """Verify async_fetch_timetable retrieves and caches timetable JSON."""
    timetable_json: dict[str, Any] = {"timetable": {"routes": []}}
    mock_session = MockSession(
        routes_map={"/Line/73/Timetable/490000001A": timetable_json}
    )
    provider = TfLTransitProvider(session=mock_session)

    res = await provider.async_fetch_timetable(line_id="73", from_stop_id="490000001A")
    assert res == timetable_json

    res_cached = await provider.async_fetch_timetable(
        line_id="73", from_stop_id="490000001A"
    )
    assert res_cached == timetable_json

    res_missing = await provider.async_fetch_timetable(
        line_id="73", from_stop_id="UNKNOWN"
    )
    assert res_missing is None


@pytest.mark.asyncio
async def test_tfl_corridor_with_timetable() -> None:
    """Verify async_get_corridor_stops queries timetable and annotates lead times."""
    route_seq = {
        "stopPointSequences": [
            {
                "stopPoint": [
                    {"id": "STOP_A", "name": "Alpha Station"},
                    {"id": "STOP_B", "name": "Beta Station"},
                    {"id": "STOP_C", "name": "Target Station"},
                ]
            }
        ]
    }
    timetable = {
        "timetable": {
            "routes": [
                {
                    "stationIntervals": [
                        {
                            "intervals": [
                                {"stopId": "STOP_A", "timeToArrival": 0.0},
                                {"stopId": "STOP_B", "timeToArrival": 2.0},
                                {"stopId": "STOP_C", "timeToArrival": 5.0},
                            ]
                        }
                    ]
                }
            ]
        }
    }

    mock_session = MockSession(
        routes_map={
            "/Line/73/Route/Sequence/all": route_seq,
            "/Line/73/Timetable/STOP_A": timetable,
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    stops = await provider.async_get_corridor_stops(
        line_id="73",
        boarding_stop="STOP_C",
        mode=TransitMode.BUS,
        target_time_window_seconds=180,
    )

    assert len(stops) == 2
    assert stops[0].id == "STOP_B"
    assert stops[0].scheduled_lead_seconds == 180
    assert stops[1].id == "STOP_C"
    assert stops[1].scheduled_lead_seconds == 0
    assert stops[1].is_target is True


def test_adapt_journey_duration_seconds(
    tfl_provider: TfLTransitProvider, nelson_commute_dir: Path
) -> None:
    """Verify adapt_journey extracts duration_seconds from journey results."""
    rail_path = nelson_commute_dir / "set4_consolidated_train" / "journey_results.json"
    rail_json = json.loads(rail_path.read_text(encoding="utf-8"))

    predictions = tfl_provider.adapt_journey(
        raw_payload=rail_json,
        origin="910GCHRX",
        destination="910GLNDNBDC",
        reference_time_iso="2026-09-14T12:54:57Z",
    )

    assert len(predictions) > 0
    # Journey duration in fixture is 7 minutes (420 seconds)
    assert predictions[0].duration_seconds == 420


def test_adapt_journey_duration_fallback(tfl_provider: TfLTransitProvider) -> None:
    """Verify adapt_journey duration fallback to arrivalDateTime minus startDateTime."""
    payload = {
        "journeys": [
            {
                "startDateTime": "2026-09-14T14:00:00Z",
                "arrivalDateTime": "2026-09-14T14:15:00Z",
                "legs": [
                    {
                        "instruction": {"summary": "Train to London Bridge"},
                        "departurePoint": {"commonName": "Charing Cross"},
                    }
                ],
            }
        ]
    }
    predictions = tfl_provider.adapt_journey(
        raw_payload=payload,
        origin="910GCHRX",
        destination="910GLNDNBDC",
        reference_time_iso="2026-09-14T13:50:00Z",
    )
    assert len(predictions) == 1
    assert predictions[0].duration_seconds == 900


def test_adapt_departures_dynamic_journey_duration(
    tfl_provider: TfLTransitProvider,
) -> None:
    """Verify adapt_departures computes dynamic transit duration from alighting stop."""
    raw_arrivals = [
        {
            "vehicleId": "BUS101",
            "naptanId": "STOP_BOARD",
            "stationName": "Boarding Stop Station",
            "timeToStation": 300,
            "expectedArrival": "2026-09-14T14:05:00Z",
            "destinationName": "Hackney Wick",
        },
        {
            "vehicleId": "BUS101",
            "naptanId": "STOP_ALIGHT",
            "stationName": "Alighting Stop Station",
            "timeToStation": 900,
            "expectedArrival": "2026-09-14T14:15:00Z",
            "destinationName": "Hackney Wick",
        },
        {
            "vehicleId": "BUS102",
            "naptanId": "STOP_BOARD",
            "stationName": "Boarding Stop Station",
            "timeToStation": 600,
            "expectedArrival": "2026-09-14T14:10:00Z",
            "destinationName": "Hackney Wick",
        },
    ]

    # When alighting_stop is provided and matches NaPTAN
    predictions = tfl_provider.adapt_departures(
        raw_payload=raw_arrivals,
        target_stop="STOP_BOARD",
        alighting_stop="STOP_ALIGHT",
    )
    assert len(predictions) == 2
    # BUS101 has alighting prediction at 900s, boarding at 300s -> duration 600s
    assert predictions[0].vehicle_id == "BUS101"
    assert predictions[0].duration_seconds == 600
    # BUS102 has no alighting prediction -> duration is None
    assert predictions[1].vehicle_id == "BUS102"
    assert predictions[1].duration_seconds is None

    # When alighting_stop is provided by station name
    predictions_by_name = tfl_provider.adapt_departures(
        raw_payload=raw_arrivals,
        target_stop="STOP_BOARD",
        alighting_stop="Alighting Stop",
    )
    assert len(predictions_by_name) == 2
    assert predictions_by_name[0].duration_seconds == 600

    # When alighting_stop is not provided, duration_seconds should be None
    predictions_no_alight = tfl_provider.adapt_departures(
        raw_payload=raw_arrivals,
        target_stop="STOP_BOARD",
    )
    assert predictions_no_alight[0].duration_seconds is None


def test_adapt_journey_leaves_location_empty_for_interpolation(
    tfl_provider: TfLTransitProvider, nelson_commute_dir: Path
) -> None:
    """Verify adapt_journey sets location='' rather than static departurePoint name."""
    rail_path = nelson_commute_dir / "set4_consolidated_train" / "journey_results.json"
    rail_json = json.loads(rail_path.read_text(encoding="utf-8"))

    predictions = tfl_provider.adapt_journey(
        raw_payload=rail_json,
        origin="910GCHRX",
        destination="910GLNDNBDC",
        reference_time_iso="2026-09-14T12:54:57Z",
    )
    assert len(predictions) > 0
    assert all(p.location == "" for p in predictions)


@pytest.mark.asyncio
async def test_tfl_corridor_stops_with_alighting_stop_direction() -> None:
    """Verify async_get_corridor_stops uses alighting_stop to disambiguate branch."""
    route_seq = {
        "stopPointSequences": [
            {
                "stopPoint": [
                    {"id": "STOP_D", "name": "Oxford Circus Station"},
                    {"id": "STOP_C", "name": "Marble Arch Station"},
                    {"id": "STOP_B", "name": "Hyde Park Corner Station"},
                    {"id": "STOP_A", "name": "Victoria Station"},
                ]
            },
            {
                "stopPoint": [
                    {"id": "STOP_A", "name": "Victoria Station"},
                    {"id": "STOP_B", "name": "Hyde Park Corner Station"},
                    {"id": "STOP_C", "name": "Marble Arch Station"},
                    {"id": "STOP_D", "name": "Oxford Circus Station"},
                ]
            },
        ]
    }
    mock_session = MockSession(
        routes_map={
            "/Line/73/Route/Sequence/all": route_seq,
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    stops = await provider.async_get_corridor_stops(
        line_id="73",
        boarding_stop="STOP_C",
        mode=TransitMode.BUS,
        alighting_stop="STOP_D",
    )
    assert [s.id for s in stops] == ["STOP_A", "STOP_B", "STOP_C"]


@pytest.mark.asyncio
async def test_tfl_resolve_stop_names_fetches_cleans_and_caches() -> None:
    call_count = 0

    class CountingMockSession(MockSession):
        def get(self, url: str, **kwargs: Any) -> MockResponse:
            nonlocal call_count
            call_count += 1
            return super().get(url, **kwargs)

    mock_session = CountingMockSession(
        routes_map={
            "/StopPoint/910GSYDENHM": {
                "id": "910GSYDENHM",
                "commonName": "Sydenham Rail Station",
            },
            "/StopPoint/910GCRYSTLP": {
                "id": "910GCRYSTLP",
                "commonName": "Crystal Palace Rail Station",
            },
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    resolved = await provider.async_resolve_stop_names(
        stop_ids=["910GSYDENHM", "910GCRYSTLP", "910GMISSING"]
    )
    assert resolved == {
        "910GSYDENHM": "Sydenham",
        "910GCRYSTLP": "Crystal Palace",
    }
    first_calls = call_count

    resolved_cached = await provider.async_resolve_stop_names(
        stop_ids=["910GSYDENHM", "910GCRYSTLP"]
    )
    assert resolved_cached == {
        "910GSYDENHM": "Sydenham",
        "910GCRYSTLP": "Crystal Palace",
    }
    assert call_count == first_calls


@pytest.mark.asyncio
async def test_tfl_train_telemetry_resolves_extra_stop_names() -> None:
    journey_payload = {
        "journeys": [
            {
                "startDateTime": "2099-09-14T14:10:00Z",
                "duration": 15,
                "legs": [
                    {
                        "duration": 15,
                        "instruction": {"summary": "Southern to Balham"},
                    }
                ],
            }
        ]
    }
    mock_session = MockSession(
        routes_map={
            "/Line/southern/Status": [
                {"lineStatuses": [{"statusSeverityDescription": "Good Service"}]}
            ],
            "/Journey/JourneyResults/910GWNORWOD/to/910GBALHAM": journey_payload,
            "/StopPoint/910GSYDENHM": {
                "id": "910GSYDENHM",
                "commonName": "Sydenham Rail Station",
            },
            "/StopPoint/910GCRYSTLP": {
                "id": "910GCRYSTLP",
                "commonName": "Crystal Palace Rail Station",
            },
            "/StopPoint/910GWNORWOD": {
                "id": "910GWNORWOD",
                "commonName": "West Norwood Rail Station",
            },
            "/StopPoint/910GBALHAM": {
                "id": "910GBALHAM",
                "commonName": "Balham Rail Station",
            },
        }
    )
    provider = TfLTransitProvider(session=mock_session)
    route = RouteConfig(
        route_id="southern",
        mode=TransitMode.TRAIN,
        line="southern",
        boarding_stop="910GWNORWOD",
        alighting_stop="910GBALHAM",
        corridor_stops=["910GSYDENHM", "910GCRYSTLP", "910GWNORWOD"],
        corridor_stop_names={"910GWNORWOD": "W Norwood"},
        corridor_hidden_labels=["910GSYDENHM"],
        corridor_stop_lead_seconds={
            "910GSYDENHM": 600,
            "910GCRYSTLP": 300,
            "910GWNORWOD": 0,
        },
    )

    telemetry = await provider.async_get_telemetry(route=route)
    assert telemetry.stop_names["910GSYDENHM"] == "Sydenham"
    assert telemetry.stop_names["910GCRYSTLP"] == "Crystal Palace"
    assert telemetry.stop_names["910GWNORWOD"] == "W Norwood"
    assert telemetry.stop_names["910GBALHAM"] == "Balham"


@pytest.mark.asyncio
async def test_tfl_search_stops_line_sequence_and_stoppoint_fallback() -> None:
    route_seq = {
        "stopPointSequences": [
            {
                "stopPoint": [
                    {"id": "490000001A", "name": "Victoria Station"},
                    {"id": "490000001B", "name": "Victoria Coach Station"},
                    {"id": "490000001C", "name": "Marble Arch Station"},
                ]
            }
        ]
    }
    search_payload = {
        "matches": [
            {"id": "910GWNORWOD", "name": "West Norwood Rail Station"},
            {"id": "910GNORWDJ", "name": "Norwood Junction Rail Station"},
        ]
    }
    mock_session = MockSession(
        routes_map={
            "/Line/73/Route/Sequence/all": route_seq,
            "/StopPoint/Search/Norwood": search_payload,
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    line_matches = await provider.async_search_stops(
        query="Victoria", line_id="73", mode=TransitMode.BUS
    )
    assert [s.id for s in line_matches] == ["490000001A", "490000001B"]
    assert [s.name for s in line_matches] == ["Victoria", "Victoria Coach"]

    exact_match = await provider.async_search_stops(
        query="490000001C", line_id="73", mode=TransitMode.BUS
    )
    assert [s.id for s in exact_match] == ["490000001C"]

    fallback_matches = await provider.async_search_stops(
        query="Norwood", line_id="southern", mode=TransitMode.TRAIN
    )
    assert [s.id for s in fallback_matches] == ["910GWNORWOD", "910GNORWDJ"]
    assert [s.name for s in fallback_matches] == ["West Norwood", "Norwood Junction"]


@pytest.mark.asyncio
async def test_tfl_corridor_lead_times_journey_fallback_for_rail_extra_stops() -> None:
    mock_session = MockSession(
        routes_map={
            "/Journey/JourneyResults/910GBRCKLY/to/910GWNORWOD": {
                "journeys": [{"duration": 18, "legs": [{"duration": 18}]}]
            },
            "/Journey/JourneyResults/910GSYDENHM/to/910GWNORWOD": {
                "journeys": [{"duration": 10, "legs": [{"duration": 10}]}]
            },
            "/Journey/JourneyResults/910GCRYSTLP/to/910GWNORWOD": {
                "journeys": [{"duration": 10, "legs": [{"duration": 10}]}]
            },
            "/Journey/JourneyResults/910GGIPSYHL/to/910GWNORWOD": {
                "journeys": [{"duration": 3, "legs": [{"duration": 3}]}]
            },
        }
    )
    provider = TfLTransitProvider(session=mock_session)

    leads = await provider.async_get_corridor_lead_times(
        line_id="southern",
        corridor_stops=[
            "910GBRCKLY",
            "910GSYDENHM",
            "910GCRYSTLP",
            "910GGIPSYHL",
            "910GWNORWOD",
        ],
        boarding_stop="910GWNORWOD",
    )
    assert leads["910GBRCKLY"] == 1080
    assert leads["910GSYDENHM"] == 600
    assert "910GCRYSTLP" not in leads
    assert leads["910GGIPSYHL"] == 180
    assert leads["910GWNORWOD"] == 0


@pytest.mark.asyncio
async def test_tfl_corridor_lead_times_cache_key_respects_intermediate_stops() -> None:
    timetable = {
        "timetable": {
            "routes": [
                {
                    "stationIntervals": [
                        {
                            "intervals": [
                                {"stopId": "STOP_A", "timeToArrival": 0.0},
                                {"stopId": "STOP_B", "timeToArrival": 3.0},
                                {"stopId": "STOP_C", "timeToArrival": 8.0},
                            ]
                        }
                    ]
                }
            ]
        }
    }
    mock_session = MockSession(routes_map={"/Line/73/Timetable/STOP_A": timetable})
    provider = TfLTransitProvider(session=mock_session)

    two_stop_leads = await provider.async_get_corridor_lead_times(
        line_id="73",
        corridor_stops=["STOP_A", "STOP_C"],
        boarding_stop="STOP_C",
    )
    assert two_stop_leads == {"STOP_A": 480, "STOP_C": 0}

    three_stop_leads = await provider.async_get_corridor_lead_times(
        line_id="73",
        corridor_stops=["STOP_A", "STOP_B", "STOP_C"],
        boarding_stop="STOP_C",
    )
    assert three_stop_leads == {"STOP_A": 480, "STOP_B": 300, "STOP_C": 0}


def test_tfl_default_params_and_route_label_formatting() -> None:
    provider = TfLTransitProvider(
        app_id="my-id",
        app_key="my-key",
        api_key="ignored",
        token="ignored",
    )
    assert provider.get_default_params() == {"app_id": "my-id", "app_key": "my-key"}
    assert provider.format_route_label(line="73", mode=TransitMode.BUS) == "73"
    assert (
        provider.format_route_label(line="victoria", mode=TransitMode.TUBE)
        == "Victoria"
    )


def test_tfl_parse_location_progress_keywords_and_static_target() -> None:
    provider = TfLTransitProvider()
    corridor = ["STOP_A", "STOP_B", "STOP_C"]
    names = {"STOP_A": "Bank", "STOP_B": "Holborn", "STOP_C": "Tottenham Court Road"}

    dep_at = DeparturePrediction(
        vehicle_id="001",
        destination="Ealing",
        seconds_to_arrival=180,
        location="At Holborn",
    )
    assert provider.parse_location_progress(
        departure=dep_at,
        corridor_stops=corridor,
        stop_names=names,
    ) == ("At Holborn", 1.0)

    dep_between = DeparturePrediction(
        vehicle_id="002",
        destination="Ealing",
        seconds_to_arrival=120,
        location="Between Holborn and Tottenham Court Road",
    )
    assert provider.parse_location_progress(
        departure=dep_between,
        corridor_stops=corridor,
        stop_names=names,
    ) == ("Between Holborn and Tottenham Court Road", 1.5)

    dep_static_target = DeparturePrediction(
        vehicle_id="",
        destination="London Bridge",
        seconds_to_arrival=900,
        location="Tottenham Court Road",
    )
    assert (
        provider.parse_location_progress(
            departure=dep_static_target,
            corridor_stops=corridor,
            stop_names=names,
        )
        is None
    )
